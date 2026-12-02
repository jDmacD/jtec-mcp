import httpx
import pytest

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import ToolError
from jtec_mcp.server import build
from jtec_mcp.slskd.client import SlskdClient

SVC = ServiceConfig("slskd", "https://slskd.test", "SLSKD")


@pytest.mark.anyio
async def test_search_polls_until_complete_then_reads_responses():
    polls = {"n": 0}
    seen_key = set()

    def handler(request: httpx.Request) -> httpx.Response:
        seen_key.add(request.headers.get("X-API-Key"))
        path = request.url.path
        if request.method == "POST" and path == "/api/v0/searches":
            return httpx.Response(200, json={"id": "x"})
        if path.endswith("/responses"):
            return httpx.Response(200, json=[{"username": "u", "files": []}])
        polls["n"] += 1
        return httpx.Response(200, json={"isComplete": polls["n"] >= 2})

    client = SlskdClient(SVC, "secret", transport=httpx.MockTransport(handler))
    _, responses, completed = await client.search("q", poll_s=0)
    assert completed and polls["n"] == 2 and responses[0]["username"] == "u"
    assert seen_key == {"secret"}


@pytest.mark.anyio
async def test_tools_registered_only_with_key(monkeypatch):
    monkeypatch.delenv("SLSKD", raising=False)
    assert [t.name for t in await build({"slskd": SVC}).list_tools()] == []
    monkeypatch.setenv("SLSKD", "k")
    names = {t.name for t in await build({"slskd": SVC}).list_tools()}
    assert names == {
        "slskd_search_album",
        "slskd_downloads",
        "slskd_conversations",
        "slskd_download_folder",
        "slskd_clear_downloads",
        "slskd_delete_download",
        "slskd_retry_downloads",
        "slskd_reply",
        "slskd_acknowledge",
    }


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _search_payload():
    return [
        {
            "username": "peer",
            "hasFreeUploadSlot": True,
            "queueLength": 0,
            "uploadSpeed": 1,
            "files": [
                {"filename": "m\\Album\\01 A.flac", "size": 10},
                {"filename": "m\\Album\\02 B.flac", "size": 20},
                {"filename": "m\\Album\\cover.jpg", "size": 1},
            ],
        }
    ]


class FakeSlskd:
    """Records requests; answers the endpoints the tools use."""

    def __init__(self, downloads=None):
        self.requests: list[httpx.Request] = []
        self.downloads = downloads or []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        if method == "POST" and path == "/api/v0/searches":
            return httpx.Response(200, json={})
        if path.endswith("/responses"):
            return httpx.Response(200, json=_search_payload())
        if path.startswith("/api/v0/searches/"):
            return httpx.Response(200, json={"isComplete": True})
        if method == "POST" and path.startswith("/api/v0/transfers/downloads/"):
            import json

            files = json.loads(request.content)
            return httpx.Response(200, json={"enqueued": files, "failed": []})
        if method == "GET" and path == "/api/v0/transfers/downloads":
            return httpx.Response(200, json=self.downloads)
        return httpx.Response(204)

    def calls(self, method):
        return [r for r in self.requests if r.method == method]


async def _tools(fake):
    from mcp.server.mcpserver import MCPServer

    from jtec_mcp.slskd.tools import register

    server = MCPServer("t")
    register(server, SlskdClient(SVC, "k", transport=httpx.MockTransport(fake)))
    return server


async def _call(server, name, **args):
    import json

    result = await server.call_tool(name, args)
    assert not result.is_error, result.content
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_download_folder_by_number_and_by_path(monkeypatch):
    import json

    import jtec_mcp.slskd.client as c

    monkeypatch.setattr(c.asyncio, "sleep", lambda *_: _noop())
    fake = FakeSlskd()
    server = await _tools(fake)
    found = await _call(server, "slskd_search_album", query="q", track_titles=["A", "B"])
    out = await _call(server, "slskd_download_folder", search_id=found["search_id"], n=1)
    assert out["requested"] == 3 and out["enqueued"] == 3 and out["failed"] == []
    body = json.loads(fake.calls("POST")[-1].content)
    assert {f["filename"] for f in body} >= {"m\\Album\\01 A.flac"} and body[0]["size"] == 10

    out = await _call(
        server,
        "slskd_download_folder",
        search_id="other",
        username="peer",
        folder="m\\Album",
        audio_only=True,
    )
    assert out["requested"] == 2


async def _noop():
    return None


