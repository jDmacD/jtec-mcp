"""Pure: Music Assistant's task list -> per-provider library sync status."""

from __future__ import annotations

import re
from datetime import UTC, datetime

# Provider errors quote the request URL, and a Subsonic URL's query string holds
# the account's credentials (`p=enc:...`, or the token and salt).
_URL_QUERY = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]*")


def redact(text: str | None) -> str | None:
    return _URL_QUERY.sub(r"\1?…", text) if text else text


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None


def _fmt(t: datetime | None) -> str | None:
    return t.strftime("%Y-%m-%dT%H:%MZ") if t else None


def _took(start: datetime | None, end: datetime | None) -> str | None:
    if not start or not end or end < start:
        return None
    m, s = divmod(int((end - start).total_seconds()), 60)
    return f"{m}m{s:02d}s"


def summarise(tasks: list[dict], provider: str | None = None, failed_only: bool = False) -> dict:
    """Group the music_sync tasks by provider instance, one entry per media type.

    `provider` matches the provider's name or instance id (case-insensitive
    substring). Providers with a failed sync come first."""
    providers: dict[str, dict] = {}
    track_runs = []
    for t in tasks:
        meta = t.get("metadata") or {}
        if meta.get("task_domain") != "music_sync":
            continue
        instance = meta.get("provider_instance") or "?"
        # the task name carries the instance's display name ("Sync Tracks for <name>")
        name = (t.get("name") or "").partition(" for ")[2] or meta.get("provider_name") or instance
        if provider and provider.lower() not in f"{name} {instance}".lower():
            continue
        started = _time(t.get("started_at") or t.get("last_run"))
        finished = _time(t.get("finished_at"))
        entry = {
            "status": t.get("status"),
            "last_run": _fmt(_time(t.get("last_run"))),
            "took": _took(started, finished),
            "next_run": _fmt(_time(t.get("next_run"))),
        }
        if t.get("last_error"):
            entry["error"] = redact(str(t["last_error"]))[:300]
        if t.get("failure_count"):
            entry["failures"] = t["failure_count"]
        p = providers.setdefault(
            instance,
            {
                "provider": name,
                "instance": instance,
                "domain": meta.get("provider_domain"),
                "sync": {},
            },
        )
        p["sync"][meta.get("media_type") or "?"] = entry
        if meta.get("media_type") == "track" and entry["next_run"]:
            track_runs.append({"next_run": entry["next_run"], "provider": name})

    out = list(providers.values())
    for p in out:
        p["failed"] = sorted(m for m, e in p["sync"].items() if e["status"] == "failed")
    if failed_only:
        out = [p for p in out if p["failed"]]
    out.sort(key=lambda p: (not p["failed"], p["provider"].lower()))
    return {
        "providers": out,
        # Track syncs are the long, request-heavy ones: runs of several
        # accounts of one server that overlap can trip its rate limit.
        "next_track_syncs": sorted(track_runs, key=lambda r: r["next_run"]),
    }
