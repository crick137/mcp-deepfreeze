"""Start a server once and check that it answers MCP's opening handshake.

Sends `initialize`, `notifications/initialized` and `tools/list` over stdio
(newline-delimited JSON-RPC) and reports the server's name and tools.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from . import __version__
from .util import which

PROTOCOL = "2025-06-18"


@dataclass
class SmokeResult:
    ok: bool
    server: str = ""
    tools: List[str] = field(default_factory=list)
    error: str = ""
    seconds: float = 0.0
    timed_out: bool = False  # still running, but gave no answer in time


def _reader(stream, q: "queue.Queue[Optional[str]]") -> None:
    for line in iter(stream.readline, ""):
        q.put(line)
    q.put(None)


_ERROR_LINE = re.compile(r"[\s|]*((?:\w+\.)*\w*(?:Error|Exception)\b(?: \[\w+\])?: .+)")


def crash_reason(err_lines: List[str]) -> str:
    """The error in a server's stderr. Node prints it above the stack trace and
    Python below it, so take the last line that names an error, or else the end."""
    for line in reversed(err_lines):
        m = _ERROR_LINE.match(line)
        if m:
            return m.group(1).strip()
    return " | ".join(line.strip() for line in err_lines[-4:] if line.strip())


def smoke_test(command: str, args: List[str], env: Optional[Dict[str, str]] = None,
               timeout: float = 60.0, cwd: Optional[str] = None) -> SmokeResult:
    start = time.monotonic()
    exe = command if os.path.isabs(command) else (which(command) or command)
    full_env = dict(os.environ)
    full_env.update(env or {})
    try:
        proc = subprocess.Popen(
            [exe, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=full_env, cwd=cwd, bufsize=1,
        )
    except OSError as e:
        return SmokeResult(False, error=f"could not start: {e}")
    out_q: "queue.Queue[Optional[str]]" = queue.Queue()
    err_lines: List[str] = []
    threading.Thread(target=_reader, args=(proc.stdout, out_q), daemon=True).start()
    threading.Thread(target=lambda: err_lines.extend(iter(proc.stderr.readline, "")), daemon=True).start()

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def wait_for(msg_id: int) -> dict:
        deadline = start + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no answer within {int(timeout)} seconds")
            try:
                line = out_q.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                raise EOFError("the server exited")
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == msg_id and ("result" in msg or "error" in msg):
                return msg

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "mcp-deepfreeze", "version": __version__}}})
        init = wait_for(1)
        if "error" in init:
            raise RuntimeError(f"initialize failed: {init['error']}")
        info = init["result"].get("serverInfo", {})
        server = f"{info.get('name', '?')} {info.get('version', '')}".strip()
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools: List[str] = []
        if "tools" in init["result"].get("capabilities", {}):
            listed = wait_for_tools(send, wait_for)
            tools = listed
        return SmokeResult(True, server, tools, seconds=time.monotonic() - start)
    except (TimeoutError, EOFError, RuntimeError, BrokenPipeError, OSError, KeyError) as e:
        time.sleep(0.2)
        tail = crash_reason(list(err_lines))
        return SmokeResult(False, error=str(e) + (f" ({tail})" if tail else ""), seconds=time.monotonic() - start,
                           timed_out=isinstance(e, TimeoutError))
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def wait_for_tools(send, wait_for) -> List[str]:
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    msg = wait_for(2)
    if "error" in msg:
        raise RuntimeError(f"tools/list failed: {msg['error']}")
    return [t.get("name", "?") for t in msg["result"].get("tools", [])]
