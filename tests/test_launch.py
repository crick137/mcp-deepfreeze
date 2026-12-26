import pytest

from mcp_deepfreeze.launch import (DOCKER, FROZEN, LOCAL, NPM, PYTHON, REMOTE, UNKNOWN, npm_spec_pinned, parse,
                                   python_requirement, python_requirement_pinned, requirement_name, split_image,
                                   split_npm_spec)


@pytest.mark.parametrize("command,args,packages,cmd,rest,pinned", [
    ("npx", ["-y", "@modelcontextprotocol/server-memory"], ["@modelcontextprotocol/server-memory"], None, [], False),
    ("npx", ["-y", "@modelcontextprotocol/server-filesystem@1.2.3", "/tmp", "/home"],
     ["@modelcontextprotocol/server-filesystem@1.2.3"], None, ["/tmp", "/home"], True),
    ("npx", ["--yes", "--", "pkg@latest", "--flag"], ["pkg@latest"], None, ["--flag"], False),
    ("npx", ["-y", "-p", "a@1.0.0", "-p", "b@2.0.0", "b-cli", "x"], ["a@1.0.0", "b@2.0.0"], "b-cli", ["x"], True),
    ("npx", ["--package=@scope/tool@3.1.0", "tool"], ["@scope/tool@3.1.0"], "tool", [], True),
    ("/usr/local/bin/npx", ["-y", "server@^1.0.0"], ["server@^1.0.0"], None, [], False),
    ("npx.cmd", ["-y", "server@1.0.0"], ["server@1.0.0"], None, [], True),
    ("cmd", ["/c", "npx", "-y", "server@1.0.0", "arg"], ["server@1.0.0"], None, ["arg"], True),
])
def test_npx_forms(command, args, packages, cmd, rest, pinned):
    s = parse(command, args)
    assert s.kind == NPM
    assert s.packages == packages
    assert s.command == cmd
    assert s.args == rest
    assert s.pinned is pinned


def test_other_npm_runners():
    assert parse("npm", ["exec", "-y", "pkg@1.0.0", "--", "a"]).packages == ["pkg@1.0.0"]
    assert parse("npm", ["exec", "-y", "pkg@1.0.0", "--", "a"]).args == ["a"]
    assert parse("pnpm", ["dlx", "pkg"]).runner == "pnpm dlx"
    assert parse("pnpx", ["pkg"]).kind == NPM
    assert parse("yarn", ["dlx", "-p", "pkg", "bin"]).command == "bin"
    b = parse("bunx", ["--bun", "pkg"])
    assert b.kind == NPM and b.options.get("bun") is True


def test_npx_registry_option_and_call():
    s = parse("npx", ["--registry", "https://r.example/", "pkg"])
    assert s.options["registry"] == "https://r.example/"
    assert parse("npx", ["-c", "echo hi"]).kind == UNKNOWN


@pytest.mark.parametrize("spec", ["./server", "/abs/server.tgz", "file:../x", "~/x", "C:\\x\\y"])
def test_npx_local_specs(spec):
    assert parse("npx", ["-y", spec]).kind == LOCAL


@pytest.mark.parametrize("command,args,reqs,cmd,rest,pinned", [
    ("uvx", ["mcp-server-time", "--local-timezone=UTC"], ["mcp-server-time"], "mcp-server-time",
     ["--local-timezone=UTC"], False),
    ("uvx", ["mcp-server-git@2025.1.14"], ["mcp-server-git==2025.1.14"], "mcp-server-git", [], True),
    ("uvx", ["mcp-server-fetch@latest"], ["mcp-server-fetch"], "mcp-server-fetch", [], False),
    ("uvx", ["--from", "awslabs.core-mcp-server==1.0.2", "awslabs.core-mcp-server"],
     ["awslabs.core-mcp-server==1.0.2"], "awslabs.core-mcp-server", [], True),
    ("uvx", ["--python", "3.12", "--with", "rich,httpx", "tool[extra]@2.0", "-v"],
     ["tool[extra]==2.0", "rich", "httpx"], "tool", ["-v"], True),
    ("uv", ["tool", "run", "--from", "git+https://github.com/o/r@" + "a" * 40, "srv"],
     ["git+https://github.com/o/r@" + "a" * 40], "srv", [], True),
    ("pipx", ["run", "--spec", "pkg==1.0", "pkg-cli", "x"], ["pkg==1.0"], "pkg-cli", ["x"], True),
    ("pipx", ["run", "pkg"], ["pkg"], "pkg", [], False),
])
def test_python_forms(command, args, reqs, cmd, rest, pinned):
    s = parse(command, args)
    assert s.kind == PYTHON
    assert s.packages == reqs
    assert s.command == cmd
    assert s.args == rest
    assert s.pinned is pinned


