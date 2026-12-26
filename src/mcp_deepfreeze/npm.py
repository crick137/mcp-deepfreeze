"""Lock and install npm-based MCP servers (npx, npm exec, pnpm dlx, yarn dlx, bunx).

Locking writes a package.json and a full package-lock.json, which holds the
exact version and the sha512 integrity of every package in the tree.
Installing runs `npm ci`, which refuses any tarball whose hash differs and
never resolves anything new.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .launch import LaunchSpec, split_npm_spec
from .util import FreezeError, IS_WINDOWS, run, slug, tree_manifest

LOCK_FILES = ("package.json", "package-lock.json")


def _npm() -> str:
    return "npm.cmd" if IS_WINDOWS else "npm"


def resolve(spec: LaunchSpec, name: str, workdir: Path, before: Optional[str] = None) -> Dict[str, bytes]:
    """Resolve the whole tree once and return the lock files."""
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "package.json").write_text(
        json.dumps({"name": "deepfreeze-" + slug(name).lower(), "version": "0.0.0", "private": True}, indent=2) + "\n",
        encoding="utf-8",
    )
    cmd = [_npm(), "install", "--package-lock-only", "--save-exact", "--ignore-scripts",
           "--no-audit", "--no-fund", "--loglevel=error"]
    if before:
        cmd.append(f"--before={before}")
    if spec.options.get("registry"):
        cmd.append(f"--registry={spec.options['registry']}")
    cmd.extend(spec.packages)
    run(cmd, cwd=workdir, what="resolve the server's dependency tree")
    files = {}
    for f in LOCK_FILES:
        p = workdir / f
        if not p.is_file():
            raise FreezeError(f"npm did not write {f}")
        files[f] = p.read_bytes()
    lock = json.loads(files["package-lock.json"])
    missing = [k for k, v in lock.get("packages", {}).items()
               if k and not v.get("link") and not v.get("integrity") and not v.get("inBundle")
               and not str(v.get("resolved", "")).startswith(("git+", "git:", "file:"))]
    if missing:
        raise FreezeError("These packages have no integrity hash in the lock: " + ", ".join(missing[:10]))
    return files


def install(lock_dir: Path, target: Path, allow_scripts: bool = False) -> Optional[Dict[str, str]]:
    """Install the locked tree. With scripts allowed, return what the scripts wrote.

    The tree is always installed with scripts off first, so every file then
    comes from a tarball whose sha512 the lock holds. Install scripts run
    after that (`npm rebuild`), and whatever they add, change or delete under
    the install is returned as {relative path: hash or 'deleted'}: these are
    the files nothing in package-lock.json pins, such as a native binary a
    postinstall script downloads.
    """
    lock_dir, target = Path(lock_dir).resolve(), Path(target).resolve()
    target.mkdir(parents=True, exist_ok=True)
    for f in LOCK_FILES:
        (target / f).write_bytes((lock_dir / f).read_bytes())
    run([_npm(), "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--loglevel=error"],
        cwd=target, what="install the locked tree")
    if not allow_scripts:
        return None
    before = tree_manifest(target)
    run([_npm(), "rebuild", "--no-audit", "--no-fund", "--loglevel=error"],
        cwd=target, what="run the install scripts of the locked tree")
    after = tree_manifest(target)
    return script_changes(before, after)


def script_changes(before: Dict[str, str], after: Dict[str, str]) -> Dict[str, str]:
    """Files the install scripts added or changed (with their hash), or deleted."""
    out = {k: v for k, v in after.items() if before.get(k) != v}
    out.update({k: "deleted" for k in before if k not in after})
    return dict(sorted(out.items()))


_PLATFORM_JS = (
    "const r=process.platform==='linux'&&process.report?process.report.getReport():null;"
    "const musl=!!r&&!(r.header&&r.header.glibcVersionRuntime);"
    "console.log(process.platform+'-'+process.arch+'-node-abi'+process.versions.modules+(musl?'-musl':''))"
)


def script_platform() -> str:
    """What install-script output depends on: OS, CPU, Node's module ABI and, on Linux, the C library.

    Two machines with the same value should get the same files from a script
    that downloads a prebuilt binary.
    """
    out = run(["node", "-e", _PLATFORM_JS], what="read the Node.js platform").stdout.strip()
    if not out or " " in out:
        raise FreezeError(f"Couldn't read the Node.js platform (got '{out}')")
    return out.splitlines()[-1]


def packages(files: Dict[str, bytes]) -> Dict[str, str]:
    """{'node_modules/a/node_modules/b': '1.2.3', ...} -> {'b (in a)': ...} style map for diffs."""
    lock = json.loads(files["package-lock.json"])
    out: Dict[str, str] = {}
    for path, meta in lock.get("packages", {}).items():
        if not path or meta.get("link"):
            continue
        out[path] = str(meta.get("version", ""))
    return out


def install_scripts(files: Dict[str, bytes]) -> List[str]:
    lock = json.loads(files["package-lock.json"])
    return sorted({p.rsplit("node_modules/", 1)[-1] for p, m in lock.get("packages", {}).items()
                   if p and m.get("hasInstallScript")})


def root_packages(files: Dict[str, bytes], spec: LaunchSpec) -> List[str]:
    deps = json.loads(files["package.json"]).get("dependencies", {})
    names = list(deps)
    ordered = []
    for s in spec.packages:
        n, _ = split_npm_spec(s)
        if n in deps and n not in ordered:
            ordered.append(n)
    ordered += [n for n in names if n not in ordered]
    return ordered


def root_version(files: Dict[str, bytes], name: str) -> str:
    lock = json.loads(files["package-lock.json"])
    return str(lock.get("packages", {}).get(f"node_modules/{name}", {}).get("version", ""))


def _bins(pkg_dir: Path, pkg_name: str) -> Dict[str, str]:
    try:
        manifest = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    b = manifest.get("bin")
    if isinstance(b, str):
        return {pkg_name.split("/")[-1]: b}
    if isinstance(b, dict):
        return {str(k): str(v) for k, v in b.items()}
    if isinstance(manifest.get("directories"), dict) and manifest["directories"].get("bin"):
        d = pkg_dir / manifest["directories"]["bin"]
        if d.is_dir():
            return {f.name: str(f.relative_to(pkg_dir)) for f in d.iterdir() if f.is_file()}
    return {}


def find_bin(target: Path, roots: List[str], command: Optional[str]) -> Tuple[str, Path]:
    """Pick the program npx would have started. Returns (bin name, file)."""
    nm = target / "node_modules"
    if command:
        for r in roots:
            b = _bins(nm / r, r)
            if command in b:
                return command, (nm / r / b[command]).resolve()
        # a bin from a nested dependency, linked in .bin
        link = nm / ".bin" / command
        if link.exists():
            return command, link.resolve()
        raise FreezeError(f"No installed package provides the program '{command}'.")
    if not roots:
        raise FreezeError("The lock has no top-level package.")
    main = roots[0]
    b = _bins(nm / main, main)
    if len(b) == 1:
        k = next(iter(b))
        return k, (nm / main / b[k]).resolve()
    short = main.split("/")[-1]
    if short in b:
        return short, (nm / main / b[short]).resolve()
    if not b:
        raise FreezeError(f"{main} has no program (bin) to run.")
    raise FreezeError(f"{main} has several programs ({', '.join(sorted(b))}); it's unclear which one npx would run.")


def _runs_on_node(path: Path) -> bool:
    if path.suffix in (".js", ".mjs", ".cjs"):
        return True
    try:
        with open(path, "rb") as f:
            first = f.readline(200)
    except OSError:
        return False
    return first.startswith(b"#!") and b"node" in first


def launch_command(spec: LaunchSpec, target: Path, roots: List[str], original_command: str) -> Tuple[str, List[str], str]:
    """The command and leading args that start the frozen copy, plus the bin name."""
    name, path = find_bin(target, roots, spec.command)
    if _runs_on_node(path):
        runtime = "bun" if spec.options.get("bun") else "node"
        orig = Path(original_command)
        if orig.is_absolute():
            for cand in (orig.with_name(runtime), orig.with_name(runtime + ".exe")):
                if cand.is_file():
                    runtime = str(cand)
                    break
        return runtime, [str(path)], name
    shim = target / "node_modules" / ".bin" / (name + (".cmd" if IS_WINDOWS else ""))
    if shim.exists():
        return str(shim), [], name
    return str(path), [], name
