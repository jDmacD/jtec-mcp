import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from jtec_mcp.aurral import tools as aurral_tools
from jtec_mcp.aurral.client import AurralClient
from jtec_mcp.aurral.queue import HOUR_MS, summarise_queue
from jtec_mcp.config import ServiceConfig

SVC = ServiceConfig("aurral", "https://aurral.test", "AURRAL")
NOW = 1_800_000_000_000  # 2027-01-15T08:00Z


@pytest.fixture
def anyio_backend():
    return "asyncio"


def job(status, ago_h=None, artist="A", album="X", error=None, source="slskd", **kw):
    j = {
        "id": f"{status}-{ago_h}-{artist}-{album}",
        "status": status,
        "artistName": artist,
        "albumName": album,
        "trackName": "T",
        "downloadSource": source,
        "error": error,
        "createdAt": NOW - 10 * HOUR_MS,
        "completedAt": NOW - int(ago_h * HOUR_MS) if ago_h is not None else None,
    }
    return j | kw


JOBS = [
    job("done", 0.5),
    job("done", 1.5),
    job("done", 1.6, source=None),
    job("failed", 0.2, album="Covers", error="Soulseek: No suitable slskd search results"),
    job("failed", 0.3, album="Covers", error="Soulseek: No suitable slskd search results"),
    job("cancelled", 0.4),
    job("done", 30),  # outside the window
    job("pending", artist="B", startedByPlaylist="pl1"),
    job("pending", artist="B", startedByPlaylist="pl1"),
    job("pending", artist="C", playlistId="library"),
    job("downloading", artist="D", startedAt=NOW - 5 * 60_000, remoteUsername="peer"),
]


def test_summary_counts_rate_and_eta():
    s = summarise_queue(JOBS, NOW, hours=2)
    assert s["counts"] == {"done": 4, "pending": 3, "failed": 2, "cancelled": 1, "downloading": 1}
    # 5 finished (3 done + 2 failed) in 2 h; cancelled doesn't count.
    assert s["per_hour"] == 2.5
    assert s["eta_hours"] == 1.2
    assert s["last_hour"] == {"done": 1, "failed": 2, "cancelled": 1}
    assert s["hourly"] == {
        "2027-01-15T06:00Z": {"done": 2},
        "2027-01-15T07:00Z": {"done": 1, "failed": 2, "cancelled": 1},
    }
    assert s["sources"] == {"slskd": 2, "none": 1}
    assert s["pending_by_artist"] == [["B", 2], ["C", 1]]
    assert s["pending_by_playlist"] == [["pl1", 2], ["library", 1]]
    assert s["failed_albums"] == [["A - Covers", 2]]
    assert s["failed_errors"] == [["Soulseek: No suitable slskd search results", 2]]
    assert s["downloading"] == [
        {"artist": "D", "album": "X", "track": "T", "source": "slskd", "peer": "peer", "minutes": 5}
    ]


def test_downloading_capped_oldest_first_and_counted_by_album():
    many = [
        job("downloading", artist="R", album=f"L{i % 2}", startedAt=NOW - i * 60_000)
        for i in range(5)
    ]
    s = summarise_queue(many, NOW, top=2)
    assert [d["minutes"] for d in s["downloading"]] == [4, 3]
    assert s["downloading_by_album"] == [["R - L0", 3], ["R - L1", 2]]


def test_empty_queue_has_no_eta():
    s = summarise_queue([], NOW)
    assert s["eta_hours"] is None and s["pending_oldest"] is None and s["per_hour"] == 0


@pytest.mark.anyio
async def test_tool_fetches_all_jobs_once():
    seen = []

    def fake(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params)))
        return httpx.Response(200, json=JOBS)

    server = MCPServer("t")
    aurral_tools.register(server, AurralClient(SVC, "k", transport=httpx.MockTransport(fake)))
    result = await server.call_tool("aurral_queue", {"hours": 2})
    data = json.loads(result.content[0].text)
    assert data["counts"]["pending"] == 3
    assert seen == [("/api/playlists/jobs", {})]
