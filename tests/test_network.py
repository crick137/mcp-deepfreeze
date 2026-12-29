"""Lock real MCP servers from the public registries.

These reach npm, PyPI and Docker Hub, so they only run when
MCP_DEEPFREEZE_NETWORK=1 is set (the CI workflow sets it in its own job).
"""

import json
import os
import shutil

import pytest

from conftest import write_config
from mcp_deepfreeze.cli import main

pytestmark = [
    pytest.mark.network,
    pytest.mark.skipif(os.environ.get("MCP_DEEPFREEZE_NETWORK") != "1", reason="set MCP_DEEPFREEZE_NETWORK=1"),
]


@pytest.mark.skipif(not shutil.which("npx"), reason="needs npm")
def test_official_npm_servers(tmp_path, capsys):
    cfg = write_config(tmp_path / "claude_desktop_config.json", {
        "memory": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"]},
        "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", str(tmp_path)]},
    })
    assert main(["lock", str(cfg), "--test", "--timeout", "120"]) == 0
    out = capsys.readouterr().out
    assert out.count("[locked]") == 2 and "test FAILED" not in out
    assert main(["verify", str(cfg)]) == 0


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
def test_official_python_server(tmp_path, capsys):
    cfg = write_config(tmp_path / "mcp.json", {"time": {"command": "uvx", "args": ["mcp-server-time"]}})
    assert main(["lock", str(cfg), "--test", "--timeout", "120"]) == 0
    assert "started mcp-time" in capsys.readouterr().out


@pytest.mark.skipif(not shutil.which("uv"), reason="needs uv")
def test_as_of_revives_a_pin_broken_by_newer_dependencies(tmp_path, capsys):
    # mcp-server-git 2025.1.14 asks for mcp>=1.0.0. Resolved today it gets MCP SDK
    # 2.x, which removed functions it uses, so lock refuses it; resolved as of its release week it starts fine.
    cfg = write_config(tmp_path / "mcp.json", {"git": {"command": "uvx", "args": ["mcp-server-git@2025.1.14"]}})
    before = cfg.read_text()
    assert main(["lock", str(cfg), "--timeout", "120"]) == 1
    assert "[NOT LOCKED]" in capsys.readouterr().out and cfg.read_text() == before
    assert main(["lock", str(cfg), "--as-of", "2025-01-20", "--test", "--timeout", "120"]) == 0
    assert "started mcp-git" in capsys.readouterr().out


def test_docker_hub_digest(tmp_path):
    cfg = write_config(tmp_path / "mcp.json", {"fetch": {"command": "docker", "args": ["run", "-i", "--rm", "mcp/fetch"]}})
    assert main(["lock", str(cfg), "-q"]) == 0
    image = json.loads(cfg.read_text())["mcpServers"]["fetch"]["args"][-1]
    assert image.startswith("mcp/fetch@sha256:") and len(image) == len("mcp/fetch@sha256:") + 64
