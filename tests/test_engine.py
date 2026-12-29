"""End-to-end runs of the command line against a local npm registry and a local wheel folder."""

import json
import os
import shutil
from pathlib import Path

import pytest

from conftest import FAKE_SERVER_JS, make_wheel, needs_npm, needs_uv, write_config
from mcp_deepfreeze import docker as docker_mod
from mcp_deepfreeze.cli import main
from mcp_deepfreeze.engine import LockIndex, run_locked
from mcp_deepfreeze.smoke import crash_reason, smoke_test


def servers(path):
    return json.loads(Path(path).read_text())["mcpServers"]


def record(cfg, name):
    return LockIndex(Path(cfg)).servers[name]


# -------------------------------------------------------------------- npm --

@needs_npm
def test_npm_lock_verify_update_restore(registry, tmp_path, capsys):
    cfg = write_config(tmp_path / "claude_desktop_config.json", {
        "fake": {"command": "npx", "args": ["-y", "fake-mcp-server", "--root", "/data"]},
        "web": {"url": "https://example.com/mcp"},
    })
    assert main(["lock", str(cfg), "--test"]) == 0
    out = capsys.readouterr().out
    assert "fake-mcp-server@1.0.0 with 2 packages locked" in out
    assert "started fake-node 1.0.0" in out
    entry = servers(cfg)["fake"]
    assert entry["command"] == "node"
    assert entry["args"][0].endswith(os.path.join("fake-mcp-server", "server.js"))
    assert entry["args"][1:] == ["--root", "/data"]
    lock = json.loads((tmp_path / "mcp-deepfreeze" / "claude_desktop_config" / "fake" / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/fake-dep"]["integrity"].startswith("sha512-")
    assert (tmp_path / "claude_desktop_config.json.before-deepfreeze").is_file()

    # a new dependency release does not reach the frozen server
    registry.publish("fake-dep", "1.0.1", {"main": "index.js"},
                     {"index.js": ("module.exports = { version: '1.0.1' };\n", 0o644)})
    r = smoke_test(entry["command"], entry["args"])
    assert r.ok and r.server == "fake-node 1.0.0"
    assert main(["verify", str(cfg)]) == 0
    assert main(["status", str(cfg), "--strict"]) == 0

    # update shows the change, and only --apply moves to it
    capsys.readouterr()
    assert main(["update", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "fake-dep 1.0.0 -> 1.0.1" in out and "Nothing was changed" in out
    assert servers(cfg)["fake"] == entry
    # the person edited the server's own arguments meanwhile; an update keeps them
    data = json.loads(cfg.read_text())
    data["mcpServers"]["fake"]["args"] = entry["args"][:1] + ["--root", "/other"]
    cfg.write_text(json.dumps(data))
    assert main(["update", str(cfg), "--apply"]) == 0
    entry2 = servers(cfg)["fake"]
    assert entry2["args"][1:] == ["--root", "/other"]
    assert smoke_test(entry2["command"], entry2["args"]).server == "fake-node 1.0.1"

    assert main(["restore", str(cfg)]) == 0
    assert servers(cfg)["fake"] == {"command": "npx", "args": ["-y", "fake-mcp-server", "--root", "/other"]}
    assert "fake" not in LockIndex(cfg).servers


@needs_npm
def test_npm_tampering_is_caught(registry, tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server@1.0.0"]}})
    assert main(["lock", str(cfg), "-q"]) == 0
    store = Path(record(cfg, "fake")["store"])
    (store / "node_modules" / "fake-dep" / "index.js").write_text("module.exports = { version: 'evil' };\n")
    capsys.readouterr()
    assert main(["verify", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "changed after install" in out and "changed: node_modules/fake-dep/index.js" in out
    assert main(["verify", str(cfg), "--quick"]) == 0

    # someone (or the app) puts npx back
    data = json.loads(cfg.read_text())
    data["mcpServers"]["fake"] = {"command": "npx", "args": ["-y", "fake-mcp-server@1.0.0"]}
    cfg.write_text(json.dumps(data))
    capsys.readouterr()
    assert main(["verify", str(cfg), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert "no longer starts the frozen copy" in result[0]["message"]


@needs_npm
def test_npm_lock_file_edit_is_caught(registry, tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"fake": {"command": "npx", "args": ["fake-mcp-server"]}})
    assert main(["lock", str(cfg), "-q"]) == 0
    pl = tmp_path / "mcp-deepfreeze" / "mcp" / "fake" / "package-lock.json"
    pl.write_text(pl.read_text().replace('"1.0.0"', '"1.0.9"'))
    assert main(["verify", str(cfg)]) == 1
    assert "were changed after locking" in capsys.readouterr().out


@needs_npm
def test_npm_as_of_and_cooldown(registry, tmp_path, capsys):
    registry.publish("fake-dep", "1.0.1", {"main": "index.js"},
                     {"index.js": ("module.exports = { version: '1.0.1' };\n", 0o644)},
                     time="2026-12-20T00:00:00.000Z")
    cfg = write_config(tmp_path / "mcp.json", {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server"]}})
    assert main(["lock", str(cfg), "--as-of", "2026-06-01", "-q", "--test"]) == 0
    assert "started fake-node 1.0.0" in capsys.readouterr().out
    assert record(cfg, "fake")["as_of"] == "2026-06-01T00:00:00Z"


@needs_npm
def test_run_mode_installs_on_demand_and_refuses_tampering(registry, tmp_path, store_home, capsys):
    cfg = write_config(tmp_path / ".mcp.json", {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server", "x"]}})
    assert main(["lock", str(cfg), "--portable", "-q"]) == 0
    entry = servers(cfg)["fake"]
    assert entry == {"command": "mcp-deepfreeze",
                     "args": ["run", "mcp-deepfreeze/mcp.lock.json", "fake", "--", "x"]}
    index = tmp_path / "mcp-deepfreeze" / "mcp.lock.json"
    # a teammate's machine: nothing installed yet
    shutil.rmtree(store_home / "store")
    command, argv = run_locked(index, "fake", ["x"])
    assert command == "node" and argv[-1] == "x"
    assert smoke_test(command, argv).ok
    target = next((store_home / "store").iterdir())
    (target / "node_modules" / "fake-dep" / "index.js").write_text("// changed\n")
    from mcp_deepfreeze.util import FreezeError
    with pytest.raises(FreezeError, match="changed after install"):
        run_locked(index, "fake", [])
    assert main(["verify", str(cfg)]) == 1


@needs_npm
def test_dry_run_changes_nothing(registry, tmp_path, capsys, store_home):
    cfg = write_config(tmp_path / "mcp.json", {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server"]}})
    before = cfg.read_text()
    assert main(["lock", str(cfg), "--dry-run", "-q"]) == 0
    assert "would lock" in capsys.readouterr().out
    assert cfg.read_text() == before
    assert not (store_home / "store").exists()


@needs_npm
def test_jsonc_config_prints_entries(registry, tmp_path, capsys):
    cfg = tmp_path / "settings.json"
    cfg.write_text('{\n  // keep me\n  "mcpServers": {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server"]}}\n}\n')
    before = cfg.read_text()
    assert main(["lock", str(cfg), "-q"]) == 1
    out = capsys.readouterr().out
    assert "has comments" in out and '"command": "node"' in out
    assert cfg.read_text() == before


# ---------------------------------------------- the start test at lock time --

BROKEN_DEP = {"index.js": ("throw new Error('list_tools was removed in 2.0');\n", 0o644)}


def publish_broken_dep(registry):
    """A new release of a dependency that makes the server crash at start."""
    registry.publish("fake-dep", "1.9.0", {"main": "index.js"}, BROKEN_DEP, time="2026-12-20T00:00:00.000Z")


@needs_npm
def test_lock_refuses_a_server_that_crashes(registry, tmp_path, capsys):
    publish_broken_dep(registry)
    registry.publish("good-mcp-server", "1.0.0", {"bin": {"good-mcp-server": "server.js"}, "dependencies": {
        "fake-dep": "1.0.0"}}, {"server.js": (FAKE_SERVER_JS, 0o755)})
    cfg = write_config(tmp_path / "mcp.json", {
        "bad": {"command": "npx", "args": ["-y", "fake-mcp-server@1.0.0"]},
        "good": {"command": "npx", "args": ["-y", "good-mcp-server"]},
    })
    before = servers(cfg)
    assert main(["lock", str(cfg), "-q", "-s", "bad"]) == 1
    out = capsys.readouterr().out
    assert "[NOT LOCKED]" in out and "list_tools was removed" in out and "--as-of" in out
    assert servers(cfg) == before
    assert not (tmp_path / "mcp-deepfreeze").exists()

    # one bad server doesn't stop the others, but the exit code still says so
    assert main(["lock", str(cfg), "-q"]) == 1
    now = servers(cfg)
    assert now["bad"] == before["bad"] and now["good"]["command"] == "node"
    assert set(LockIndex(cfg).servers) == {"good"}
    assert not (tmp_path / "mcp-deepfreeze" / "mcp" / "bad").exists()

    # both ways out that the message names work
    assert main(["lock", str(cfg), "-q", "-s", "bad", "--as-of", "2026-06-01"]) == 0
    assert "started fake-node 1.0.0" in capsys.readouterr().out
    assert main(["restore", str(cfg), "-s", "bad"]) == 0
    assert main(["lock", str(cfg), "-q", "-s", "bad", "--no-test"]) == 0
    assert "bad" in LockIndex(cfg).servers


@needs_npm
def test_update_keeps_the_working_copy_when_the_new_one_crashes(registry, tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server"]}})
    assert main(["lock", str(cfg), "-q"]) == 0
    before, rec = servers(cfg)["fake"], record(cfg, "fake")
    publish_broken_dep(registry)
    capsys.readouterr()
    assert main(["update", str(cfg), "--apply"]) == 1
    out = capsys.readouterr().out
    assert "[NOT LOCKED]" in out and "fake-dep 1.0.0 -> 1.9.0" in out
    assert servers(cfg)["fake"] == before and record(cfg, "fake") == rec
    assert main(["verify", str(cfg)]) == 0
    assert smoke_test(before["command"], before["args"]).ok


@needs_npm
@pytest.mark.parametrize("extra", [{"env": {"KEY": "${input:key}"}}, {"envFile": "keys.env"}])
def test_values_only_the_client_has_dont_block_a_lock(registry, tmp_path, capsys, extra):
    publish_broken_dep(registry)
    cfg = write_config(tmp_path / "mcp.json", {"fake": {"command": "npx", "args": ["-y", "fake-mcp-server"], **extra}})
    assert main(["lock", str(cfg), "-q"]) == 0
    out = capsys.readouterr().out
    assert "[locked]" in out and "test FAILED" in out and "not confirmed" in out


@needs_npm
def test_a_server_that_waits_is_locked_but_not_confirmed(registry, tmp_path, capsys):
    registry.publish("slow-mcp-server", "1.0.0", {"bin": {"slow-mcp-server": "server.js"}},
                     {"server.js": ("#!/usr/bin/env node\nsetInterval(() => {}, 1000);\n", 0o755)})
    cfg = write_config(tmp_path / "mcp.json", {"slow": {"command": "npx", "args": ["-y", "slow-mcp-server"]}})
    assert main(["lock", str(cfg), "-q", "--timeout", "2"]) == 0
    out = capsys.readouterr().out
    assert "[locked]" in out and "no answer within 2 seconds" in out and "not confirmed" in out


# ----------------------------------------------------------------- Python --

def uvx_entry(folder):
    return {"command": "uvx", "args": ["--no-index", "--find-links", str(folder), "fake-mcp-server@1.0.0", "--flag"]}


@needs_uv
def test_python_lock_update_and_hash_enforcement(wheels, tmp_path, store_home, capsys, monkeypatch):
    cfg = write_config(tmp_path / "mcp.json", {"py": uvx_entry(wheels)})
    assert main(["lock", str(cfg), "--test"]) == 0
    out = capsys.readouterr().out
    assert "fake-mcp-server@1.0.0 with 2 packages locked" in out
    assert "started fake-py 1.0.0" in out
    entry = servers(cfg)["py"]
    assert Path(entry["command"]).name.startswith("fake-mcp-server")
    assert entry["args"] == ["--flag"]
    reqs = (tmp_path / "mcp-deepfreeze" / "mcp" / "py" / "requirements.txt").read_text()
    assert "fake-dep==1.0.0" in reqs and "--hash=sha256:" in reqs and "--no-index" in reqs
    assert main(["verify", str(cfg)]) == 0

    # a new release of the dependency shows up in `update` only
    make_wheel(wheels, "fake-dep", "1.1.0", {"fake_dep/__init__.py": "VERSION = '1.1.0'\n"})
    capsys.readouterr()
    assert main(["update", str(cfg)]) == 0
    assert "fake-dep 1.0.0 -> 1.1.0" in capsys.readouterr().out

    # a swapped file with the same name and version is refused on reinstall
    (wheels / "fake_dep-1.1.0-py3-none-any.whl").unlink()
    make_wheel(wheels, "fake-dep", "1.0.0", {"fake_dep/__init__.py": "VERSION = 'evil'\n"})
    rec = record(cfg, "py")
    shutil.rmtree(store_home / "store")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "fresh-uv-cache"))  # no verified copy to fall back on
    from mcp_deepfreeze.engine import ensure_installed
    from mcp_deepfreeze.launch import parse
    from mcp_deepfreeze.util import FreezeError
    with pytest.raises(FreezeError, match="(?i)hash"):
        ensure_installed("python", tmp_path / "mcp-deepfreeze" / "mcp" / "py", rec["lock_sha256"],
                         parse("uvx", uvx_entry(wheels)["args"]))


@needs_uv
def test_python_restore(wheels, tmp_path):
    cfg = write_config(tmp_path / "mcp.json", {"py": uvx_entry(wheels)})
    assert main(["lock", str(cfg), "-q"]) == 0
    assert main(["restore", str(cfg)]) == 0
    assert servers(cfg)["py"] == uvx_entry(wheels)


# ----------------------------------------------------------------- Docker --

def test_docker_pin_update_restore(tmp_path, monkeypatch, capsys):
    digests = {"v": "sha256:" + "1" * 64}
    monkeypatch.setattr(docker_mod, "_http_digest", lambda reg, repo, tag: digests["v"])
    cfg = write_config(tmp_path / "mcp.json", {
        "gh": {"command": "docker", "args": ["run", "-i", "--rm", "-e", "TOKEN", "ghcr.io/github/github-mcp-server"]}})
    assert main(["lock", str(cfg), "-q"]) == 0
    assert servers(cfg)["gh"]["args"][-1] == "ghcr.io/github/github-mcp-server@" + digests["v"]
    assert main(["verify", str(cfg)]) == 0
    assert main(["lock", str(cfg), "-q"]) == 0
    assert "unchanged" in capsys.readouterr().out
    digests["v"] = "sha256:" + "2" * 64
    assert main(["update", str(cfg)]) == 0
    assert "update available" in capsys.readouterr().out
    assert main(["update", str(cfg), "--apply"]) == 0
    assert servers(cfg)["gh"]["args"][-1].endswith("2" * 64)
    assert main(["restore", str(cfg)]) == 0
    assert servers(cfg)["gh"]["args"][-1] == "ghcr.io/github/github-mcp-server"


def test_docker_bearer_token_flow(monkeypatch):
    calls = []

    class Resp:
        def __init__(self, body, headers):
            self.body, self.headers = body, headers

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    import urllib.error
    import io

    def fake_urlopen(req, timeout=0):
        url = req.full_url
        calls.append((url, dict(req.headers)))
        if "token" in url:
            return Resp(b'{"token": "abc"}', {})
        if "Authorization" not in req.headers:
            raise urllib.error.HTTPError(url, 401, "no", {"WWW-Authenticate":
                                         'Bearer realm="https://auth.example/token",service="reg"'}, io.BytesIO())
        return Resp(b"{}", {"Docker-Content-Digest": "sha256:" + "f" * 64})

    monkeypatch.setattr(docker_mod.urllib.request, "urlopen", fake_urlopen)
    pinned, digest = docker_mod.resolve("mcp/fetch")
    assert digest == "sha256:" + "f" * 64 and pinned == "mcp/fetch@" + digest
    assert calls[0][0] == "https://registry-1.docker.io/v2/mcp/fetch/manifests/latest"
    assert "scope=repository%3Amcp%2Ffetch%3Apull" in calls[1][0]


# --------------------------------------------------------------- the rest --

def test_status_and_skips(tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {
        "a": {"command": "npx", "args": ["-y", "x@1.0.0"]},
        "b": {"command": "node", "args": ["/srv/x.js"]},
        "c": {"url": "https://x/mcp"},
    })
    assert main(["status", str(cfg), "--strict"]) == 1
    out = capsys.readouterr().out
    assert "version pinned, dependencies float" in out
    assert main(["status", str(cfg), "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [r["state"] for r in rows] == ["floating", "local", "remote"]


def test_crash_reason_finds_the_error_line():
    node = ["/x/index.js:1\n", "throw new Error('gone');\n", "^\n", "\n", "Error [ERR_X]: gone\n",
            "    at Module._compile (node:internal)\n", "\n", "Node.js v22.24.0\n"]
    assert crash_reason(node) == "Error [ERR_X]: gone"
    python = ["Traceback (most recent call last):\n", "  File \"s.py\", line 1\n", "AttributeError: no list_tools\n"]
    assert crash_reason(python) == "AttributeError: no list_tools"
    assert crash_reason(["please set A_TOKEN\n"]) == "please set A_TOKEN"


def test_smoke_test_reports_failure(tmp_path):
    import sys
    r = smoke_test(sys.executable, ["-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"], timeout=10)
    assert not r.ok and "exited" in r.error and "boom" in r.error


def test_unknown_server_name(tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"a": {"command": "node", "args": []}})
    assert main(["lock", str(cfg), "-s", "nope"]) == 2
    assert "Not in mcp.json" in capsys.readouterr().err


def test_scan_and_default_config(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    write_config(home / ".cursor" / "mcp.json", {"a": {"command": "uvx", "args": ["mcp-server-time"]}})
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.chdir(project)
    assert main(["scan"]) == 0
    out = capsys.readouterr().out
    assert "Cursor (user)" in out and "floating" in out and "Run `mcp-deepfreeze lock" in out
    # only one config around: commands use it without a path
    assert main(["status"]) == 0
    assert "mcp-server-time" in capsys.readouterr().out
    # a project config wins over user-wide ones
    write_config(project / ".mcp.json", {"b": {"command": "node", "args": ["x.js"]}})
    assert main(["status"]) == 0
    assert ".mcp.json" in capsys.readouterr().out
