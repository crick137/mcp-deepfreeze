"""Command line for mcp-deepfreeze."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from .config import ClientConfig, default_config, find_configs
from .engine import (MODES, LockIndex, Options, Outcome, gc, lock_server, restore_server, run_locked,
                     status_rows, update_server, verify_server)
from .smoke import smoke_test
from .util import FreezeError, IS_WINDOWS

MARK = {"locked": "[locked]", "not-locked": "[NOT LOCKED]", "would-lock": "[would lock]", "unchanged": "[unchanged]", "skipped": "[skipped]",
        "error": "[ERROR]", "ok": "[ok]", "problem": "[PROBLEM]", "would-update": "[update available]",
        "restored": "[restored]", "pinned": "[pinned]"}


def _say(msg: str = "") -> None:
    print(msg, flush=True)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _print_outcome(o: Outcome) -> None:
    _say(f"{MARK.get(o.status, o.status):<18} {o.name}: {o.message}")
    if o.smoke is None or o.smoke.ok:
        _print_details(o)
    if o.smoke is not None:
        s = o.smoke
        if s.ok:
            tools = ", ".join(s.tools[:8]) + (f" and {len(s.tools) - 8} more" if len(s.tools) > 8 else "")
            _say(f"{'':<20} test: started {s.server} in {s.seconds:.1f}s, {len(s.tools)} tools"
                 + (f" ({tools})" if tools else ""))
        else:
            _say(f"{'':<20} test FAILED: {s.error}")
            _print_details(o)  # what to do about it reads best after the reason


def _print_details(o: Outcome) -> None:
    for d in o.details:
        _say(f"{'':<20} {d}")


def _load(args) -> tuple:
    path = Path(args.config).expanduser() if args.config else default_config()
    cfg = ClientConfig(path)
    index = LockIndex(cfg.path, Path(args.lock_dir) if args.lock_dir else None)
    return cfg, index


def _names(cfg: ClientConfig, wanted: Optional[List[str]]) -> List[str]:
    names = [s.name for s in cfg.servers()]
    if not wanted:
        return names
    missing = [w for w in wanted if w not in names]
    if missing:
        raise FreezeError(f"Not in {cfg.path.name}: {', '.join(missing)}. Servers there: {', '.join(names) or 'none'}")
    return list(wanted)


def _save(cfg: ClientConfig, index: LockIndex, changed: bool, backup: bool = True) -> int:
    if index.servers or index.path.is_file():
        index.save()
    if not changed:
        return 0
    if not cfg.can_write():
        _say("")
        _say(f"{cfg.path} has comments, so it was not rewritten. Replace these entries in it by hand:")
        for name in index.servers:
            if cfg.get(name):
                _say(cfg.render_entry(name))
        return 1
    bak = cfg.save(backup=backup)
    _say("")
    _say(f"Updated {cfg.path}" + (f" (previous version kept as {bak.name})" if bak else ""))
    _say(f"Lock written to {index.path}")
    _say("Restart the MCP client so it picks up the change.")
    return 0


# ---------------------------------------------------------------- commands --

def cmd_lock(args) -> int:
    cfg, index = _load(args)
    opts = Options(mode="run" if args.portable else args.mode, cooldown=args.cooldown, as_of=args.as_of,
                   allow_scripts=args.allow_scripts, test=args.test, test_timeout=args.timeout,
                   dry_run=args.dry_run, portable=args.portable,
                   log=(lambda m: _err(f"  ... {m}")) if not args.quiet else None)
    failed = changed = False
    for name in _names(cfg, args.server):
        entry = cfg.get(name)
        try:
            o = lock_server(cfg, index, entry, opts)
        except FreezeError as e:
            o = Outcome(name, "error", str(e).splitlines()[0], str(e).splitlines()[1:6])
        _print_outcome(o)
        failed |= o.status in ("error", "not-locked")
        changed |= o.status == "locked"
    if args.dry_run:
        return 1 if failed else 0
    rc = _save(cfg, index, changed, backup=not args.no_backup)
    return 1 if failed or rc else 0


def cmd_verify(args) -> int:
    cfg, index = _load(args)
    results = [verify_server(cfg, index, n, deep=not args.quick) for n in _names(cfg, args.server)]
    for extra in sorted(set(index.servers) - {s.name for s in cfg.servers()}):
        if not args.server:
            results.append(verify_server(cfg, index, extra))
    if args.json:
        _say(json.dumps([r.as_dict() for r in results], indent=2))
    else:
        for r in results:
            _print_outcome(r)
    bad = [r for r in results if r.status == "problem"]
    if not args.json:
        _say("")
        _say(f"{len(bad)} problem(s) in {len(results)} server(s)." if bad else f"All {len(results)} server(s) check out.")
    return 1 if bad else 0


def cmd_status(args) -> int:
    cfg, index = _load(args)
    rows = status_rows(cfg, index)
    if args.json:
        _say(json.dumps([{"server": n, "state": s, "detail": d} for n, s, d in rows], indent=2))
    else:
        _say(f"{cfg.path}")
        width = max((len(n) for n, _, _ in rows), default=4)
        for n, s, d in rows:
            _say(f"  {n:<{width}}  {s:<9} {d}")
        if not rows:
            _say("  (no servers)")
    bad = [r for r in rows if r[1] in ("floating", "drifted")]
    return 1 if (args.strict and bad) else 0


def cmd_scan(args) -> int:
    found = find_configs()
    if not found:
        _say("No MCP client configs with servers were found in the usual places.")
        return 0
    floating = 0
    for label, path in found:
        try:
            cfg = ClientConfig(path)
            index = LockIndex(cfg.path)
            rows = status_rows(cfg, index)
        except FreezeError as e:
            _say(f"{label}: {path}\n  can't read it: {e}")
            continue
        _say(f"{label}: {path}")
        width = max((len(n) for n, _, _ in rows), default=4)
        for n, s, d in rows:
            _say(f"  {n:<{width}}  {s:<9} {d}")
            floating += s in ("floating", "drifted")
        _say("")
    if floating:
        _say(f"{floating} server(s) can change code without you knowing. "
             "Run `mcp-deepfreeze lock <config>` to freeze them.")
    return 0


def cmd_update(args) -> int:
    cfg, index = _load(args)
    opts = Options(cooldown=args.cooldown, as_of=args.as_of, test=args.test, test_timeout=args.timeout,
                   log=(lambda m: _err(f"  ... {m}")))
    changed = failed = False
    for name in _names(cfg, args.server):
        if name not in index.servers:
            continue
        try:
            o = update_server(cfg, index, name, opts, apply=args.apply)
        except FreezeError as e:
            o = Outcome(name, "error", str(e).splitlines()[0], str(e).splitlines()[1:6])
        _print_outcome(o)
        changed |= o.status == "locked"
        failed |= o.status in ("error", "not-locked")
    if not args.apply:
        if not index.servers:
            _say("Nothing is frozen in this config yet.")
        else:
            _say("")
            _say("Nothing was changed. Run again with --apply to move to the new versions.")
        return 1 if failed else 0
    return 1 if (_save(cfg, index, changed) or failed) else 0


def cmd_restore(args) -> int:
    cfg, index = _load(args)
    changed = False
    for name in _names(cfg, args.server):
        o = restore_server(cfg, index, name)
        if o.status != "skipped" or args.server:
            _print_outcome(o)
        changed |= o.status == "restored"
    return _save(cfg, index, changed)


def cmd_test(args) -> int:
    cfg, _ = _load(args)
    failed = False
    for name in _names(cfg, args.server):
        e = cfg.get(name)
        if not e.command:
            continue
        r = smoke_test(e.command, e.args, e.env, args.timeout)
        o = Outcome(name, "ok" if r.ok else "problem", "starts and answers" if r.ok else "doesn't start")
        o.smoke = r
        _print_outcome(o)
        failed |= not r.ok
    return 1 if failed else 0


def cmd_gc(args) -> int:
    indexes = []
    paths = [Path(p) for p in args.configs] or [p for _, p in find_configs()]
    for p in paths:
        try:
            indexes.append(LockIndex(ClientConfig(p).path))
        except FreezeError as e:
            _err(f"skipping {p}: {e}")
    unused = gc(indexes, apply=args.apply)
    if not unused:
        _say("No unused installed copies.")
        return 0
    for p in unused:
        _say(("removed " if args.apply else "unused  ") + str(p))
    if not args.apply:
        _say("")
        _say("Only copies used by these configs are kept: " + ", ".join(str(p) for p in paths))
        _say("Run again with --apply to delete the unused ones.")
    return 0


def cmd_run(args) -> int:
    extra = list(args.server_args)
    if extra[:1] == ["--"]:
        extra = extra[1:]
    command, argv = run_locked(Path(args.index), args.name, extra, check=not args.no_check)
    if IS_WINDOWS:
        return subprocess.call([command, *argv])
    sys.stdout.flush()
    os.execvp(command, [command, *argv])
    return 0  # not reached


# ------------------------------------------------------------------ parser --

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mcp-deepfreeze",
        description="Lock every dependency your local MCP servers run, so npx, uvx and docker "
                    "can't quietly pull new code each time a server starts.",
    )
    p.add_argument("--version", action="version", version=f"mcp-deepfreeze {__version__}")
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    def common(sp, server=True):
        sp.add_argument("config", nargs="?", help="client config file (default: the one found here)")
        sp.add_argument("--lock-dir", help="where to keep the lock (default: mcp-deepfreeze/ next to the config)")
        if server:
            sp.add_argument("-s", "--server", action="append", help="only this server (repeatable)")

    sp = sub.add_parser("scan", help="find MCP configs on this computer and show which servers float")
    sp.set_defaults(func=cmd_scan)

    sp = sub.add_parser("status", help="show each server's state: frozen, floating, drifted, local or remote")
    common(sp, server=False)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--strict", action="store_true", help="exit 1 if any server floats or drifted (for CI)")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("lock", help="resolve, hash-lock and install each server, and point the config at it")
    common(sp)
    sp.add_argument("--mode", choices=MODES, default="direct",
                    help="direct: the config starts the installed copy itself (default). "
                         "run: it starts through `mcp-deepfreeze run`, which checks the copy at every start")
    sp.add_argument("--portable", action="store_true",
                    help="run mode with a relative lock path, for a project config you commit")
    sp.add_argument("--cooldown", metavar="AGE",
                    help="ignore releases newer than this, e.g. 7d or 48h (npm --before / uv --exclude-newer)")
    sp.add_argument("--as-of", metavar="DATE",
                    help="lock the tree as it was on this date, e.g. to revive an old pin that newer dependencies broke")
    sp.add_argument("--allow-scripts", action="store_true", help="let npm install scripts run (off by default)")
    sp.add_argument("--test", action=argparse.BooleanOptionalAction, default=True,
                    help="start each locked copy once and list its tools; one that doesn't start is not locked. "
                         "On by default; --no-test locks without starting anything")
    sp.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for a server to answer (default 60)")
    sp.add_argument("--dry-run", action="store_true", help="resolve and report, change nothing")
    sp.add_argument("--no-backup", action="store_true", help="don't keep a copy of the config before changing it")
    sp.add_argument("-q", "--quiet", action="store_true")
    sp.set_defaults(func=cmd_lock)

    sp = sub.add_parser("verify", help="check that nothing changed since locking (exit 1 if something did)")
    common(sp)
    sp.add_argument("--quick", action="store_true", help="skip re-hashing the installed files")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("update", help="show what a fresh resolve would change; --apply moves the lock forward")
    common(sp)
    sp.add_argument("--apply", action="store_true")
    sp.add_argument("--cooldown", metavar="AGE", help="override the cooldown saved in the lock")
    sp.add_argument("--as-of", metavar="DATE", help="resolve as of this date instead of now")
    sp.add_argument("--test", action=argparse.BooleanOptionalAction, default=True,
                    help="with --apply, start each updated copy once and keep the old one if it doesn't start. "
                         "On by default; --no-test skips it")
    sp.add_argument("--timeout", type=float, default=60.0)
    sp.set_defaults(func=cmd_update)

    sp = sub.add_parser("restore", help="put the original npx/uvx/docker commands back")
    common(sp)
    sp.set_defaults(func=cmd_restore)

    sp = sub.add_parser("test", help="start each configured server once and list its tools")
    common(sp)
    sp.add_argument("--timeout", type=float, default=60.0)
    sp.set_defaults(func=cmd_test)

    sp = sub.add_parser("gc", help="delete installed copies no config uses any more")
    sp.add_argument("configs", nargs="*", help="configs whose copies to keep (default: all found)")
    sp.add_argument("--apply", action="store_true")
    sp.set_defaults(func=cmd_gc)

    sp = sub.add_parser("run", help="(used in configs) check and start a locked server")
    sp.add_argument("index", help="the .lock.json file")
    sp.add_argument("name", help="server name")
    sp.add_argument("server_args", nargs=argparse.REMAINDER)
    sp.add_argument("--no-check", action="store_true", help="skip re-hashing the installed files")
    sp.set_defaults(func=cmd_run)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except FreezeError as e:
        _err(f"mcp-deepfreeze: {e}")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
