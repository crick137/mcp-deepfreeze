"""Lock and install Python MCP servers (uvx, uv tool run, pipx run) with uv.

Locking runs `uv pip compile --universal --generate-hashes`, which pins every
package in the tree with the sha256 of each allowed file, for every platform.
Installing creates a private virtual environment and runs
`uv pip install --require-hashes`, so a file with a different hash is refused.
Packages from git can't carry file hashes; they are pinned to a commit and
installed with --no-deps after the hashed part.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .launch import LaunchSpec, requirement_name
from .util import FreezeError, IS_WINDOWS, run, unique

REQS = "requirements.txt"
VCS = "requirements-vcs.txt"
PYVER = ".python-version"


def _logical_lines(text: str) -> List[str]:
    out, cur = [], ""
    for line in text.splitlines():
        if line.rstrip().endswith("\\"):
            cur += line.rstrip()[:-1] + " "
            continue
        cur += line
        out.append(cur)
        cur = ""
    if cur:
        out.append(cur)
    return out


def _python_version(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    m = re.search(r"(\d+\.\d+)", str(value))
    return m.group(1) if m else None


def default_python_version(request: Optional[str] = None) -> str:
    """The X.Y of the interpreter uv would pick, the same way uvx picks it."""
    cmd = ["uv", "python", "find"]
    if request:
        cmd.append(str(request))
    # a neutral folder, so a .python-version file where this tool happens to run doesn't count
    neutral = Path(tempfile.gettempdir())
    exe = run(cmd, cwd=neutral, what="find the Python that uvx would use").stdout.strip().splitlines()[-1]
    out = run([exe, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], cwd=neutral,
              what="read the Python version").stdout.strip()
    if not re.fullmatch(r"\d+\.\d+", out):
        raise FreezeError(f"Couldn't read the Python version of {exe}")
    return out


def installed_python_versions() -> List[str]:
    """X.Y of every Python uv can see, newest first."""
    try:
        proc = run(["uv", "python", "list", "--only-installed", "--output-format", "json"],
                   cwd=Path(tempfile.gettempdir()), what="list installed Pythons")
        items = json.loads(proc.stdout or "[]")
    except (FreezeError, ValueError):
        return []
    vers = []
    for it in items:
        m = re.match(r"(\d+)\.(\d+)", str(it.get("version", "")))
        if m and it.get("implementation", "cpython") == "cpython":
            vers.append((int(m.group(1)), int(m.group(2))))
    return [f"{a}.{b}" for a, b in sorted(set(vers), reverse=True)]


def resolve(spec: LaunchSpec, workdir: Path, before: Optional[str] = None) -> Dict[str, bytes]:
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "in.txt").write_text("\n".join(spec.packages) + "\n", encoding="utf-8")
    cmd = ["uv", "pip", "compile", "in.txt", "--universal", "--generate-hashes", "--quiet",
           "--no-header", "--no-annotate", "-o", "compiled.txt"]
    if before:
        cmd += ["--exclude-newer", before]
    if spec.options.get("prerelease"):
        cmd += ["--prerelease", str(spec.options["prerelease"])]
    index_opts = list(spec.options.get("index", []) or [])  # type: ignore[arg-type]
    for flag, val in index_opts:
        if flag == "--find-links" and "://" not in val:
            # an absolute path with forward slashes, which a requirements file
            # reads back the same on Windows (backslashes would be dropped)
            val = Path(val).expanduser().resolve().as_posix()
        cmd += [flag, val]
    if spec.options.get("no_index"):
        cmd.append("--no-index")
    if index_opts:
        # keep the package sources in the lock so installs read from the same place
        cmd += ["--emit-index-url", "--emit-find-links"]
    # Lock for one Python version, the one the server will run on, so the
    # lock never depends on whichever interpreter happens to be found first.
    # Without a requested version, start with the one uvx would pick and fall
    # back to newer installed ones when the server can't run on it.
    requested = spec.options.get("python")
    if requested:
        candidates = [_python_version(requested) or default_python_version(requested)]  # type: ignore[arg-type]
    else:
        candidates = unique([default_python_version()] + installed_python_versions())
    pyv = ""
    last_error: Optional[FreezeError] = None
    for pyv in candidates:
        try:
            run(cmd + ["--python-version", pyv], cwd=workdir, what="resolve the server's dependency tree")
            last_error = None
            break
        except FreezeError as e:
            last_error = e
            if requested or "python" not in str(e).lower():
                raise
    if last_error is not None:
        raise last_error
    compiled = (workdir / "compiled.txt").read_text(encoding="utf-8")
    hashed, unhashed = [], []
    for line in _logical_lines(compiled):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("-"):
            hashed.append(s)  # e.g. --index-url
            continue
        (hashed if "--hash=" in s else unhashed).append(s)
    for u in unhashed:
        if not re.search(r"@[0-9a-f]{40}", u):
            raise FreezeError(f"'{u}' can't be pinned by hash or by commit, so it can't be frozen.")
    if spec.options.get("no_index"):
        hashed.insert(0, "--no-index")
    files = {REQS: ("\n".join(_pretty(h) for h in hashed) + "\n").encode(), PYVER: (pyv + "\n").encode()}
    if unhashed:
        files[VCS] = ("\n".join(unhashed) + "\n").encode()
    return files


def _pretty(line: str) -> str:
    parts = line.split(" --hash=")
    if len(parts) == 1:
        return line
    return " \\\n    --hash=".join(p.strip() for p in parts)


def packages(files: Dict[str, bytes]) -> Dict[str, str]:
    out = {}
    for name in (REQS, VCS):
        if name not in files:
            continue
        for line in _logical_lines(files[name].decode()):
            s = line.strip()
            if not s or s.startswith(("#", "-")):
                continue
            m = re.match(r"^([A-Za-z0-9._-]+)\s*==\s*([^\s;\\]+)", s)
            if m:
                out[m.group(1).lower()] = m.group(2)
            else:
                c = re.search(r"@([0-9a-f]{40})", s)
                out[requirement_name(s).lower()] = "git " + (c.group(1)[:12] if c else "?")
    return out


def root_info(files: Dict[str, bytes], spec: LaunchSpec) -> Tuple[str, str]:
    """(distribution name, version or 'git <commit>') of the server package itself."""
    main = spec.packages[0]
    if ("://" in main or main.startswith("git+")) and VCS in files:
        base = re.sub(r"^[^@]* @ ", "", main).split("#", 1)[0]
        base = re.sub(r"@[^/@]*$", "", base) if base.count("@") else base
        for line in _logical_lines(files[VCS].decode()):
            if base and base in line:
                name = line.split(" @ ", 1)[0].strip()
                c = re.search(r"@([0-9a-f]{40})", line)
                return name, "git " + (c.group(1)[:12] if c else "?")
    name = requirement_name(main)
    key = name.lower().replace("_", "-").replace(".", "-")
    for k, v in packages(files).items():
        if k.replace("_", "-").replace(".", "-") == key:
            return name, v
    return name, ""


def scripts_dir(venv: Path) -> Path:
    return venv / ("Scripts" if IS_WINDOWS else "bin")


def venv_python(venv: Path) -> Path:
    return scripts_dir(venv) / ("python.exe" if IS_WINDOWS else "python")


def install(lock_dir: Path, target: Path, spec_python: Optional[str] = None) -> None:
    lock_dir, target = Path(lock_dir).resolve(), Path(target).resolve()
    cmd = ["uv", "venv", str(target), "--quiet", "--no-project"]
    pinned_version = (lock_dir / PYVER).read_text().strip() if (lock_dir / PYVER).is_file() else None
    if pinned_version:
        cmd += ["--python", pinned_version]
    elif spec_python:
        cmd += ["--python", spec_python]
    target.parent.mkdir(parents=True, exist_ok=True)
    here = target.parent  # a folder that surely exists, whatever the caller's current folder is
    run(cmd, cwd=here, what="create the server's private Python environment")
    py = str(venv_python(target))
    # --no-cache: download again and check every file against the lock, instead of
    # trusting uv's cache, whose unpacked files nothing re-checks.
    # --link-mode copy: the installed copy shares no files (hard links) with any cache.
    safe = ["--no-cache", "--link-mode", "copy"]
    run(["uv", "pip", "install", "--quiet", "--require-hashes", "--no-deps", *safe,
         "-r", str(lock_dir / REQS), "--python", py], cwd=here, what="install the locked tree")
    if (lock_dir / VCS).is_file():
        run(["uv", "pip", "install", "--quiet", "--no-deps", *safe, "-r", str(lock_dir / VCS), "--python", py],
            cwd=here, what="install packages pinned to a git commit")
    run(["uv", "pip", "check", "--quiet", "--python", py], cwd=here, what="check that the locked environment is complete")
    # keep copies of the lock next to the install, for reference
    for f in (REQS, VCS, PYVER):
        if (lock_dir / f).is_file():
            (target / f).write_bytes((lock_dir / f).read_bytes())


_NOT_SERVERS = {"python", "python3", "pip", "pip3", "activate", "deactivate", "pydoc"}


def launch_command(spec: LaunchSpec, target: Path) -> Tuple[str, List[str], str]:
    cmd = spec.command or requirement_name(spec.packages[0])
    sd = scripts_dir(target)
    for cand in (cmd + ".exe", cmd) if IS_WINDOWS else (cmd,):
        p = sd / cand
        if p.is_file():
            return str(p), [], cmd
    available = sorted(p.stem for p in sd.iterdir()
                       if p.is_file() and not p.name.startswith(("activate", "python", "pip", "pydoc", "deactivate"))
                       and p.suffix in ("", ".exe"))
    raise FreezeError(f"The environment has no program called '{cmd}'. It has: {', '.join(available) or 'none'}.")