@pytest.mark.anyio
async def test_clear_downloads_dry_run_then_removes_only_finished():
    downloads = [
        {
            "username": "peer",
            "directories": [
                {
                    "directory": "d",
                    "files": [
                        {"id": "1", "state": "Completed, Succeeded"},
                        {"id": "2", "state": "Completed, Errored"},
                        {"id": "3", "state": "InProgress"},
                    ],
                }
            ],
        }
    ]
    fake = FakeSlskd(downloads)
    server = await _tools(fake)
    out = await _call(server, "slskd_clear_downloads")
    assert out["dry_run"] and out["would_remove"] == 2 and not fake.calls("DELETE")
    out = await _call(server, "slskd_clear_downloads", failed_only=True, dry_run=False)
    assert out["removed"] == 1
    (delete,) = fake.calls("DELETE")
    assert delete.url.path.endswith("/peer/2") and delete.url.params["remove"] == "true"


@pytest.mark.anyio
async def test_reply_sends_json_string_and_acknowledges():
    import json

    fake = FakeSlskd()
    server = await _tools(fake)
    await _call(server, "slskd_reply", username="a b", message="cheese")
    post, put = fake.calls("POST")[-1], fake.calls("PUT")[-1]
    assert post.url.raw_path.endswith(b"/conversations/a%20b")
    assert json.loads(post.content) == "cheese"
    assert put.url.raw_path.endswith(b"/conversations/a%20b")


@pytest.mark.anyio
async def test_conversations_last_messages_zero_lists_none():
    class Chats(FakeSlskd):
        def __call__(self, request):
            if request.url.path == "/api/v0/conversations":
                return httpx.Response(
                    200, json=[{"username": "u", "hasUnAcknowledgedMessages": True}]
                )
            if request.url.path == "/api/v0/conversations/u":
                return httpx.Response(200, json={"messages": [{"message": "hi"}]})
            return super().__call__(request)

    server = await _tools(Chats())
    (chat,) = await _call(server, "slskd_conversations", last_messages=0)
    assert chat["messages"] == []


@pytest.mark.anyio
async def test_downloads_wait_until_finished(monkeypatch):
    import jtec_mcp.slskd.tools as t

    async def no_sleep(*_):
        return None

    monkeypatch.setattr(t.asyncio, "sleep", no_sleep)

    def snapshot(state):
        return [
            {
                "username": "peer",
                "directories": [
                    {
                        "directory": "m\\\\Artist\\\\Album",
                        "files": [
                            {
                                "id": "1",
                                "filename": "m\\\\Artist\\\\Album\\\\01.flac",
                                "state": state,
                            }
                        ],
                    }
                ],
            }
        ]

    class Progress(FakeSlskd):
        polls = 0

        def __call__(self, request):
            if request.url.path.startswith("/api/v0/transfers/downloads"):
                Progress.polls += 1
                state = "Completed, Succeeded" if Progress.polls >= 3 else "InProgress"
                data = snapshot(state)
                return httpx.Response(
                    200, json=data[0] if request.url.path.endswith("/peer") else data
                )
            return super().__call__(request)

    server = await _tools(Progress())
    out = await _call(server, "slskd_downloads", username="peer", wait_s=600, poll_s=1)
    assert out["finished"] and Progress.polls == 3
    (folder,) = out["folders"]
    assert folder["local_folder"] == "Album" and folder["states"] == {"Completed, Succeeded": 1}


@pytest.mark.anyio
async def test_downloads_without_wait_keeps_list_shape():
    server = await _tools(FakeSlskd([]))
    assert await _call(server, "slskd_downloads") == []


@pytest.mark.anyio
async def test_downloads_wait_returns_at_once_when_nothing_listed():
    server = await _tools(FakeSlskd([]))
    out = await _call(server, "slskd_downloads", wait_s=600)
    assert out == {"finished": True, "waited_s": 0, "folders": []}


def _retry_downloads():
    return [
        {
            "username": "peer",
            "directories": [
                {
                    "directory": "m\\Book",
                    "files": [
                        {
                            "id": "1",
                            "filename": "m\\Book\\00.mp3",
                            "size": 5,
                            "state": "Completed, Errored",
                        },
                        {
                            "id": "2",
                            "filename": "m\\Book\\01.mp3",
                            "size": 6,
                            "state": "Completed, Succeeded",
                        },
                        {
                            "id": "3",
                            "filename": "m\\Book\\02.mp3",
                            "size": 7,
                            "state": "Completed, TimedOut",
                        },
                        {
                            "id": "4",
                            "filename": "m\\Book\\03.mp3",
                            "size": 8,
                            "state": "Queued, Remotely",
                        },
                    ],
                }
            ],
        }
    ]


@pytest.mark.anyio
async def test_retry_one_file_requeues_it_and_drops_the_old_entry():
    import json

    fake = FakeSlskd(_retry_downloads())
    server = await _tools(fake)
    out = await _call(server, "slskd_retry_downloads", ids=["1"])
    assert [(r["file"], r["requeued"]) for r in out["retried"]] == [("00.mp3", True)]
    (post,) = fake.calls("POST")
    assert post.url.path.endswith("/downloads/peer")
    assert json.loads(post.content) == [{"filename": "m\\Book\\00.mp3", "size": 5}]
    (delete,) = fake.calls("DELETE")
    assert delete.url.path.endswith("/peer/1")


