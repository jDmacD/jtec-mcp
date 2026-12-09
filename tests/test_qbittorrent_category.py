import json
from urllib.parse import parse_qs

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from jtec_mcp.config import ServiceConfig
from jtec_mcp.qbittorrent import tools as qbit_tools
from jtec_mcp.qbittorrent.client import QbittorrentClient

A, B, C = "a" * 40, "b" * 40, "c" * 40


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeQbit:
    def __init__(self):
        self.posts = []
        self.torrents = {
            A: {
                "hash": A,
                "name": "Show S01 1080p",
                "category": "prowlarr",
                "save_path": "/dl/prowlarr",
                "progress": 0.5,
                "auto_tmm": False,
                "state": "downloading",
            },
            B: {
                "hash": B,
                "name": "Show S02 1080p",
                "category": "prowlarr",
                "save_path": "/dl/prowlarr",
                "progress": 1.0,
                "auto_tmm": False,
                "state": "uploading",
            },
            C: {
                "hash": C,
                "name": "Show S01E01 720p",
                "category": "sonarr",
                "save_path": "/dl/sonarr",
                "progress": 1.0,
                "auto_tmm": True,
                "state": "uploading",
            },
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        p = request.url.path.removeprefix("/api/v2")
        if p == "/torrents/categories":
            return httpx.Response(
                200,
                json={
                    "series": {"name": "series", "savePath": "/media/series"},
                    "prowlarr": {"name": "prowlarr", "savePath": "/dl/prowlarr"},
                },
            )
        if p == "/torrents/info":
            hs = request.url.params.get("hashes")
            ts = list(self.torrents.values())
            if hs:
                ts = [t for t in ts if t["hash"] in hs.split("|")]
            return httpx.Response(200, json=ts)
        if request.method == "POST":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.posts.append((p, form))
            for h in form["hashes"].split("|"):
                if p == "/torrents/setCategory":
                    self.torrents[h]["category"] = form["category"]
                elif p == "/torrents/recheck":
                    self.torrents[h].update(state="checkingUP", progress=0)
                elif p == "/torrents/setAutoManagement":
                    self.torrents[h].update(
                        auto_tmm=form["enable"] == "true", save_path="/media/series", state="moving"
                    )
            return httpx.Response(200)
        return httpx.Response(404)


def server(fake: FakeQbit) -> MCPServer:
    svc = ServiceConfig(name="qbittorrent", url="https://qbit.example.lan", secret_env="QBIT")
    s = MCPServer("t")
    qbit_tools.register(s, QbittorrentClient(svc, "k", transport=httpx.MockTransport(fake.handler)))
    return s


async def call(s, tool, **args):
    r = await s.call_tool(tool, args)
    return r.is_error, (r.content[0].text if r.is_error else json.loads(r.content[0].text))


@pytest.mark.anyio
async def test_dry_run_changes_nothing():
    fake = FakeQbit()
    err, out = await call(
        server(fake),
        "qbittorrent_set_category",
        category="series",
        query="show",
        from_category="prowlarr",
    )
    assert not err and out["dry_run"]
    assert {t["hash"] for t in out["torrents"]} == {A, B}
    assert all(t["new_save_path"] == "/media/series" for t in out["torrents"])
    assert fake.posts == []


@pytest.mark.anyio
async def test_apply_sets_category_and_auto_management():
    fake = FakeQbit()
    err, out = await call(
        server(fake), "qbittorrent_set_category", category="series", hashes=[A, B], dry_run=False
    )
    assert not err
    assert [p for p, _ in fake.posts] == ["/torrents/setCategory", "/torrents/setAutoManagement"]
    assert fake.posts[0][1]["hashes"] == f"{A}|{B}"
    assert all(
        t["category"] == "series" and t["auto_managed"] and t["save_path"] == "/media/series"
        for t in out["torrents"]
    )
    assert fake.torrents[C]["category"] == "sonarr"


@pytest.mark.anyio
async def test_unknown_category_and_no_match_are_errors():
    s = server(FakeQbit())
    with pytest.raises(ToolError, match="existing"):
        await s.call_tool("qbittorrent_set_category", {"category": "nope", "query": "show"})
    with pytest.raises(ToolError, match="no torrent matches"):
        await s.call_tool("qbittorrent_set_category", {"category": "series", "query": "other"})
    with pytest.raises(ToolError, match="query"):
        await s.call_tool("qbittorrent_set_category", {"category": "series"})


@pytest.mark.anyio
async def test_recheck_dry_run_then_apply():
    fake = FakeQbit()
    s = server(fake)
    err, out = await call(s, "qbittorrent_recheck", query="S02")
    assert not err and out["dry_run"] and [t["hash"] for t in out["torrents"]] == [B]
    assert fake.posts == []
    err, out = await call(s, "qbittorrent_recheck", query=B, dry_run=False)
    assert not err and out["rechecked"] == 1
    assert fake.posts == [("/torrents/recheck", {"hashes": B})]
    assert out["torrents"][0]["state"] == "checkingUP"
    with pytest.raises(ToolError, match="query"):
        await s.call_tool("qbittorrent_recheck", {})
