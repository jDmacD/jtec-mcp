"""Music Assistant client and sync summary against a fake API."""

import json

import httpx
import pytest

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import ToolError
from jtec_mcp.music_assistant.client import MusicAssistantClient
from jtec_mcp.music_assistant.sync import redact, summarise
from jtec_mcp.server import build


@pytest.fixture
def anyio_backend():
    return "asyncio"


SVC = ServiceConfig("music_assistant", "http://ma.test:8095", "MUSIC_ASSISTANT")


def _task(instance, name, media, status, last, finished, nxt, error=None):
    return {
        "name": f"Sync {media.title()}s for {name}",
        "status": status,
        "last_run": last,
        "started_at": None,
        "finished_at": finished,
        "next_run": nxt,
        "last_error": error,
        "failure_count": 0,
        "metadata": {
            "task_domain": "music_sync",
            "provider_domain": "opensubsonic",
            "provider_instance": instance,
            "provider_name": "Subsonic",
            "media_type": media,
        },
    }


TASKS = [
    _task(
        "opensubsonic--a",
        "Music - Alice",
        "track",
        "success",
        "2026-11-28T18:17:32+00:00",
        "2026-11-28T18:30:06+00:00",
        "2026-11-29T06:17:32+00:00",
    ),
    _task(
        "opensubsonic--b",
        "Music - Bob",
        "track",
        "failed",
        "2026-11-28T14:28:31+00:00",
        "2026-11-28T14:38:01+00:00",
        "2026-11-29T02:28:31+00:00",
        "429, message='Too Many Requests', url='https://music.example.lan/rest/getLyricsBySongId.view?u=bob&p=enc:6869&id=1'",
    ),
    _task(
        "opensubsonic--b",
        "Music - Bob",
        "album",
        "success",
        "2026-11-28T14:28:26+00:00",
        "2026-11-28T14:28:31+00:00",
        "2026-11-29T02:28:26+00:00",
    ),
    {"name": "Update metadata", "status": "success", "metadata": {"task_domain": "metadata"}},
]


def test_redact_drops_url_query():
    out = redact("boom url='https://x.example/rest/ping.view?u=a&p=enc:00' end")
    assert out == "boom url='https://x.example/rest/ping.view?…' end"
    assert redact(None) is None


def test_summarise_groups_by_provider_failed_first():
    out = summarise(TASKS)
    assert [p["provider"] for p in out["providers"]] == ["Music - Bob", "Music - Alice"]
    bob = out["providers"][0]
    assert bob["failed"] == ["track"]
    assert set(bob["sync"]) == {"track", "album"}
    track = bob["sync"]["track"]
    assert track["took"] == "9m30s"
    assert "enc:" not in track["error"] and "?…" in track["error"]
    assert out["next_track_syncs"] == [
        {"next_run": "2026-11-29T02:28Z", "provider": "Music - Bob"},
        {"next_run": "2026-11-29T06:17Z", "provider": "Music - Alice"},
    ]


def test_summarise_filters():
    assert [p["provider"] for p in summarise(TASKS, failed_only=True)["providers"]] == [
        "Music - Bob"
    ]
    assert [p["instance"] for p in summarise(TASKS, provider="ALICE")["providers"]] == [
        "opensubsonic--a"
    ]


@pytest.mark.anyio
async def test_client_sends_command_with_bearer():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=TASKS)

    client = MusicAssistantClient(SVC, "tok", transport=httpx.MockTransport(handler))
    assert await client.tasks() == TASKS
    assert seen == {"auth": "Bearer tok", "body": {"command": "tasks/list", "args": {}}}


@pytest.mark.anyio
async def test_client_error_is_tool_error():
    def handler(request):
        return httpx.Response(401, json={"error": "Authentication required"})

    client = MusicAssistantClient(SVC, "bad", transport=httpx.MockTransport(handler))
    with pytest.raises(ToolError, match="401 Authentication required"):
        await client.tasks()


@pytest.mark.anyio
async def test_registered_only_with_key(monkeypatch):
    monkeypatch.delenv("MUSIC_ASSISTANT", raising=False)
    assert [t.name for t in await build({"music_assistant": SVC}).list_tools()] == []
    monkeypatch.setenv("MUSIC_ASSISTANT", "tok")
    names = {t.name for t in await build({"music_assistant": SVC}).list_tools()}
    assert names == {"music_assistant_sync_status"}
