"""arr_add and arr_import_folder: the pure planner and the tools against a fake Sonarr."""

import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from jtec_mcp.arr import folder_import
from jtec_mcp.arr import tools as arr_tools
from jtec_mcp.arr.client import ArrClient
from jtec_mcp.config import ServiceConfig

DIR = "/media/downloading/Show.S01.1080p.BluRay.x265-GRP"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def cand(ep, series_id=7, rejections=(), name=None, langs=("English",)):
    return {
        "path": f"{DIR}/{name or f'Show.S01E{ep:02d}.1080p.BluRay.x265-GRP.mkv'}",
        "folderName": "Show.S01.1080p.BluRay.x265-GRP",
        "series": {"id": series_id} if series_id else None,
        "episodes": [{"id": 100 + ep, "seasonNumber": 1, "episodeNumber": ep}] if ep else [],
        "quality": {"quality": {"name": "Bluray-1080p"}},
        "languages": [{"id": 1, "name": n} for n in langs],
        "releaseGroup": "GRP",
        "rejections": [{"reason": r} for r in rejections],
    }


def test_plan_matches_and_skips_non_video():
    nfo = dict(cand(1), path=f"{DIR}/info.nfo")
    p = folder_import.plan("sonarr", 7, [cand(1), cand(2), nfo], False)
    assert [r["episodes"] for r in p["rows"]] == [["S01E01"], ["S01E02"]]
    assert [f["episodeIds"] for f in p["files"]] == [[101], [102]]
    assert p["files"][0]["releaseType"] == "seasonPack" and p["files"][0]["downloadId"] is None


def test_plan_blocks_on_unmatched_and_on_rejections_unless_overridden():
    p = folder_import.plan("sonarr", 7, [cand(1), cand(2, series_id=8)], True)
    assert p["unmatched"] == 1 and p["files"] == []
    p = folder_import.plan("sonarr", 7, [cand(1), cand(0)], True)
    assert p["unmatched"] == 1 and p["files"] == []
    rej = [cand(1, rejections=["Not an upgrade for existing episode file(s)."]), cand(2)]
    assert folder_import.plan("sonarr", 7, rej, False)["files"] == []
    p = folder_import.plan("sonarr", 7, rej, True)
    assert len(p["files"]) == 2 and p["rows"][0]["rejections"]


def test_plan_defaults_missing_language_and_ignores_unknown_series():
    c = cand(1, rejections=["Unknown Series"], langs=())
    p = folder_import.plan("sonarr", 7, [c], False)
    assert p["rejected"] == 0 and p["files"][0]["languages"][0]["name"] == "English"


def test_add_body_unmonitored_no_search():
    found = {"title": "Show", "tvdbId": 1, "seasons": [{"seasonNumber": 1, "monitored": True}]}
    b = folder_import.add_body("sonarr", found, "/media/series", 7, False, False)
    assert b["monitored"] is False and b["monitorNewItems"] == "none"
    assert b["seasons"][0]["monitored"] is False
    assert b["addOptions"] == {
        "monitor": "none",
        "searchForMissingEpisodes": False,
        "searchForCutoffUnmetEpisodes": False,
    }
    m = folder_import.add_body("radarr", {"title": "Film"}, "/media/films", 1, False, False)
    assert m["addOptions"] == {"monitor": "none", "searchForMovie": False}


