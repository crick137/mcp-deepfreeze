"""npm install scripts that download files: they're off by default, and with
--allow-scripts what they write is pinned in the lock, per platform."""

import json
import shutil
from pathlib import Path

import pytest

from conftest import FAKE_SERVER_JS, write_config
from mcp_deepfreeze import npm as npm_mod
from mcp_deepfreeze.cli import main
from mcp_deepfreeze.engine import LockIndex, run_locked
from mcp_deepfreeze.smoke import smoke_test
from mcp_deepfreeze.util import FreezeError

# A postinstall script that "downloads" a prebuilt binary. The download is a
# copy of whatever file FAKE_DOWNLOAD names, so a test can change what the
# "server" hands out between installs, the way a release asset can change.
FETCH_JS = r"""const fs = require("fs");
fs.mkdirSync("prebuilt", { recursive: true });
fs.copyFileSync(process.env.FAKE_DOWNLOAD, "prebuilt/native.bin");
"""

NATIVE_INDEX_JS = r"""const fs = require("fs"), path = require("path");
const p = path.join(__dirname, "prebuilt", "native.bin");
if (!fs.existsSync(p)) { console.error("native.bin is missing: the install script didn't run"); process.exit(1); }
module.exports = { version: fs.readFileSync(p, "utf8").trim() };
"""


@pytest.fixture
def native(registry, tmp_path, monkeypatch):
    download = tmp_path / "release-asset.bin"
    download.write_text("native-1\n")
    monkeypatch.setenv("FAKE_DOWNLOAD", str(download))
    registry.publish("fake-native", "1.0.0", {"main": "index.js", "scripts": {"postinstall": "node fetch.js"}},
                     {"index.js": (NATIVE_INDEX_JS, 0o644), "fetch.js": (FETCH_JS, 0o644)})
    registry.publish("native-mcp-server", "1.0.0",
                     {"bin": {"native-mcp-server": "server.js"}, "dependencies": {"fake-native": "1.0.0"}},
                     {"server.js": (FAKE_SERVER_JS.replace('require("fake-dep")', 'require("fake-native")'), 0o755)})
    return download


def entry():
    return {"command": "npx", "args": ["-y", "native-mcp-server"]}


def rec(cfg, name="n"):
    return LockIndex(Path(cfg)).servers[name]


def servers(cfg):
    return json.loads(Path(cfg).read_text())["mcpServers"]


