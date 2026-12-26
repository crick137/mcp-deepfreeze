import datetime as dt
import os

import pytest

from mcp_deepfreeze.util import (FreezeError, ephemeral_python, manifest_changes, parse_cooldown, slug,
                                 tree_digest, tree_manifest)


def test_cooldown():
    assert parse_cooldown("7d") == dt.timedelta(days=7)
    assert parse_cooldown("48h") == dt.timedelta(hours=48)
    assert parse_cooldown("2w") == dt.timedelta(weeks=2)
    assert parse_cooldown("3") == dt.timedelta(days=3)
    assert parse_cooldown(None) is None and parse_cooldown("0") is None
    with pytest.raises(FreezeError):
        parse_cooldown("soon")


def test_tree_digest_tracks_content_and_ignores_bytecode(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x = 1\n")
    (tmp_path / "pkg" / "__pycache__").mkdir()
    (tmp_path / "pkg" / "__pycache__" / "a.cpython-313.pyc").write_bytes(b"\0")
    d1 = tree_digest(tmp_path)
    (tmp_path / "pkg" / "b.pyc").write_bytes(b"\1")
    (tmp_path / "pkg" / "__pycache__" / "c.pyc").write_bytes(b"\2")
    assert tree_digest(tmp_path) == d1
    before = tree_manifest(tmp_path)
    (tmp_path / "pkg" / "a.py").write_text("x = 2\n")
    assert tree_digest(tmp_path) != d1
    assert manifest_changes(before, tree_manifest(tmp_path)) == ["changed: pkg/a.py"]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra rights on Windows")
def test_tree_digest_symlinks_not_followed(tmp_path):
    (tmp_path / "t").mkdir()
    (tmp_path / "t" / "f").write_text("1")
    os.symlink("t", tmp_path / "link")
    m = tree_manifest(tmp_path)
    assert m["link"] == "L:t" and "link/f" not in m
    os.remove(tmp_path / "link")
    os.symlink("elsewhere", tmp_path / "link")
    assert tree_manifest(tmp_path)["link"] == "L:elsewhere"


def test_manifest_changes_limits():
    old = {f"f{i}": "a" for i in range(9)}
    new = {}
    lines = manifest_changes(old, new, limit=3)
    assert lines[:3] == ["removed: f0", "removed: f1", "removed: f2"] and lines[-1] == "and 6 more"


def test_slug_and_ephemeral():
    assert slug("my server/1") == "my-server-1"
    assert slug("...") == "server"
    assert ephemeral_python("/home/u/.cache/uv/archive-v0/abc/bin/python")
    assert not ephemeral_python("/home/u/.local/share/uv/tools/mcp-deepfreeze/bin/python")
