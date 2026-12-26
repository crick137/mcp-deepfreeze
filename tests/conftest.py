"""Shared fixtures: an isolated store, a tiny local npm registry and a local wheel folder.

Everything here works offline, so the main suite never touches the internet.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import shutil
import sys
import tarfile
import io
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

HAVE_NPM = shutil.which("npm") is not None and shutil.which("node") is not None
HAVE_UV = shutil.which("uv") is not None

needs_npm = pytest.mark.skipif(not HAVE_NPM, reason="npm and node are needed")
needs_uv = pytest.mark.skipif(not HAVE_UV, reason="uv is needed")

FAKE_SERVER_JS = r"""#!/usr/bin/env node
const dep = require("fake-dep");
const rl = require("readline").createInterface({ input: process.stdin });
rl.on("line", (l) => {
  const m = JSON.parse(l);
  if (m.method === "initialize")
    console.log(JSON.stringify({ jsonrpc: "2.0", id: m.id, result: { protocolVersion: "2025-06-18",
      capabilities: { tools: {} }, serverInfo: { name: "fake-node", version: dep.version } } }));
  else if (m.method === "tools/list")
    console.log(JSON.stringify({ jsonrpc: "2.0", id: m.id, result: { tools: [{ name: "ping",
      inputSchema: { type: "object" } }] } }));
});
"""

FAKE_SERVER_PY = """import json, sys
from fake_dep import VERSION
def main():
    for line in sys.stdin:
        m = json.loads(line)
        if m.get("method") == "initialize":
            print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2025-06-18",
                "capabilities": {"tools": {}}, "serverInfo": {"name": "fake-py", "version": VERSION}}}), flush=True)
        elif m.get("method") == "tools/list":
            print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": [{"name": "ping",
                "inputSchema": {"type": "object"}}]}}), flush=True)
"""


@pytest.fixture(autouse=True)
def store_home(tmp_path, monkeypatch):
    home = tmp_path / "deepfreeze-home"
    monkeypatch.setenv("MCP_DEEPFREEZE_HOME", str(home))
    return home


# ------------------------------------------------------------ npm registry --

def _tgz(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, (content, mode) in files.items():
            data = content.encode()
            info = tarfile.TarInfo("package/" + name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Registry:
    """A minimal npm registry: packuments and tarballs served from memory."""

    def __init__(self):
        self.packages: dict = {}
        self.tarballs: dict = {}
        handler = self._handler()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def publish(self, name: str, version: str, manifest: dict, files: dict,
                time: str = "2026-01-01T00:00:00.000Z") -> None:
        manifest = {"name": name, "version": version, **manifest}
        files = {"package.json": (json.dumps(manifest), 0o644), **files}
        data = _tgz(files)
        fname = f"{name}-{version}.tgz"
        self.tarballs[fname] = data
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
        doc = self.packages.setdefault(name, {"name": name, "dist-tags": {}, "versions": {}, "time": {}})
        doc["versions"][version] = {**manifest, "dist": {
            "tarball": f"{self.url}{name}/-/{fname}", "integrity": integrity,
            "shasum": hashlib.sha1(data).hexdigest()}}
        doc["dist-tags"]["latest"] = version
        doc["time"][version] = time
        doc["time"]["modified"] = max(v for k, v in doc["time"].items() if k != "modified")

    def _handler(self):
        reg = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                path = self.path.split("?", 1)[0].lstrip("/")
                if "/-/" in path:
                    data = reg.tarballs.get(path.split("/-/", 1)[1])
                    ctype = "application/octet-stream"
                else:
                    doc = reg.packages.get(path.replace("%2f", "/").replace("%2F", "/"))
                    data = json.dumps(doc).encode() if doc else None
                    ctype = "application/json"
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return H

    def close(self):
        self.server.shutdown()


@pytest.fixture
def registry(monkeypatch, tmp_path):
    if not HAVE_NPM:
        pytest.skip("npm and node are needed")
    reg = Registry()
    # keep npm away from the real registry, the user's cache and any proxy
    monkeypatch.setenv("npm_config_registry", reg.url)
    monkeypatch.setenv("npm_config_cache", str(tmp_path / "npm-cache"))
    monkeypatch.setenv("npm_config_update_notifier", "false")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    reg.publish("fake-dep", "1.0.0", {"main": "index.js"},
                {"index.js": ("module.exports = { version: '1.0.0' };\n", 0o644)})
    reg.publish("fake-mcp-server", "1.0.0",
                {"bin": {"fake-mcp-server": "server.js"}, "dependencies": {"fake-dep": "^1.0.0"}},
                {"server.js": (FAKE_SERVER_JS, 0o755)})
    yield reg
    reg.close()


# ------------------------------------------------------------- wheel folder --

def make_wheel(folder: Path, dist: str, version: str, files: dict, requires=(), scripts=None) -> Path:
    mod = dist.replace("-", "_")
    info = f"{mod}-{version}.dist-info"
    meta = f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n" + "".join(
        f"Requires-Dist: {r}\n" for r in requires)
    allf = dict(files)
    allf[f"{info}/METADATA"] = meta
    allf[f"{info}/WHEEL"] = "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    if scripts:
        allf[f"{info}/entry_points.txt"] = "[console_scripts]\n" + "".join(f"{k} = {v}\n" for k, v in scripts.items())
    rec = []
    for k, v in allf.items():
        d = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
        rec.append(f"{k},sha256={d},{len(v.encode())}")
    rec.append(f"{info}/RECORD,,")
    allf[f"{info}/RECORD"] = "\n".join(rec) + "\n"
    path = folder / f"{mod}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as z:
        for k, v in allf.items():
            z.writestr(k, v)
    return path


@pytest.fixture
def wheels(tmp_path, monkeypatch):
    if not HAVE_UV:
        pytest.skip("uv is needed")
    folder = tmp_path / "wheels"
    folder.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    make_wheel(folder, "fake-dep", "1.0.0", {"fake_dep/__init__.py": "VERSION = '1.0.0'\n"})
    make_wheel(folder, "fake-mcp-server", "1.0.0", {"fake_mcp_server/__init__.py": FAKE_SERVER_PY},
               requires=["fake-dep>=1.0"], scripts={"fake-mcp-server": "fake_mcp_server:main"})
    return folder


def write_config(path: Path, servers: dict, key: str = "mcpServers") -> Path:
    path.write_text(json.dumps({key: servers}, indent=2) + "\n", encoding="utf-8")
    return path
