"""Pure helper: summarise Aurral's whole download queue from its job list."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

HOUR_MS = 3_600_000
# Statuses a job ends in. "blocked" is held for review, not finished, but it
# leaves the worker, so it counts towards throughput.
FINISHED = frozenset({"done", "failed", "cancelled", "blocked"})


def _hour(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:00Z")


def _top(counter: Counter, n: int) -> list[list]:
    return [[k, v] for k, v in counter.most_common(n)]


def _album(job: dict) -> str:
    return f"{job.get('artistName') or '?'} - {job.get('albumName') or '?'}"


def summarise_queue(jobs: list[dict], now_ms: int, hours: int = 6, top: int = 10) -> dict:
    """Counts by status, what's downloading, what's pending (by artist and by
    the playlist that started it), hourly done/failed over the last `hours`,
    the throughput rate and an ETA for the pending jobs, and the errors and
    albums behind the window's failures."""
    since = now_ms - hours * HOUR_MS
    last_hour = now_ms - HOUR_MS
    statuses = Counter(j.get("status") for j in jobs)

    pending = [j for j in jobs if j.get("status") == "pending"]
    recent = [
        j for j in jobs if j.get("status") in FINISHED and (j.get("completedAt") or 0) >= since
    ]

    hourly: dict[str, Counter] = {}
    for j in recent:
        hourly.setdefault(_hour(j["completedAt"]), Counter())[j["status"]] += 1

    def rate(js: list[dict], span_h: float) -> float:
        n = sum(1 for j in js if j["status"] != "cancelled")
        return round(n / span_h, 1)

    window_rate = rate(recent, hours)
    hour_jobs = [j for j in recent if j["completedAt"] >= last_hour]
    failed = [j for j in recent if j["status"] == "failed"]

    downloading = sorted(
        (j for j in jobs if j.get("status") == "downloading"),
        key=lambda j: j.get("startedAt") or 0,
    )
    return {
        "now": datetime.fromtimestamp(now_ms / 1000, UTC).isoformat(timespec="minutes"),
        "counts": dict(statuses.most_common()),
        "window_hours": hours,
        "hourly": {h: dict(c) for h, c in sorted(hourly.items())},
        "per_hour": window_rate,
        "last_hour": dict(Counter(j["status"] for j in hour_jobs)),
        "eta_hours": round(len(pending) / window_rate, 1) if window_rate and pending else None,
        "sources": dict(
            Counter(j.get("downloadSource") or "none" for j in recent if j["status"] == "done")
        ),
        "downloading": [
            {
                k: v
                for k, v in {
                    "artist": j.get("artistName"),
                    "album": j.get("albumName"),
                    "track": j.get("trackName"),
                    "source": j.get("downloadSource"),
                    "peer": j.get("remoteUsername"),
                    "minutes": round((now_ms - j["startedAt"]) / 60_000)
                    if j.get("startedAt")
                    else None,
                }.items()
                if v is not None
            }
            for j in downloading[:top]
        ],
        "downloading_by_album": _top(Counter(_album(j) for j in downloading), top),
        "pending_by_artist": _top(Counter(j.get("artistName") for j in pending), top),
        "pending_by_playlist": _top(
            Counter(j.get("startedByPlaylist") or j.get("playlistId") or "none" for j in pending),
            top,
        ),
        "pending_oldest": _hour(min(j["createdAt"] for j in pending if j.get("createdAt")))
        if any(j.get("createdAt") for j in pending)
        else None,
        "failed_errors": _top(Counter((j.get("error") or "")[:90] for j in failed), top),
        "failed_albums": _top(Counter(_album(j) for j in failed), top),
    }
