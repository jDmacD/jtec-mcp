"""Value-blind BWS tools with a fake `bws` runner."""

import json
import os
import sys

import pytest

from jtec_mcp.bws import tools as bws_tools
from jtec_mcp.bws.client import BwsClient
from jtec_mcp.bws.values import ALPHABETS, generate, read_input
from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import ToolError
from jtec_mcp.server import build


@pytest.fixture
def anyio_backend():
    return "asyncio"


PROJECT = "00000000-0000-4000-8000-000000000001"
SECRET_VALUE = "super-secret-value-123"
EXISTING = {
    "id": "11111111-0000-4000-8000-000000000001",
    "organizationId": "org",
    "projectId": PROJECT,
    "key": "grafana-api",
    "value": SECRET_VALUE,
    "note": "Grafana service account",
    "creationDate": "2026-10-01T00:00:00Z",
    "revisionDate": "2026-10-02T00:00:00Z",
}


class FakeBws:
    def __init__(self):
        self.calls = []
        self.secrets = [dict(EXISTING)]

    async def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["secret", "list"]:
            return json.dumps(self.secrets)
        if args[:2] == ["secret", "create"]:
            key, value, project = args[-3:]
            note = next((a[len("--note=") :] for a in args if a.startswith("--note=")), "")
            s = {
                "id": "22222222-0000-4000-8000-000000000002",
                "projectId": project,
                "key": key,
                "value": value,
                "note": note,
                "revisionDate": "2026-11-28T00:00:00Z",
            }
            self.secrets.append(s)
            return json.dumps(s)
        raise AssertionError(args)


def _svc(**options):
    return ServiceConfig(
        "bws",
        "https://vault.example",
        "BWS_ACCESS_TOKEN",
        options={"project_id": PROJECT, **options},
    )


async def _call(server, name, **args):
    result = await server.call_tool(name, args)
    return json.loads(result.content[0].text)


def _server(fake, **options):
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("test")
    bws_tools.register(server, BwsClient(_svc(**options), "token", runner=fake))
    return server


def test_generate():
    v = generate("hex", 40)
    assert len(v) == 40 and set(v) <= set(ALPHABETS["hex"])
    with pytest.raises(ToolError):
        generate("emoji", 32)
    with pytest.raises(ToolError):
        generate("alnum", 8)


def test_read_input_allowlist(tmp_path):
    inside = tmp_path / "in"
    inside.mkdir()
    f = inside / "token"
    f.write_text("abc\n")
    assert read_input(str(f), [os.path.realpath(inside)]) == "abc"
    assert read_input(str(f), [os.path.realpath(inside)], keep_trailing_newline=True) == "abc\n"
    outside = tmp_path / "other"
    outside.write_text("x")
    with pytest.raises(ToolError, match="outside"):
        read_input(str(outside), [os.path.realpath(inside)])
    link = inside / "escape"
    link.symlink_to(outside)
    with pytest.raises(ToolError, match="outside"):
        read_input(str(link), [os.path.realpath(inside)])
    with pytest.raises(ToolError, match="disabled"):
        read_input(str(f), [])


@pytest.mark.anyio
async def test_list_never_returns_values():
    out = await _call(_server(FakeBws()), "bws_secrets", search="grafana")
    assert out["total"] == 1 and out["secrets"][0]["id"] == EXISTING["id"]
    assert SECRET_VALUE not in json.dumps(out)


@pytest.mark.anyio
async def test_create_generated_is_value_blind():
    fake = FakeBws()
    out = await _call(
        _server(fake), "bws_create_generated_secret", key="new-app", length=24, note="for new-app"
    )
    create = next(c for c in fake.calls if c[1] == "create")
    value = create[-2]
    assert len(value) == 24 and create[-1] == PROJECT
    assert value not in json.dumps(out)
    assert out["created"]["key"] == "new-app" and out["created"]["id"]


@pytest.mark.anyio
async def test_create_refuses_existing_key():
    fake = FakeBws()
    with pytest.raises(Exception, match="already exists"):
        await _call(_server(fake), "bws_create_generated_secret", key="grafana-api")
    assert not any(c[1] == "create" for c in fake.calls)


@pytest.mark.anyio
async def test_create_from_file(tmp_path):
    f = tmp_path / "tok"
    f.write_text(SECRET_VALUE + "\n")
    fake = FakeBws()
    out = await _call(
        _server(fake, input_dirs=[str(tmp_path)]),
        "bws_create_secret_from_file",
        key="from-file",
        path=str(f),
    )
    create = next(c for c in fake.calls if c[1] == "create")
    assert create[-2] == SECRET_VALUE
    assert SECRET_VALUE not in json.dumps(out) and out["bytes"] == len(SECRET_VALUE)