class FakeSonarr:
    def __init__(self, preview):
        self.preview, self.posts = preview, []

    def handler(self, request: httpx.Request) -> httpx.Response:
        p = request.url.path.removeprefix("/api/v3")
        q = request.url.params
        if p == "/series/lookup":
            hits = [{"title": "Show", "year": 2020, "tvdbId": 1, "seasons": [{"seasonNumber": 1}]}]
            if q.get("term") == "Show":
                hits.append({"title": "Show (2001)", "year": 2001, "tvdbId": 2})
            return httpx.Response(200, json=hits)
        if p == "/rootfolder":
            return httpx.Response(200, json=[{"path": "/media/series"}, {"path": "/other"}])
        if p == "/qualityprofile":
            return httpx.Response(
                200, json=[{"id": 4, "name": "HD-1080p"}, {"id": 7, "name": "WEB-1080p"}]
            )
        if p == "/series" and request.method == "GET":
            return httpx.Response(200, json=[{"id": 1, "qualityProfileId": 7}])
        if p == "/manualimport":
            assert q.get("folder") == DIR and "seriesId" not in q
            return httpx.Response(200, json=self.preview)
        if request.method == "POST":
            body = json.loads(request.content)
            self.posts.append((p, body))
            if p == "/series":
                return httpx.Response(201, json=dict(body, id=9, path="/media/series/Show (2020)"))
            if p == "/command":
                return httpx.Response(
                    201,
                    json={
                        "id": 5,
                        "name": "ManualImport",
                        "status": "completed",
                        "message": "Manually imported 2 files",
                    },
                )
        if p == "/command/5":
            return httpx.Response(
                200, json={"id": 5, "name": "ManualImport", "status": "completed"}
            )
        if p == "/episodefile":
            mi = {"audioLanguages": "eng", "videoCodec": "x265"}
            return httpx.Response(
                200, json=[{"seasonNumber": 1, "releaseGroup": "GRP", "mediaInfo": mi}] * 2
            )
        return httpx.Response(404, json={"message": p})


def server(fake):
    svc = ServiceConfig(name="sonarr", url="https://sonarr.example.lan", secret_env="SONARR")
    s = MCPServer("t")
    client = ArrClient(svc, "k", transport=httpx.MockTransport(fake.handler))
    arr_tools.register(s, {"sonarr": client}, None)
    return s


async def call(s, tool, **args):
    r = await s.call_tool(tool, args)
    return json.loads(r.content[0].text)


@pytest.mark.anyio
async def test_arr_add_dry_run_lists_matches_then_adds_unmonitored():
    fake = FakeSonarr([])
    s = server(fake)
    out = await call(s, "arr_add", app="sonarr", term="Show")
    assert out["dry_run"] and len(out["matches"]) == 2 and "exactly one" in out["note"]
    assert fake.posts == []
    with pytest.raises(ToolError, match="root_folder"):
        await s.call_tool("arr_add", {"app": "sonarr", "term": "tvdb:1", "dry_run": False})
    out = await call(
        s, "arr_add", app="sonarr", term="tvdb:1", root_folder="/media/series", dry_run=False
    )
    path, body = fake.posts[0]
    assert path == "/series" and body["qualityProfileId"] == 7 and body["monitored"] is False
    assert body["addOptions"]["searchForMissingEpisodes"] is False
    assert out["added"]["id"] == 9 and out["quality_profile"] == "WEB-1080p"


@pytest.mark.anyio
async def test_arr_import_folder_dry_run_then_override_and_summary():
    rej = cand(1, rejections=["Not an upgrade for existing episode file(s)."])
    fake = FakeSonarr([rej, cand(2)])
    s = server(fake)
    out = await call(s, "arr_import_folder", app="sonarr", item_id=7, folder=DIR)
    assert out["dry_run"] and out["videos"] == 2 and out["rejected"] == 1 and fake.posts == []
    out = await call(s, "arr_import_folder", app="sonarr", item_id=7, folder=DIR, dry_run=False)
    assert "override_rejections" in out["not_imported"] and fake.posts == []
    out = await call(
        s,
        "arr_import_folder",
        app="sonarr",
        item_id=7,
        folder=DIR,
        dry_run=False,
        override_rejections=True,
    )
    path, body = fake.posts[0]
    assert path == "/command" and body["importMode"] == "copy" and len(body["files"]) == 2
    assert out["status"] == "completed"
    assert out["library"] == [
        {"season": 1, "release_group": "GRP", "audio": "eng", "video": "x265", "files": 2}
    ]


@pytest.mark.anyio
async def test_arr_import_folder_refuses_unmatched():
    fake = FakeSonarr([cand(1), cand(2, series_id=8)])
    out = await call(
        server(fake), "arr_import_folder", app="sonarr", item_id=7, folder=DIR, dry_run=False
    )
    assert out["unmatched"] == 1 and out["not_imported"] == "unmatched files" and fake.posts == []
