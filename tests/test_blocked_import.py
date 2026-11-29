"""arr_import_blocked: the pure plan and the tool against a fake Whisparr."""

import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from jtec_mcp.arr import blocked_import
from jtec_mcp.arr import tools as arr_tools
from jtec_mcp.arr.client import ArrClient
from jtec_mcp.config import ServiceConfig

GB = 1024**3
GRAB = [{"eventType": "grabbed", "movieId": 63}, {"eventType": "downloadFailed", "movieId": 63}]


def video(path="/dl/scene_1080p.mp4", size=2 * GB, rejections=()):
    return {
        "path": path,
        "size": size,
        "quality": {"quality": {"name": "WEBDL-1080p"}},
        "languages": [{"id": 1, "name": "English"}],
        "releaseGroup": None,
        "rejections": [{"reason": r} for r in rejections],
    }


def test_plan_imports_the_single_video_into_the_grabbed_movie():
    p = blocked_import.plan(GRAB, [video(rejections=["Unknown Movie"]), video("/dl/x.nfo", 900)])
    assert p["action"] == "import" and p["movie_id"] == 63 and p["file"]["path"].endswith(".mp4")


@pytest.mark.parametrize(
    ("history", "preview", "reason"),
    [
        ([], None, "names 0 movies"),
        (GRAB + [{"eventType": "grabbed", "movieId": 64}], None, "names 2 movies"),
        (GRAB, [video(), video("/dl/b.mp4")], "2 video files"),
        (GRAB, [video(size=50 * 1024**2)], "0 video files"),
        (GRAB, [video(rejections=["Unknown Movie", "Not an upgrade"])], "Not an upgrade"),
    ],
)
def test_plan_skips_what_needs_a_person(history, preview, reason):
    p = blocked_import.plan(history, preview)
    assert p["action"] == "skip" and reason in p["reason"]


def test_is_blocked():
    assert blocked_import.is_blocked(
        {"trackedDownloadState": "importBlocked", "status": "completed"}
    )
    assert not blocked_import.is_blocked(
        {"trackedDownloadState": "importBlocked", "status": "downloading"}
    )
    assert not blocked_import.is_blocked({"trackedDownloadState": "downloading"})


class FakeWhisparr:
    def __init__(self):
        self.writes: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        p, m = request.url.path.removeprefix("/api/v3"), request.method
        q = dict(request.url.params)
        if m != "GET":
            self.writes.append(request)
        if p == "/queue":
            assert q.get("includeUnknownMovieItems") == "true"
            return httpx.Response(
                200,
                json={
                    "records": [
                        {
                            "id": 1,
                            "title": "Studio - Performer - Scene 1080p",
                            "status": "completed",
                            "trackedDownloadState": "importBlocked",
                            "downloadId": "AA",
                        },
                        {
                            "id": 2,
                            "title": "Pack of three",
                            "status": "completed",
                            "trackedDownloadState": "importBlocked",
                            "downloadId": "BB",
                        },
                        {
                            "id": 3,
                            "title": "Still downloading",
                            "status": "downloading",
                            "trackedDownloadState": "downloading",
                            "downloadId": "CC",
                        },
                    ]
                },
            )
        if p == "/movie":
            return httpx.Response(
                200, json=[{"id": 63, "title": "Scene"}, {"id": 70, "title": "P"}]
            )
        if p == "/history":
            movie = {"AA": 63, "BB": 70}[q["downloadId"]]
            return httpx.Response(
                200, json={"records": [{"eventType": "grabbed", "movieId": movie}]}
            )
        if p == "/manualimport":
            assert q["filterExistingFiles"] == "false"
            if q["downloadId"] == "AA":
                return httpx.Response(200, json=[video(rejections=["Unknown Movie"])])
            return httpx.Response(200, json=[video("/dl/1.mp4"), video("/dl/2.mp4")])
        if p == "/command" and m == "POST":
            return httpx.Response(201, json={"id": 5, "name": "ManualImport", "status": "queued"})
        if p == "/command/5":
            return httpx.Response(
                200,
                json={
                    "id": 5,
                    "name": "ManualImport",
                    "status": "completed",
                    "message": "Manually imported 1 files",
                },
            )
        return httpx.Response(404, json={"message": f"no route {m} {p}"})


def server_for(fake, name="whisparr"):
    svc = ServiceConfig(name, f"https://{name}.test", name.upper())
    c = ArrClient(svc, "k", transport=httpx.MockTransport(fake))
    s = MCPServer("t")
    arr_tools.register(s, {name: c})
    return s


async def call(server, **args):
    result = await server.call_tool("arr_import_blocked", args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_dry_run_lists_and_changes_nothing():
    fake = FakeWhisparr()
    out = await call(server_for(fake), app="whisparr")
    assert out["dry_run"] and out["blocked"] == 2 and not fake.writes
    imp, skip = out["items"]
    assert imp["would_import"] and imp["movie"] == "Scene" and imp["quality"] == "WEBDL-1080p"
    assert skip["queue_id"] == 2 and "2 video files" in skip["skipped"]


@pytest.mark.anyio
async def test_real_run_sends_one_manual_import():
    fake = FakeWhisparr()
    out = await call(server_for(fake), app="whisparr", queue_id=1, dry_run=False, wait_s=0)
    (req,) = fake.writes
    body = json.loads(req.content)
    assert body["name"] == "ManualImport" and body["importMode"] == "auto"
    (f,) = body["files"]
    assert f["movieId"] == 63 and f["downloadId"] == "AA" and f["path"] == "/dl/scene_1080p.mp4"
    # wait_s=0 returns the command as queued without polling
    assert out["items"][0]["status"] == "queued" and out["items"][0]["movie"] == "Scene"


@pytest.mark.anyio
async def test_only_registered_for_movie_apps():
    def fake(request):
        return httpx.Response(404)

    names = {t.name for t in await server_for(fake, "sonarr").list_tools()}
    assert "arr_queue" in names and "arr_import_blocked" not in names
