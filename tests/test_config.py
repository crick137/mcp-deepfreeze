import json
import sys

import pytest

from mcp_deepfreeze.config import ClientConfig, strip_jsonc, toml_set_launch
from mcp_deepfreeze.util import FreezeError


def test_mcpservers_roundtrip_keeps_indent_and_other_keys(tmp_path):
    p = tmp_path / "claude_desktop_config.json"
    p.write_text('{\n    "globalShortcut": "x",\n    "mcpServers": {\n        "a": {"command": "npx", "args": ["-y", "a"], "env": {"K": "V"}}\n    }\n}\n')
    cfg = ClientConfig(p)
    assert cfg.format == "mcpServers"
    (s,) = list(cfg.servers())
    assert (s.name, s.command, s.args, s.env) == ("a", "npx", ["-y", "a"], {"K": "V"})
    cfg.set_launch("a", "node", ["/x.js"])
    bak = cfg.save()
    assert bak.read_text().count("npx") == 1
    text = p.read_text()
    assert text.startswith('{\n    "globalShortcut"')
    data = json.loads(text)
    assert data["mcpServers"]["a"] == {"command": "node", "args": ["/x.js"], "env": {"K": "V"}}


def test_vscode_shapes(tmp_path):
    p = tmp_path / "mcp.json"
    p.write_text(json.dumps({"servers": {"a": {"type": "stdio", "command": "uvx", "args": ["x"]}}}))
    assert ClientConfig(p).format == "servers"
    p2 = tmp_path / "settings.json"
    p2.write_text(json.dumps({"editor.x": 1, "mcp": {"servers": {"a": {"command": "uvx", "args": ["x"]}}}}))
    cfg = ClientConfig(p2)
    assert cfg.format == "mcp.servers"
    cfg.set_launch("a", "/bin/x", [])
    cfg.save(backup=False)
    assert json.loads(p2.read_text())["mcp"]["servers"]["a"]["command"] == "/bin/x"


def test_zed_both_shapes(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"context_servers": {
        "old": {"command": {"path": "npx", "args": ["-y", "a"]}},
        "new": {"command": "npx", "args": ["-y", "b"]}}}))
    cfg = ClientConfig(p)
    servers = {s.name: s for s in cfg.servers()}
    assert servers["old"].command == "npx" and servers["old"].args == ["-y", "a"]
    cfg.set_launch("old", "node", ["/a.js"])
    cfg.save(backup=False)
    assert json.loads(p.read_text())["context_servers"]["old"]["command"] == {"path": "node", "args": ["/a.js"]}


def test_jsonc_is_read_but_not_rewritten(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text('{\n  // my servers\n  "mcpServers": {"a": {"command": "npx", "args": ["-y", "a",],},},\n  "u": "http://x//y"\n}\n')
    cfg = ClientConfig(p)
    assert cfg.is_jsonc and not cfg.can_write()
    assert next(cfg.servers()).args == ["-y", "a"]
    cfg.set_launch("a", "node", [])
    with pytest.raises(FreezeError):
        cfg.save()
    assert "// my servers" in p.read_text()


def test_strip_jsonc_leaves_strings():
    assert json.loads(strip_jsonc('{"a": "x // y /* z */", /* c */ "b": [1,2,],}')) == {"a": "x // y /* z */", "b": [1, 2]}


def test_bad_json(tmp_path):
    p = tmp_path / "x.json"
    p.write_text("{not json")
    with pytest.raises(FreezeError):
        ClientConfig(p)


TOML = '''model = "x"

[mcp_servers.time]
command = "uvx"
args = [
  "mcp-server-time",
  "--local-timezone=UTC",
]
env = { TZ = "UTC" }

[mcp_servers."my server"]
command = "npx"
args = ["-y", "a"]
'''


@pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib needs Python 3.11")
def test_codex_toml(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(TOML)
    cfg = ClientConfig(p)
    names = [s.name for s in cfg.servers()]
    assert names == ["time", "my server"]
    cfg.set_launch("time", "/store/bin/mcp-server-time", ["--local-timezone=UTC"])
    cfg.set_launch("my server", "node", ["/s/a.js"])
    cfg.save(backup=False)
    import tomllib
    data = tomllib.loads(p.read_text())
    assert data["model"] == "x"
    assert data["mcp_servers"]["time"] == {"command": "/store/bin/mcp-server-time",
                                           "args": ["--local-timezone=UTC"], "env": {"TZ": "UTC"}}
    assert data["mcp_servers"]["my server"]["args"] == ["/s/a.js"]


def test_toml_set_launch_adds_missing_keys():
    out = toml_set_launch('[mcp_servers.a]\nenv = {}\n', "a", "x", ["y"])
    assert 'command = "x"' in out and 'args = ["y"]' in out
    with pytest.raises(FreezeError):
        toml_set_launch("[other]\n", "a", "x", [])


def test_mcpservers_roundtrip_keeps_tabs(tmp_path):
    path = tmp_path / "mcp.json"
    data = {"mcpServers": {"demo": {"command": "old", "args": []}}}
    path.write_text(json.dumps(data, indent="\t") + "\n")
    cfg = ClientConfig(path)
    cfg.set_launch("demo", "node", ["app.js"])
    cfg.save()

    data["mcpServers"]["demo"].update(command="node", args=["app.js"])
    assert path.read_text() == json.dumps(data, indent="\t") + "\n"