def test_uvx_options():
    s = parse("uvx", ["-p", "3.11", "--index-url", "https://pi.example/simple", "--no-index", "pkg"])
    assert s.options["python"] == "3.11"
    assert s.options["index"] == [("--index-url", "https://pi.example/simple")]
    assert s.options["no_index"] is True


@pytest.mark.parametrize("args", [["--from", "./local", "x"], ["--directory", "/srv", "x"], ["./dist/x.whl"]])
def test_uvx_local(args):
    assert parse("uvx", args).kind == LOCAL


def test_uv_run_is_local():
    assert parse("uv", ["run", "--directory", "/x", "server.py"]).kind == LOCAL


def test_docker():
    s = parse("docker", ["run", "-i", "--rm", "-e", "TOKEN", "--env=A=B", "-v", "/a:/b", "mcp/fetch", "--x"])
    assert s.kind == DOCKER
    assert s.packages == ["mcp/fetch"]
    assert s.options["image_index"] == 8
    assert s.args == ["--x"]
    assert not s.pinned
    assert parse("podman", ["run", "-i", "img@sha256:" + "0" * 64]).pinned
    assert parse("docker", ["container", "run", "-i", "img"]).packages == ["img"]
    assert parse("docker", ["compose", "up"]).kind == UNKNOWN


def test_remote_local_frozen():
    assert parse("", [], {"url": "https://x/mcp"}).kind == REMOTE
    assert parse("", [], {"type": "http", "url": "https://x"}).kind == REMOTE
    assert parse("node", ["/srv/index.js"]).kind == LOCAL
    assert parse("python", ["server.py"]).kind == LOCAL
    assert parse("mcp-deepfreeze", ["run", "a.lock.json", "x", "--"]).kind == FROZEN
    assert parse("/usr/bin/python3", ["-m", "mcp_deepfreeze", "run"]).kind == FROZEN


def test_store_paths_count_as_frozen(store_home):
    p = str(store_home / "store" / "npm-abc" / "node_modules" / "x" / "index.js")
    assert parse("node", [p]).kind == FROZEN


def test_split_npm_spec():
    assert split_npm_spec("@scope/name@1.2.3") == ("@scope/name", "1.2.3")
    assert split_npm_spec("@scope/name") == ("@scope/name", "")
    assert split_npm_spec("name@^2") == ("name", "^2")
    assert split_npm_spec("github:o/r#abc") == ("github:o/r#abc", "")
    assert npm_spec_pinned("a@1.0.0-beta.1")
    assert not npm_spec_pinned("a@~1.0.0")
    assert not npm_spec_pinned("a@latest")
    assert npm_spec_pinned("github:o/r#" + "f" * 40)


def test_python_requirements():
    assert python_requirement("pkg@1.0") == "pkg==1.0"
    assert python_requirement("pkg[a,b]@1.0") == "pkg[a,b]==1.0"
    assert python_requirement("pkg>=1") == "pkg>=1"
    assert requirement_name("pkg[a]==1.0") == "pkg"
    assert requirement_name("name @ git+https://x/y") == "name"
    assert requirement_name("git+https://github.com/o/repo.git@main") == "repo"
    assert python_requirement_pinned("x==1.0")
    assert not python_requirement_pinned("x==1.*")
    assert not python_requirement_pinned("x>=1.0")
    assert not python_requirement_pinned("git+https://x/y@main")


def test_split_image():
    assert split_image("mcp/fetch") == ("docker.io", "mcp/fetch", "latest", "")
    assert split_image("alpine:3") == ("docker.io", "library/alpine", "3", "")
    assert split_image("ghcr.io/github/github-mcp-server:v1") == ("ghcr.io", "github/github-mcp-server", "v1", "")
    assert split_image("localhost:5000/x") == ("localhost:5000", "x", "latest", "")
    d = "sha256:" + "a" * 64
    assert split_image(f"x:1@{d}") == ("docker.io", "library/x", "1", d)