@pytest.mark.anyio
async def test_retry_without_ids_takes_every_failed_and_skips_the_rest():
    fake = FakeSlskd(_retry_downloads())
    server = await _tools(fake)
    out = await _call(server, "slskd_retry_downloads")
    assert sorted(r["file"] for r in out["retried"]) == ["00.mp3", "02.mp3"]
    out = await _call(server, "slskd_retry_downloads", ids=["2", "4"])
    assert out["retried"] == [] and {s["file"] for s in out["skipped"]} == {"01.mp3", "03.mp3"}


@pytest.mark.anyio
async def test_retry_keeps_the_old_entry_when_slskd_refuses():
    fake = FakeSlskd(_retry_downloads())
    orig = fake.__call__

    def refuse(request):
        if request.method == "POST":
            fake.requests.append(request)
            return httpx.Response(
                200,
                json={"enqueued": [], "failed": [{"filename": "m\\Book\\00.mp3", "error": "nope"}]},
            )
        return orig(request)

    server = await _tools(refuse)
    out = await _call(server, "slskd_retry_downloads", ids=["1"])
    assert out["retried"][0]["requeued"] is False and out["retried"][0]["error"] == "nope"
    assert not fake.calls("DELETE")


def _delete_fake():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if path.startswith("/api/v0/files/downloads/directories/") and request.method == "GET":
            assert request.url.params["recursive"] == "true"
            return httpx.Response(
                200,
                json={
                    "name": "1998 - Album",
                    "files": [
                        {"name": "01 A.flac", "fullName": "01 A.flac", "length": 30_000_000},
                        {"name": "02 B.flac", "fullName": "02 B.flac", "length": 20_000_000},
                    ],
                    "directories": [],
                },
            )
        if path.startswith("/api/v0/files/downloads/directories/"):
            return httpx.Response(204)
        if path.rstrip("/") == "/api/v0/transfers/downloads":
            return httpx.Response(
                200,
                json=[
                    {
                        "username": "peer",
                        "directories": [
                            {
                                "directory": "music\\X\\1998 - Album",
                                "files": [
                                    {"id": "f1", "state": "Completed, Succeeded"},
                                    {"id": "f2", "state": "InProgress"},
                                ],
                            },
                            {
                                "directory": "music\\Other",
                                "files": [{"id": "f3", "state": "Completed, Succeeded"}],
                            },
                        ],
                    }
                ],
            )
        return httpx.Response(204)

    return handler, calls


async def _delete_server(handler):
    from mcp.server.mcpserver import MCPServer

    from jtec_mcp.slskd import tools

    server = MCPServer("t")
    tools.register(server, SlskdClient(SVC, "k", transport=httpx.MockTransport(handler)))
    return server


@pytest.mark.anyio
async def test_delete_download_dry_run_lists_only():
    import json

    handler, calls = _delete_fake()
    server = await _delete_server(handler)
    r = await server.call_tool("slskd_delete_download", {"folder": "1998 - Album"})
    out = json.loads(r.content[0].text)
    assert out == {
        "dry_run": True,
        "folder": "1998 - Album",
        "files": 2,
        "size_mb": 50.0,
        "names": ["01 A.flac", "02 B.flac"],
    }
    assert all(c.method == "GET" for c in calls)


@pytest.mark.anyio
async def test_delete_download_deletes_and_clears_finished_transfers():
    import base64
    import json
    from urllib.parse import unquote

    handler, calls = _delete_fake()
    server = await _delete_server(handler)
    r = await server.call_tool(
        "slskd_delete_download", {"folder": "1998 - Album", "dry_run": False}
    )
    out = json.loads(r.content[0].text)
    assert out["deleted"] and out["transfers_cleared"] == 1
    (delete,) = [c for c in calls if c.method == "DELETE" and "/files/" in c.url.path]
    encoded = unquote(delete.url.path.rpartition("/")[2])
    assert base64.b64decode(encoded).decode() == "1998 - Album"
    removed = [c.url.path for c in calls if c.method == "DELETE" and "/transfers/" in c.url.path]
    assert len(removed) == 1 and removed[0].endswith("/f1")


@pytest.mark.anyio
@pytest.mark.parametrize("folder", ["", "/", "..", "a/../..", "."])
async def test_delete_download_refuses_root_and_traversal(folder):
    handler, calls = _delete_fake()
    server = await _delete_server(handler)
    with pytest.raises(ToolError, match="not a folder"):
        await server.call_tool("slskd_delete_download", {"folder": folder, "dry_run": False})
    assert not calls