# A stand-in `bws` executable: it parses `secret create` the way clap does (a
# leading `-` is an option unless it follows `--`), and quotes its arguments on
# stderr and stdout when it fails.
FAKE_CLI = """
import json, os, sys

args = sys.argv[1:]


def fail(code):
    print("error: unexpected argument in " + " ".join(args), file=sys.stderr)
    print(" ".join(args))
    sys.exit(code)


if os.path.exists(__file__ + ".fail"):
    fail(1)
if "list" in args:
    print("[]")
    sys.exit(0)
rest = args[args.index("create") + 1 :]
cut = rest.index("--") if "--" in rest else len(rest)
if any(a.startswith("-") and not a.startswith("--note=") for a in rest[:cut]):
    fail(2)
positional = [a for a in rest[:cut] if not a.startswith("--note=")] + rest[cut + 1 :]
if len(positional) != 3:
    fail(2)
key, value, project = positional
with open(__file__ + ".value", "w", newline="") as f:
    f.write(value)
print(json.dumps({"id": "new", "key": key, "value": value, "projectId": project}))
"""

# Made-up text shaped like a PEM key: starts with `-` and spans several lines.
MULTILINE = "\n".join(
    [
        "-----BEGIN FAKE KEY-----",
        "bm90LWEtcmVhbC1rZXk=",
        "c2Vjb25kLWxpbmU=",
        "-----END FAKE KEY-----",
    ]
)


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "bws"
    exe.parent.mkdir()
    exe.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(exe.parent))
    return exe


async def _create_from_file(tmp_path, value, **args):
    f = tmp_path / "value"
    f.write_text(value)
    server = _server(None, input_dirs=[str(tmp_path)])
    return await _call(server, "bws_create_secret_from_file", key="k", path=str(f), **args)


def _assert_no_leak(text, value):
    for part in [value, *value.splitlines(), repr(value)[1:-1]]:
        assert part not in text


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["-starts-with-a-dash", "--note", MULTILINE])
async def test_create_passes_awkward_values(tmp_path, fake_cli, value):
    out = await _create_from_file(tmp_path, value, note="-dash note")
    assert fake_cli.with_name("bws.value").read_text() == value
    assert value not in json.dumps(out)


@pytest.mark.anyio
@pytest.mark.parametrize("value", ["-starts-with-a-dash", MULTILINE])
async def test_create_failure_never_quotes_value(fake_cli, value):
    client = BwsClient(_svc(), "token")
    fake_cli.with_name("bws.fail").touch()
    with pytest.raises(ToolError) as e:
        await client.create("k", value, None)
    assert "exit code 1" in str(e.value)
    _assert_no_leak(str(e.value), value)


@pytest.mark.anyio
async def test_list_failure_withholds_output(fake_cli):
    fake_cli.with_name("bws.fail").touch()
    with pytest.raises(Exception) as e:
        await _call(_server(None), "bws_secrets")
    assert "exit code 1" in str(e.value)
    assert "--server-url" not in str(e.value)


@pytest.mark.anyio
async def test_non_json_output_is_not_quoted():
    async def runner(args):
        return f"oops {SECRET_VALUE}"

    with pytest.raises(ToolError) as e:
        await BwsClient(_svc(), "token", runner=runner).list_secrets()
    _assert_no_leak(str(e.value), SECRET_VALUE)
    assert e.value.__suppress_context__


def test_read_input_binary_file_is_not_quoted(tmp_path):
    f = tmp_path / "bin"
    f.write_bytes(b"\xfe\xffsecret")
    with pytest.raises(ToolError, match="not UTF-8") as e:
        read_input(str(f), [os.path.realpath(tmp_path)])
    assert "0xfe" not in str(e.value)


@pytest.mark.anyio
async def test_registration_needs_token(monkeypatch):
    monkeypatch.delenv("BWS_ACCESS_TOKEN", raising=False)
    assert [t.name for t in await build({"bws": _svc()}).list_tools()] == []
    monkeypatch.setenv("BWS_ACCESS_TOKEN", "t")
    names = {t.name for t in await build({"bws": _svc()}).list_tools()}
    assert names == {"bws_secrets", "bws_create_generated_secret", "bws_create_secret_from_file"}
