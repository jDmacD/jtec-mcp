"""Read-only OPNsense tools against a fake API."""

import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from jtec_mcp.config import ServiceConfig
from jtec_mcp.opnsense import rules
from jtec_mcp.opnsense.client import OpnsenseClient
from jtec_mcp.server import build


@pytest.fixture
def anyio_backend():
    return "asyncio"


SVC = ServiceConfig("opnsense_ro", "https://opnsense.test", "OPNSENSE_RO")
NAT = [
    {
        "uuid": "n1",
        "disabled": "0",
        "interface": "wan",
        "%interface": "WAN",
        "ipprotocol": "inet",
        "%ipprotocol": "IPv4",
        "protocol": "tcp",
        "source.network": "cdn_v4",
        "source.port": "",
        "source.not": "0",
        "destination.network": "wanip",
        "destination.port": "8443",
        "target": "gateway",
        "local-port": "443",
        "pass": "",
        "log": "1",
        "descr": "cdn to gateway",
    },
    {
        "disabled": "1",
        "interface": "wan",
        "source.network": "",
        "source.not": "1",
        "target": "192.0.2.9",
        "pass": "pass",
        "is_automatic": True,
    },
]
ALIASES = [
    {
        "name": "cdn_v4",
        "type": "urltable",
        "%type": "URL Table (IPs)",
        "enabled": "1",
        "content": "https://example.com/ips-v4",
        "current_items": "15",
        "last_updated": "2026-12-23T00:00:00",
        "description": "CDN",
        "username": "me",
        "password": "hunter2",
    },
    {"name": "hosts", "type": "host", "enabled": "0", "content": "192.0.2.1\n192.0.2.2\n192.0.2.3"},
]


def make():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        rows = {"/api/firewall/d_nat/search_rule": NAT, "/api/firewall/alias/search_item": ALIASES}
        return httpx.Response(200, json={"rows": rows[request.url.path]})

    server = MCPServer("t")
    rules.register(server, OpnsenseClient(SVC, "k:s", transport=httpx.MockTransport(handler)))
    return server, seen


async def call(server, tool, **args):
    result = await server.call_tool(tool, args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_nat_rules_say_who_reaches_what():
    server, _ = make()
    out = await call(server, "opnsense_nat_rules")
    first, second = out["rules"]
    assert first["enabled"] and first["interface"] == "WAN" and first["log"]
    assert first["source"] == {"network": "cdn_v4", "port": "any"}
    assert first["destination"] == {"network": "wanip", "port": "8443"}
    assert (first["target"], first["target_port"]) == ("gateway", "443")
    assert first["filter_rule"] == "manual" and not first["automatic"]
    assert not second["enabled"] and second["automatic"] and second["filter_rule"] == "pass"
    assert second["source"] == {"network": "any", "port": "any", "inverted": True}


@pytest.mark.anyio
async def test_nat_rules_filter():
    server, _ = make()
    assert (await call(server, "opnsense_nat_rules", contains="CDN"))["total"] == 1


@pytest.mark.anyio
async def test_aliases_never_return_credentials():
    server, _ = make()
    result = await server.call_tool("opnsense_aliases", {})
    text = result.content[0].text
    assert "hunter2" not in text and "password" not in text and "username" not in text
    # nor confirm one through the filter
    assert (await call(server, "opnsense_aliases", contains="hunter2"))["total"] == 0


def test_urls_lose_their_credentials():
    row = {
        "content": "https://me:hunter2@example.com/list?token=abc\nhttps://example.com/a@b\n192.0.2.1"
    }
    assert rules._content(row) == [
        "https://example.com/list",
        "https://example.com/a@b",
        "192.0.2.1",
    ]


@pytest.mark.anyio
async def test_aliases_content_is_cut():
    server, _ = make()
    out = await call(server, "opnsense_aliases", contains="hosts", entries=2)
    (hosts,) = out["aliases"]
    assert hosts["content"] == ["192.0.2.1", "192.0.2.2"] and hosts["content_total"] == 3
    assert not hosts["enabled"] and hosts["last_updated"] is None


@pytest.mark.anyio
async def test_only_search_endpoints_are_called():
    server, seen = make()
    await call(server, "opnsense_nat_rules")
    await call(server, "opnsense_aliases")
    assert seen == ["/api/firewall/d_nat/search_rule", "/api/firewall/alias/search_item"]


@pytest.mark.anyio
async def test_needs_its_own_secret(monkeypatch):
    monkeypatch.setenv("OPNSENSE", "k:s")
    monkeypatch.delenv("OPNSENSE_RO", raising=False)
    assert not await build({"opnsense_ro": SVC}).list_tools()
    monkeypatch.setenv("OPNSENSE_RO", "k:s")
    names = {t.name for t in await build({"opnsense_ro": SVC}).list_tools()}
    assert names == {"opnsense_nat_rules", "opnsense_aliases"}
