"""Read an MCP server's launch command and work out what it downloads.

A launch is a command plus its arguments, as written in a client config.
This module never runs anything. It only classifies the launch:

* npm runners: npx, npm exec / npm x, pnpm dlx / pnpx, yarn dlx, bunx
* Python runners: uvx, uv tool run, pipx run
* containers: docker run / podman run
* everything else: a local program (nothing to lock) or unknown
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

NPM, PYTHON, DOCKER = "npm", "python", "docker"
FROZEN, LOCAL, REMOTE, UNKNOWN = "frozen", "local", "remote", "unknown"
LOCKABLE = (NPM, PYTHON, DOCKER)


@dataclass
class LaunchSpec:
    kind: str
    runner: str = ""
    packages: List[str] = field(default_factory=list)  # npm specs or Python requirements
    command: Optional[str] = None  # the program to start, when it isn't the package's default
    args: List[str] = field(default_factory=list)  # arguments passed on to the server
    options: Dict[str, object] = field(default_factory=dict)
    pinned: bool = False  # the top-level version is exact (the tree may still float)
    note: str = ""

    @property
    def lockable(self) -> bool:
        return self.kind in LOCKABLE


def _base(cmd: str) -> str:
    name = os.path.basename(cmd.replace("\\", "/")).lower()
    for ext in (".cmd", ".exe", ".bat", ".ps1"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    return name


def _unwrap(command: str, args: List[str]) -> Tuple[str, List[str]]:
    """Look through `cmd /c npx ...` (common on Windows)."""
    if _base(command) == "cmd" and args and args[0].lower() in ("/c", "/k") and len(args) > 1:
        return args[1], list(args[2:])
    return command, list(args)


# ---------------------------------------------------------------- npm ----

_EXACT_SEMVER = re.compile(r"^v?\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_NPM_NON_REGISTRY = re.compile(r"^(?:git\+|git:|github:|gitlab:|bitbucket:|gist:|https?:|file:|\.|/|~)")


def split_npm_spec(spec: str) -> Tuple[str, str]:
    """'@scope/name@1.2.3' -> ('@scope/name', '1.2.3'); no version -> (name, '')."""
    if _NPM_NON_REGISTRY.match(spec) or (spec.count("/") == 1 and not spec.startswith("@") and "#" in spec):
        return spec, ""
    at = spec.rfind("@")
    if at > 0:
        return spec[:at], spec[at + 1 :]
    return spec, ""


def npm_spec_pinned(spec: str) -> bool:
    name, rng = split_npm_spec(spec)
    if rng:
        return bool(_EXACT_SEMVER.match(rng))
    return bool(re.search(r"#[0-9a-f]{40}$", spec))


_NPX_BOOL = {"-y", "--yes", "--no", "--no-install", "-q", "--quiet", "--silent", "--ignore-existing", "--bun", "-s"}


def _parse_npm_runner(runner: str, args: List[str]) -> LaunchSpec:
    packages: List[str] = []
    options: Dict[str, object] = {}
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        if a in ("-c", "--call", "--shell") or a.startswith("--call="):
            return LaunchSpec(UNKNOWN, runner, note=f"{runner} --call runs a shell command; lock it by hand")
        if a in ("-p", "--package"):
            if i + 1 < n:
                packages.append(args[i + 1])
            i += 2
            continue
        if a.startswith("--package="):
            packages.append(a.split("=", 1)[1])
            i += 1
            continue
        if a == "--registry" and i + 1 < n:
            options["registry"] = args[i + 1]
            i += 2
            continue
        if a.startswith("--registry="):
            options["registry"] = a.split("=", 1)[1]
            i += 1
            continue
        if a == "--bun":
            options["bun"] = True
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        if packages:  # `npx -p pkg` with no command: the package's own bin
            return LaunchSpec(NPM, runner, packages, None, [], options, all(npm_spec_pinned(p) for p in packages))
        return LaunchSpec(UNKNOWN, runner, note=f"{runner} has no package to run")
    positional, rest = args[i], list(args[i + 1 :])
    if rest[:1] == ["--"]:
        rest = rest[1:]
    if packages:
        command: Optional[str] = positional
    else:
        packages = [positional]
        command = None
    if any(_npm_local(p) for p in packages):
        return LaunchSpec(LOCAL, runner, note="runs a package from a local folder or file; nothing to lock from a registry")
    pinned = all(npm_spec_pinned(p) for p in packages)
    return LaunchSpec(NPM, runner, packages, command, rest, options, pinned)


def _npm_local(spec: str) -> bool:
    return (spec.startswith((".", "/", "~", "\\", "file:"))
            or bool(re.match(r"^[A-Za-z]:[\\/]", spec))
            or (spec.endswith((".tgz", ".tar.gz")) and not spec.startswith(("http:", "https:"))))


# ------------------------------------------------------------- Python ----

_UV_VALUE = {
    "--from", "--with", "-w", "--with-editable", "--with-requirements", "--python", "-p",
    "--index", "--index-url", "-i", "--default-index", "--extra-index-url", "--find-links", "-f",
    "--prerelease", "--resolution", "--directory", "--project", "--config-file", "--cache-dir",
    "--exclude-newer", "--constraints", "--constraint", "-c", "--overrides", "--python-preference",
    "--env-file", "--color", "--keyring-provider", "--index-strategy", "--link-mode",
    "--refresh-package", "--reinstall-package", "--upgrade-package", "-P", "--no-binary-package",
    "--only-binary-package", "--no-build-package", "--allow-insecure-host", "--build-constraints",
    "--torch-backend",
}
_UV_INDEX_FLAGS = {"--index", "--index-url", "-i", "--default-index", "--extra-index-url", "--find-links", "-f"}
_PIPX_VALUE = {"--spec", "--python", "--index-url", "-i", "--pip-args", "--fetch-python"}
_PEP508_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?")


def looks_like_path(value: str) -> bool:
    return (
        value.startswith((".", "/", "~", "\\"))
        or bool(re.match(r"^[A-Za-z]:[\\/]", value))
        or value.startswith("file:")
        or value.endswith((".whl", ".tar.gz", ".zip")) and not value.startswith(("http:", "https:"))
    )


def python_requirement(spec: str) -> str:
    """uvx style 'pkg@1.2' / 'pkg[x]@latest' -> pip style 'pkg==1.2' / 'pkg[x]'."""
    s = spec.strip()
    if "://" in s or s.startswith("git+") or " @ " in s:
        return s
    m = _PEP508_NAME.match(s)
    if m and s[m.end() : m.end() + 1] == "@":
        ver = s[m.end() + 1 :]
        base = s[: m.end()]
        return base if ver in ("", "latest") else f"{base}=={ver}"
    return s


def requirement_name(req: str) -> str:
    """The distribution name from a requirement, or '' for direct URLs without one."""
    s = req.strip()
    if " @ " in s:
        return s.split(" @ ", 1)[0].split("[", 1)[0].strip()
    if "://" in s or s.startswith("git+"):
        m = re.search(r"#egg=([A-Za-z0-9._-]+)", s)
        if m:
            return m.group(1)
        tail = s.rstrip("/").split("/")[-1].split("@")[0]
        return re.sub(r"\.git$", "", tail)
    m = _PEP508_NAME.match(s)
    return m.group(1) if m else s


def python_requirement_pinned(req: str) -> bool:
    if "://" in req or req.startswith("git+"):
        return bool(re.search(r"@[0-9a-f]{40}", req))
    return bool(re.search(r"===?\s*[0-9][^,;*]*$", req.split(";")[0].strip()))


def _parse_uvx(runner: str, args: List[str]) -> LaunchSpec:
    options: Dict[str, object] = {"index": []}
    from_req: Optional[str] = None
    withs: List[str] = []
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        flag, eq, val = a.partition("=")
        if flag in _UV_VALUE:
            if not eq:
                if i + 1 >= n:
                    break
                val = args[i + 1]
                i += 2
            else:
                i += 1
            if flag == "--from":
                from_req = val
            elif flag in ("--with", "-w"):
                withs.extend(v.strip() for v in val.split(",") if v.strip())
            elif flag in ("--python", "-p"):
                options["python"] = val
            elif flag in _UV_INDEX_FLAGS:
                options["index"].append((flag if flag not in ("-i", "-f") else {"-i": "--index-url", "-f": "--find-links"}[flag], val))
            elif flag in ("--with-requirements", "--with-editable", "--directory", "--project"):
                return LaunchSpec(LOCAL, runner, note=f"uses local files ({flag}); nothing to lock from a registry")
            elif flag == "--prerelease":
                options["prerelease"] = val
            continue
        if a == "--no-index":
            options["no_index"] = True
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return LaunchSpec(UNKNOWN, runner, note="no program to run")
    positional, rest = args[i], list(args[i + 1 :])
    if from_req is not None:
        main = from_req
        command = positional
    else:
        main = positional
        command = None
    if looks_like_path(main):
        return LaunchSpec(LOCAL, runner, note="runs a local folder or file; nothing to lock from a registry")
    req = python_requirement(main)
    if command is None:
        command = requirement_name(req)
    reqs = [req] + [python_requirement(w) for w in withs]
    return LaunchSpec(PYTHON, runner, reqs, command, rest, options, python_requirement_pinned(req))


def _parse_pipx(args: List[str]) -> LaunchSpec:
    options: Dict[str, object] = {"index": []}
    spec: Optional[str] = None
    i, n = 0, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        flag, eq, val = a.partition("=")
        if flag in _PIPX_VALUE:
            if not eq:
                if i + 1 >= n:
                    break
                val = args[i + 1]
                i += 2
            else:
                i += 1
            if flag == "--spec":
                spec = val
            elif flag == "--python":
                options["python"] = val
            elif flag in ("--index-url", "-i"):
                options["index"].append(("--index-url", val))
            continue
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return LaunchSpec(UNKNOWN, "pipx run", note="no program to run")
    positional, rest = args[i], list(args[i + 1 :])
    main = spec if spec is not None else positional
    if looks_like_path(main):
        return LaunchSpec(LOCAL, "pipx run", note="runs a local folder or file; nothing to lock from a registry")
    req = python_requirement(main)
    command = positional if spec is not None else requirement_name(req)
    return LaunchSpec(PYTHON, "pipx run", [req], command, rest, options, python_requirement_pinned(req))


# ------------------------------------------------------------- Docker ----

_DOCKER_VALUE = {
    "-e", "--env", "--env-file", "-v", "--volume", "--mount", "-p", "--publish", "--name", "--network",
    "--net", "-w", "--workdir", "-u", "--user", "--entrypoint", "--platform", "-l", "--label",
    "--label-file", "--add-host", "--cap-add", "--cap-drop", "--cpus", "-m", "--memory", "--pull",
    "--restart", "--security-opt", "--tmpfs", "--ulimit", "--device", "--dns", "--dns-search",
    "--dns-option", "--hostname", "-h", "--ipc", "--pid", "--runtime", "--shm-size", "--stop-signal",
    "--stop-timeout", "--gpus", "--log-driver", "--log-opt", "--group-add", "--health-cmd",
    "--health-interval", "--health-retries", "--health-timeout", "--health-start-period", "--cidfile",
    "--link", "--expose", "--annotation", "--userns", "--uts", "--volumes-from", "--mac-address",
    "--ip", "--ip6", "--memory-swap", "--memory-reservation", "--cpu-shares", "-c", "--cpuset-cpus",
    "--cpuset-mems", "--cgroupns", "--cgroup-parent", "--isolation", "--kernel-memory",
    "--oom-score-adj", "--pids-limit", "--storage-opt", "--sysctl", "--attach", "-a",
    "--blkio-weight", "--device-read-bps", "--device-write-bps", "--network-alias",
    "--detach-keys", "--domainname", "--init-path",
}


def split_image(image: str) -> Tuple[str, str, str, str]:
    """'ghcr.io/o/r:1@sha256:..' -> (registry, repository, tag, digest), with Docker Hub defaults."""
    digest = ""
    if "@" in image:
        image, digest = image.split("@", 1)
    first, _, rest = image.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        registry, remainder = first, rest
    else:
        registry, remainder = "docker.io", image
    tag = ""
    slash = remainder.rfind("/")
    colon = remainder.rfind(":")
    if colon > slash:
        remainder, tag = remainder[:colon], remainder[colon + 1 :]
    if registry == "docker.io" and "/" not in remainder:
        remainder = "library/" + remainder
    return registry, remainder, tag or ("" if digest else "latest"), digest


def _parse_docker(runner: str, args: List[str]) -> LaunchSpec:
    if not args or args[0] not in ("run", "container"):
        return LaunchSpec(UNKNOWN, runner, note=f"{runner} without 'run'")
    start = 1
    if args[0] == "container":
        if len(args) < 2 or args[1] != "run":
            return LaunchSpec(UNKNOWN, runner, note=f"{runner} without 'run'")
        start = 2
    i, n = start, len(args)
    while i < n:
        a = args[i]
        if a == "--":
            i += 1
            break
        flag, eq, _ = a.partition("=")
        if flag in _DOCKER_VALUE:
            i += 1 if eq else 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return LaunchSpec(UNKNOWN, runner, note="no image found")
    image = args[i]
    return LaunchSpec(
        DOCKER, runner, [image], None, list(args[i + 1 :]),
        {"image_index": i}, pinned="@sha256:" in image,
    )


# --------------------------------------------------------------- entry ----

FROZEN_MARKERS = ("mcp-deepfreeze", "mcp_deepfreeze")


def _in_store(text: str) -> bool:
    from .util import data_home  # late import keeps this module free of side effects

    store = str(data_home() / "store").replace("\\", "/")
    return text.replace("\\", "/").startswith(store)


def parse(command: str, args: Optional[List[str]] = None, entry: Optional[dict] = None) -> LaunchSpec:
    """Classify one server's launch command."""
    args = [str(a) for a in (args or [])]
    if entry is not None and (entry.get("url") or entry.get("serverUrl") or entry.get("httpUrl")
                              or str(entry.get("type", "")).lower() in ("http", "sse", "streamable-http", "streamablehttp")):
        return LaunchSpec(REMOTE, note="remote server; it runs elsewhere")
    if not command:
        return LaunchSpec(UNKNOWN, note="no command")
    command, args = _unwrap(command, args)
    joined = " ".join([command, *args]).replace("\\", "/")
    if any(m in joined for m in FROZEN_MARKERS) or any(_in_store(x) for x in [command, *args[:1]]):
        return LaunchSpec(FROZEN, note="already runs a frozen copy")
    base = _base(command)
    if base == "npx":
        return _parse_npm_runner("npx", args)
    if base == "bunx":
        return _parse_npm_runner("bunx", args)
    if base == "pnpx":
        return _parse_npm_runner("pnpm dlx", args)
    if base == "npm" and args[:1] and args[0] in ("exec", "x"):
        return _parse_npm_runner("npm exec", args[1:])
    if base == "pnpm" and args[:1] == ["dlx"]:
        return _parse_npm_runner("pnpm dlx", args[1:])
    if base == "yarn" and args[:1] == ["dlx"]:
        return _parse_npm_runner("yarn dlx", args[1:])
    if base == "uvx":
        return _parse_uvx("uvx", args)
    if base == "uv" and args[:2] == ["tool", "run"]:
        return _parse_uvx("uv tool run", args[2:])
    if base == "uv" and args[:1] == ["run"]:
        return LaunchSpec(LOCAL, "uv run", note="uv run uses the local project's own lock file")
    if base == "pipx" and args[:1] == ["run"]:
        return _parse_pipx(args[1:])
    if base in ("docker", "podman"):
        return _parse_docker(base, args)
    if base in ("node", "python", "python3", "deno", "bun", "java", "go"):
        return LaunchSpec(LOCAL, base, note="runs local code; nothing is downloaded at start")
    return LaunchSpec(LOCAL, base, note="runs a program already on this computer")
