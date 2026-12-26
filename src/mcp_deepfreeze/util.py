"""Small helpers shared by the other modules."""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

IS_WINDOWS = os.name == "nt"


class FreezeError(Exception):
    """An error with a message meant for the person running the tool."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def run(
    cmd: Sequence[str],
    cwd: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    what: str = "",
) -> subprocess.CompletedProcess:
    """Run a tool and raise FreezeError with its output if it fails."""
    exe = cmd[0]
    resolved = which(exe) if not os.path.isabs(exe) else exe
    if not resolved:
        raise FreezeError(f"'{exe}' was not found on PATH. It is needed to {what or 'continue'}.")
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    proc = subprocess.run(
        [resolved, *cmd[1:]],
        cwd=str(cwd) if cwd else None,
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        out = (proc.stderr or "") + (proc.stdout or "")
        tail = "\n".join(out.strip().splitlines()[-25:])
        raise FreezeError(
            f"{' '.join(cmd[:3])} failed{(' while trying to ' + what) if what else ''}:\n{tail}"
        )
    return proc


_DURATION = re.compile(r"^\s*(\d+)\s*([dhw]?)\s*$")


def parse_cooldown(text: Optional[str]) -> Optional[_dt.timedelta]:
    """'7d', '48h', '2w' or a bare number of days."""
    if text in (None, "", "0", "0d"):
        return None
    m = _DURATION.match(str(text))
    if not m:
        raise FreezeError(f"Can't read cooldown '{text}'. Use a number of days like 7d, or hours like 48h.")
    n, unit = int(m.group(1)), m.group(2) or "d"
    return {"d": _dt.timedelta(days=n), "h": _dt.timedelta(hours=n), "w": _dt.timedelta(weeks=n)}[unit]


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def iso(ts: _dt.datetime) -> str:
    return ts.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")
    return s or "server"


def data_home() -> Path:
    """Where installed copies live. Not a cache: clients run from it."""
    override = os.environ.get("MCP_DEEPFREEZE_HOME")
    if override:
        return Path(override).expanduser()
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "mcp-deepfreeze"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "mcp-deepfreeze"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "mcp-deepfreeze"


SKIP_DIRS = {"__pycache__", ".cache"}
SKIP_SUFFIXES = (".pyc", ".pyo")
# Files the install step itself writes and that may legitimately differ
# between two identical installs.
SKIP_FILES = {".deepfreeze.json"}


def tree_manifest(root: Path) -> dict:
    """{relative path: 'F-:<sha256>' | 'Fx:<sha256>' | 'L:<link target>'} for every file under root.

    Compiled bytecode and cache folders are left out because interpreters
    write them at run time. Symlinks are recorded by their target text and
    never followed.
    """
    root = Path(root)
    out = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        rel_dir = os.path.relpath(dirpath, root)
        keep = []
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if os.path.islink(p):
                rel = os.path.normpath(os.path.join(rel_dir, d)).replace(os.sep, "/")
                out[rel] = "L:" + os.readlink(p)
            elif d not in SKIP_DIRS:
                keep.append(d)
        dirnames[:] = keep
        for name in filenames:
            if name in SKIP_FILES or name.endswith(SKIP_SUFFIXES):
                continue
            p = os.path.join(dirpath, name)
            rel = os.path.normpath(os.path.join(rel_dir, name)).replace(os.sep, "/")
            if os.path.islink(p):
                out[rel] = "L:" + os.readlink(p)
            else:
                execbit = "x" if (not IS_WINDOWS and os.access(p, os.X_OK)) else "-"
                out[rel] = f"F{execbit}:" + sha256_file(Path(p))
    return out


def manifest_digest(manifest: dict) -> str:
    h = hashlib.sha256()
    for rel in sorted(manifest):
        h.update(f"{rel}\0{manifest[rel]}\n".encode("utf-8", "surrogateescape"))
    return h.hexdigest()


def tree_digest(root: Path) -> str:
    """One sha256 for everything tree_manifest() lists."""
    return manifest_digest(tree_manifest(root))


def manifest_changes(old: dict, new: dict, limit: int = 5) -> list:
    changed = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
    lines = []
    for k in changed[:limit]:
        what = "added" if k not in old else "removed" if k not in new else "changed"
        lines.append(f"{what}: {k}")
    if len(changed) > limit:
        lines.append(f"and {len(changed) - limit} more")
    return lines


def ephemeral_python(executable: str) -> bool:
    """True when this interpreter lives in a cache that a package manager may wipe."""
    p = executable.replace("\\", "/").lower()
    return any(m in p for m in ("/uv/cache/", "/archive-v0/", "/pipx/.cache/", "/.cache/uv/", "/uv/archive"))


def unique(items: Iterable[str]) -> list:
    seen, out = set(), []
    for i in items:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out
