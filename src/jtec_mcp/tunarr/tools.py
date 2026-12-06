"""Tunarr MCP tools: check the channels' schedule, and push a lineup change
through to Jellyfin's Live TV guide."""

from __future__ import annotations

import datetime as dt
import json

import anyio
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.errors import ToolError
from jtec_mcp.tunarr import guide
from jtec_mcp.tunarr.client import TunarrClient

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
REFRESH = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _jf_time(s: str) -> dt.datetime:
    # Jellyfin writes 7 fractional digits ("2026-12-06T10:15:00.0000000Z").
    return dt.datetime.fromisoformat(s[:19]).replace(tzinfo=dt.UTC)


def register(server: MCPServer, client: TunarrClient, jellyfin=None) -> None:
    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def tunarr_schedule_check(
        same_episode_hours: float = 6, film_days: float = 3, off_air_title: str = ""
    ) -> str:
        """Check every Tunarr channel's schedule over the guide Tunarr serves
        (its XMLTV, usually the next 7 days), and report what looks wrong.

        Per channel: programme, episode and film counts; distinct episodes and
        the shortest gap before an episode comes round again on that channel;
        silences over 10 minutes and overlaps; and, when an off-air title is
        known, each night's closing and reopening time ("Sun 06 00:55-06:00",
        the date being the evening's). `series_on_air` gives, per part of the
        day, the fewest and average channels on a series episode while any
        channel is on air. `same_episode` lists one episode airing on two
        channels within `same_episode_hours` (channels sharing a series drift
        into step); `film_repeats` lists one film shown twice within
        `film_days`, on any channels. Closest cases first.

        A programme with an episode number is an episode; one without is a
        film. `off_air_title` (default: the configured one) is part of the
        title of the clip channels loop while closed down; without it closedown
        shows as one long film. Times are in the configured local time zone.
        """
        off = off_air_title or client.off_air_title
        progs = guide.parse(await client.xmltv(), off)
        return _compact(guide.check(progs, client.tz, same_episode_hours, film_days))

    @server.tool(annotations=REFRESH, structured_output=False)
    async def tunarr_guide_refresh(compare_hours: int = 24, wait_s: int = 300) -> str:
        """Push Tunarr's current lineups into Jellyfin's Live TV guide, then
        check that the two agree. Run it after changing a channel's
        programming.

        Steps: Tunarr regenerates its XMLTV; Jellyfin runs its "Refresh Guide"
        task (waiting up to `wait_s`); then Jellyfin's guide for the next
        `compare_hours` is matched against Tunarr's by channel number, start
        minute and title (off-air programmes excluded).

        Jellyfin keeps its own copy of the XMLTV file and reuses it while it is
        under an hour old, so a refresh soon after the previous one can leave
        the old guide in place: the result's `in_sync` is then false with many
        `missing_in_jellyfin`. Rerun once that copy is an hour old, or delete
        `<jellyfin cache>/xmltv/<listing provider id>.xml` first. Without
        Jellyfin configured, only Tunarr's XMLTV is regenerated."""
        await client.refresh_xmltv()
        out = {"tunarr_xmltv": "regenerated"}
        if jellyfin is None:
            out["jellyfin"] = "not configured"
            return _compact(out)

        task = next(
            (t for t in await jellyfin.scheduled_tasks() if t.get("Key") == "RefreshGuide"), None
        )
        if task is None:
            raise ToolError("Jellyfin has no RefreshGuide scheduled task (is Live TV set up?)")
        before = (task.get("LastExecutionResult") or {}).get("EndTimeUtc")
        if task.get("State") == "Idle":
            await jellyfin.start_task(task["Id"])
        with anyio.move_on_after(wait_s):
            while True:
                await anyio.sleep(3)
                task = await jellyfin.scheduled_task(task["Id"])
                last = task.get("LastExecutionResult") or {}
                if task.get("State") == "Idle" and last.get("EndTimeUtc") != before:
                    break
        last = task.get("LastExecutionResult") or {}
        out["jellyfin_refresh"] = {
            "state": task.get("State"),
            "status": last.get("Status"),
            "ended": last.get("EndTimeUtc"),
            **({"error": last["ErrorMessage"]} if last.get("ErrorMessage") else {}),
        }
        if task.get("State") != "Idle":
            out["jellyfin_refresh"]["note"] = f"still running after {wait_s}s; compare skipped"
            return _compact(out)

        off = client.off_air_title
        now = dt.datetime.now(dt.UTC)
        until = now + dt.timedelta(hours=compare_hours)
        chans = await jellyfin.livetv_channels()
        number = {c["Id"]: str(c.get("ChannelNumber") or c.get("Number") or "") for c in chans}
        items = await jellyfin.livetv_programs(list(number), _iso(now), _iso(until))
        jf = [
            {
                "channel": number.get(i.get("ChannelId"), ""),
                "start": _jf_time(i["StartDate"]),
                "title": i.get("Name") or "",
            }
            for i in items
            if i.get("StartDate") and not (off and off.lower() in (i.get("Name") or "").lower())
        ]
        tunarr = guide.parse(await client.xmltv(), off)
        diff = guide.compare(tunarr, jf, now, until)
        diff["in_sync"] = diff["missing_in_jellyfin"] == 0 and diff["extra_in_jellyfin"] == 0
        out["compare"] = diff
        return _compact(out)