def test_scripts_off_by_default_and_named(native, tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    before = cfg.read_text()
    assert main(["lock", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "[NOT LOCKED]" in out and "native.bin is missing" in out
    assert "install scripts that were skipped (fake-native), add --allow-scripts" in out
    assert cfg.read_text() == before

    assert main(["lock", str(cfg), "--no-test"]) == 0
    out = capsys.readouterr().out
    assert "install scripts were skipped for: fake-native" in out
    assert "--allow-scripts" in out and "--no-test" in out
    r = rec(cfg)
    assert r["allow_scripts"] is False and "script_outputs" not in r
    e = servers(cfg)["n"]
    assert not smoke_test(e["command"], e["args"]).ok


def test_allow_scripts_on_a_frozen_server_runs_them(native, tmp_path, capsys):
    """Turning scripts on later installs again with them, instead of reusing the copy without them."""
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    assert main(["lock", str(cfg), "-q", "--no-test"]) == 0
    capsys.readouterr()
    assert main(["lock", str(cfg), "--allow-scripts"]) == 0
    out = capsys.readouterr().out
    assert "install scripts turned on" in out
    assert "started fake-node native-1" in out
    r = rec(cfg)
    assert r["allow_scripts"] is True
    assert r["store"].endswith("-scripts")
    assert main(["verify", str(cfg)]) == 0


def test_script_output_is_pinned_and_a_different_download_is_refused(native, tmp_path, store_home, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    assert main(["lock", str(cfg), "--allow-scripts", "--portable", "--test"]) == 0
    out = capsys.readouterr().out
    assert "install scripts wrote 1 file" in out and "started fake-node native-1" in out
    r = rec(cfg)
    plat = npm_mod.script_platform()
    pinned = r["script_outputs"][plat]["files"]
    assert list(pinned) == ["node_modules/fake-native/prebuilt/native.bin"]

    # another machine, same platform: a fresh install gets the same download and starts
    shutil.rmtree(store_home)
    lock = tmp_path / "mcp-deepfreeze" / "mcp.lock.json"
    cmd, args = run_locked(lock, "n", [])
    assert smoke_test(cmd, args).server == "fake-node native-1"
    assert main(["verify", str(cfg)]) == 0

    # the release asset is swapped: the next fresh install is refused, and nothing is left installed
    native.write_text("native-EVIL\n")
    shutil.rmtree(store_home)
    with pytest.raises(FreezeError, match="install scripts wrote different files"):
        run_locked(lock, "n", [])
    assert not any((store_home / "store").glob("npm-*/node_modules"))


def test_verify_catches_an_install_whose_scripts_wrote_something_else(native, tmp_path, store_home, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    assert main(["lock", str(cfg), "--allow-scripts", "-q"]) == 0
    # the lock was made elsewhere, with another download, and committed
    data = json.loads((tmp_path / "mcp-deepfreeze" / "mcp.lock.json").read_text())
    plat = npm_mod.script_platform()
    data["servers"]["n"]["script_outputs"][plat]["sha256"] = "0" * 64
    data["servers"]["n"]["script_outputs"][plat]["files"] = {"node_modules/fake-native/prebuilt/native.bin": "F-:" + "0" * 64}
    (tmp_path / "mcp-deepfreeze" / "mcp.lock.json").write_text(json.dumps(data))
    capsys.readouterr()
    assert main(["verify", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "install scripts wrote different files than the lock pins" in out
    assert "changed: node_modules/fake-native/prebuilt/native.bin" in out


def test_a_new_platform_is_pinned_by_lock(native, tmp_path, store_home, monkeypatch, capsys):
    """A teammate on another OS starts the server, is warned, and `lock` pins their platform."""
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    monkeypatch.setattr(npm_mod, "script_platform", lambda: "darwin-arm64-node-abi127")
    assert main(["lock", str(cfg), "--allow-scripts", "--portable", "-q"]) == 0
    assert list(rec(cfg)["script_outputs"]) == ["darwin-arm64-node-abi127"]

    monkeypatch.setattr(npm_mod, "script_platform", lambda: "linux-x64-node-abi127")
    shutil.rmtree(store_home)
    lock = tmp_path / "mcp-deepfreeze" / "mcp.lock.json"
    capsys.readouterr()
    run_locked(lock, "n", [])
    assert "isn't pinned in mcp.lock.json yet" in capsys.readouterr().err
    assert main(["verify", str(cfg)]) == 0
    assert "isn't pinned in the lock yet" in capsys.readouterr().out

    assert main(["lock", str(cfg)]) == 0
    assert "pinned what its install scripts wrote on linux-x64-node-abi127" in capsys.readouterr().out
    assert sorted(rec(cfg)["script_outputs"]) == ["darwin-arm64-node-abi127", "linux-x64-node-abi127"]
    capsys.readouterr()
    assert main(["lock", str(cfg)]) == 0
    assert "[unchanged]" in capsys.readouterr().out


def test_lock_reinstalls_a_missing_direct_copy(native, tmp_path, store_home, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    assert main(["lock", str(cfg), "--allow-scripts", "-q"]) == 0
    shutil.rmtree(store_home)
    assert main(["verify", str(cfg)]) == 1
    capsys.readouterr()
    assert main(["lock", str(cfg)]) == 0
    assert "installed again from the lock" in capsys.readouterr().out
    assert main(["verify", str(cfg)]) == 0
    # and a different download is refused there too
    native.write_text("native-EVIL\n")
    shutil.rmtree(store_home)
    capsys.readouterr()
    assert main(["lock", str(cfg)]) == 1
    assert "install scripts wrote different files" in capsys.readouterr().out


def test_update_repins_script_output(native, registry, tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"n": entry()})
    assert main(["lock", str(cfg), "--allow-scripts", "-q"]) == 0
    old = rec(cfg)["script_outputs"]
    registry.publish("native-mcp-server", "1.1.0",
                     {"bin": {"native-mcp-server": "server.js"}, "dependencies": {"fake-native": "1.0.0"}},
                     {"server.js": (FAKE_SERVER_JS.replace('require("fake-dep")', 'require("fake-native")'), 0o755)})
    native.write_text("native-2\n")
    assert main(["update", str(cfg), "--apply"]) == 0
    new = rec(cfg)
    assert new["version"] == "1.1.0" and new["allow_scripts"] is True
    assert new["script_outputs"] != old
    e = servers(cfg)["n"]
    assert smoke_test(e["command"], e["args"]).server == "fake-node native-2"
