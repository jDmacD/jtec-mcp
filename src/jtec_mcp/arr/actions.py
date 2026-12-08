"""Servarr write tools: remove a queue item, search for an item, change
monitoring, import blocked downloads, add an item, import a folder. Each changes the app, so each has a
dry run or a narrow scope."""

from __future__ import annotations

import asyncio
import json
import re
import time

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.arr import blocked_import, folder_import
from jtec_mcp.arr.client import ArrClient
from jtec_mcp.errors import ToolError

REMOVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
SEARCH = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
MONITOR = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
IMPORT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
ADD = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
EPISODE = re.compile(r"^s(\d+)(?:e(\d+))?$", re.IGNORECASE)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


async def _wait_command(c: ArrClient, cmd: dict, wait_s: float, poll_s: float = 2) -> dict:
    deadline = time.monotonic() + wait_s
    while cmd.get("status") not in ("completed", "failed", "aborted", "cancelled"):
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(poll_s)
        cmd = await c.command_status(cmd["id"])
    return {
        "command_id": cmd.get("id"),
        "command": cmd.get("name"),
        "status": cmd.get("status"),
        "message": cmd.get("message"),
    }


def register(server: MCPServer, clients: dict[str, ArrClient], entry) -> None:
    """`entry` turns a raw queue record into the summary arr_queue shows."""
    queue_apps = {n: c for n, c in clients.items() if c.has_queue}

    def get(app: str, pool: dict[str, ArrClient]) -> ArrClient:
        c = pool.get(app.lower())
        if c is None:
            raise ToolError(f"unknown app {app!r}; usable here: {', '.join(pool)}")
        return c

    @server.tool(annotations=REMOVE, structured_output=False)
    async def arr_queue_remove(
        app: str,
        queue_id: int,
        blocklist: bool = True,
        remove_from_client: bool = True,
        search: bool = False,
        dry_run: bool = True,
    ) -> str:
        """Remove a download from a Servarr app's queue (ids from arr_queue).

        Dry run by default: shows the entry and what would happen. With
        `dry_run=false`: `remove_from_client` deletes the torrent and its data
        from qBittorrent; `blocklist` stops the arr grabbing the same release
        again (use it for fakes and dead swarms); `search` starts a search for
        a replacement. Removing without blocklisting lets the arr grab the
        same release on its next search.
        """
        c = get(app, queue_apps)
        record = next((r for r in await c.queue() if r.get("id") == queue_id), None)
        if record is None:
            raise ToolError(f"{c.label} has no queue item {queue_id}; see arr_queue")
        summary = entry(c.name, record)
        plan = {
            "remove_from_client": remove_from_client,
            "blocklist": blocklist,
            "search_replacement": search,
        }
        if dry_run:
            return _compact({"dry_run": True, "would_remove": summary, "with": plan})
        await c.queue_remove(queue_id, remove_from_client, blocklist, search)
        return _compact({"removed": summary, "with": plan})

    @server.tool(annotations=SEARCH, structured_output=False)
    async def arr_search(app: str, item_id: int, episode: str = "", wait_s: int = 30) -> str:
        """Start a search in a Servarr app for one library item (ids from arr_item).

        Searches the whole item: a series, movie, artist or author. For Sonarr,
        `episode` narrows it to a season (`S02`) or an episode (`S02E03`).
        Searches only grab releases for monitored items. Waits up to `wait_s`
        for the command to finish and returns its status; check arr_queue for
        what was grabbed.
        """
        c = get(app, queue_apps)
        name, field, as_list = c.app.search
        if episode:
            if c.name != "sonarr":
                raise ToolError("`episode` only applies to Sonarr")
            m = EPISODE.match(episode.strip())
            if not m:
                raise ToolError("episode must look like S02 or S02E03")
            season = int(m.group(1))
            if m.group(2) is None:
                cmd = await c.command("SeasonSearch", seriesId=item_id, seasonNumber=season)
            else:
                number = int(m.group(2))
                eps = [
                    e["id"]
                    for e in await c.episodes(item_id)
                    if e.get("seasonNumber") == season and e.get("episodeNumber") == number
                ]
                if not eps:
                    raise ToolError(f"series {item_id} has no S{season:02d}E{number:02d}")
                cmd = await c.command("EpisodeSearch", episodeIds=eps)
        else:
            cmd = await c.command(name, **{field: [item_id] if as_list else item_id})
        return _compact(await _wait_command(c, cmd, wait_s))

    movie_apps = {n: c for n, c in queue_apps.items() if c.app.library == "movie"}

    async def arr_import_blocked(
        app: str, queue_id: int | None = None, dry_run: bool = True, wait_s: int = 120
    ) -> str:
        """Import downloads that Radarr or Whisparr grabbed but won't import
        by itself, against the movie or scene each was grabbed for.

        Covers queue items in `importBlocked`, e.g. "Found matching movie via
        grab history, but release was matched to movie by ID. Manual Import
        required." or "Unable to parse download" (common for public-tracker
        names). The grab history names the movie; this is the manual import
        a person would do from Activity → Queue. Without `queue_id` it takes
        every blocked item. Dry run by default: lists each item with the file
        and movie it would import, or why it's skipped.

        Skipped, for a person to look at: grab history naming no movie or
        several, more or fewer than one video file of 100 MB or more, or any
        import rejection other than "Unknown Movie" (the preview reports that
        even when the movie is known). The import uses the app's "auto" mode,
        which copies rather than moves when the download and the library are
        on different filesystems, so the torrent keeps seeding. Waits up to
        `wait_s` per import.
        """
        c = get(app, movie_apps)
        blocked = [r for r in await c.queue() if blocked_import.is_blocked(r)]
        if queue_id is not None:
            blocked = [r for r in blocked if r.get("id") == queue_id]
            if not blocked:
                raise ToolError(f"{c.label} has no blocked queue item {queue_id}; see arr_queue")
        library = {m["id"]: m for m in await c.library()}
        results = []
        for rec in blocked:
            dl = rec.get("downloadId")
            history = await c.download_history(dl) if dl else []
            movies = blocked_import.grabbed_movie_ids(history)
            preview = (
                await c.manual_import_download(dl, next(iter(movies))) if len(movies) == 1 else None
            )
            p = blocked_import.plan(history, preview)
            row = {"queue_id": rec.get("id"), "release": rec.get("title")}
            if p["action"] == "skip":
                results.append({**row, "skipped": p["reason"]})
                continue
            f, movie = p["file"], library.get(p["movie_id"], {})
            row |= {
                "movie": movie.get(c.app.title_field) or p["movie_id"],
                "movie_id": p["movie_id"],
                "file": f.get("path"),
                "quality": ((f.get("quality") or {}).get("quality") or {}).get("name"),
                "size_gb": round((f.get("size") or 0) / 1e9, 2),
            }
            if dry_run:
                results.append({**row, "would_import": True})
                continue
            cmd = await c.command(
                "ManualImport",
                importMode="auto",
                files=[blocked_import.import_file(f, p["movie_id"], dl)],
            )
            done = await _wait_command(c, cmd, wait_s)
            results.append({**row, "status": done["status"], "message": done["message"]})
        return _compact({"dry_run": dry_run, "blocked": len(blocked), "items": results})

    if movie_apps:
        server.tool(annotations=IMPORT, structured_output=False)(arr_import_blocked)

    editable = {n: c for n, c in queue_apps.items() if c.app.editor}

    @server.tool(annotations=MONITOR, structured_output=False)
    async def arr_set_monitored(
        app: str,
        monitored: bool,
        item_ids: list[int] | None = None,
        all_items: bool = False,
        dry_run: bool = True,
    ) -> str:
        """Monitor or unmonitor library items (series, movies or artists) in bulk.

        Give `item_ids` (from arr_item) or `all_items=true`. Dry run by
        default: lists what would change. For Lidarr, unmonitoring also
        unmonitors the artists' albums and sets "monitor new albums" to none;
        albums keep their own flag, so an unmonitored artist with monitored
        albums still gets searched. Not available for Chaptarr, which
        monitors ebooks and audiobooks separately; use
        chaptarr_set_book_monitored.
        """
        c = get(app, editable)
        if not item_ids and not all_items:
            raise ToolError("give item_ids or all_items=true")
        items = await c.library()
        title = c.app.title_field
        chosen = items if all_items else [i for i in items if i.get("id") in set(item_ids)]
        missing = set(item_ids or []) - {i.get("id") for i in chosen}
        if missing:
            raise ToolError(f"{c.label} has no items {sorted(missing)}")
        change = [i for i in chosen if bool(i.get("monitored")) != monitored]
        out = {
            "monitored": monitored,
            "items": len(chosen),
            "changing": [f"{i.get(title)} ({i.get('id')})" for i in change][:50],
        }
        albums = []
        if c.name == "lidarr" and not monitored:
            ids = {i["id"] for i in chosen}
            albums = [
                a["id"] for a in await c.albums() if a.get("artistId") in ids and a.get("monitored")
            ]
            out["albums_unmonitoring"] = len(albums)
        if dry_run:
            return _compact({"dry_run": True, **out})
        await c.set_monitored([i["id"] for i in chosen], monitored)
        if albums:
            await c.set_albums_monitored(albums, False)
        return _compact(out)

    add_apps = {n: c for n, c in queue_apps.items() if n in ("sonarr", "radarr")}
    if not add_apps:
        return

    def _cand(c: ArrClient, x: dict) -> dict:
        ext = "tvdbId" if c.name == "sonarr" else "tmdbId"
        seasons = [s for s in x.get("seasons") or [] if s.get("seasonNumber", 0) > 0]
        out = {
            "title": x.get("title"),
            "year": x.get("year"),
            ext: x.get(ext),
            "network": x.get("network") or x.get("studio"),
            "in_library": bool(x.get("id")),
        }
        if c.name == "sonarr":
            out["seasons"] = len(seasons)
        return out

    @server.tool(annotations=ADD, structured_output=False)
    async def arr_add(
        app: str,
        term: str,
        root_folder: str = "",
        quality_profile: str = "",
        monitored: bool = False,
        search: bool = False,
        dry_run: bool = True,
    ) -> str:
        """Add a series to Sonarr or a movie to Radarr.

        `term` is `tvdb:<id>` (Sonarr), `tmdb:<id>` (Radarr) or a title.
        Dry run by default: lists up to 5 lookup matches. Adding needs
        exactly one match, so use the tvdb:/tmdb: form from the dry run.
        Defaults suit complete packs bought in by hand: unmonitored, no
        search, no new seasons monitored. `root_folder` must be one of the
        app's root folders (required when there are several);
        `quality_profile` is a profile name (default: the profile most of the
        library uses). Follow with arr_import_folder.
        """
        c = get(app, add_apps)
        found = await c.lookup(term)
        cands = [_cand(c, x) for x in found[:5]]
        if dry_run or len(found) != 1:
            note = None if len(found) == 1 else f"{len(found)} matches; add needs exactly one"
            return _compact({"dry_run": True, "matches": cands, "note": note})
        x = found[0]
        if x.get("id"):
            raise ToolError(f"{x.get('title')} is already in {c.label} (id {x['id']})")
        roots = [r["path"] for r in await c.root_folders()]
        if not root_folder:
            if len(roots) != 1:
                raise ToolError(f"give root_folder; {c.label} has {roots}")
            root_folder = roots[0]
        elif root_folder not in roots:
            raise ToolError(f"{root_folder!r} isn't a {c.label} root folder; known: {roots}")
        profiles = await c.quality_profiles()
        if quality_profile:
            ids = [i for i, n in profiles.items() if n.lower() == quality_profile.lower()]
            if not ids:
                raise ToolError(
                    f"no quality profile {quality_profile!r}; known: {sorted(profiles.values())}"
                )
            pid = ids[0]
        else:
            used = [i.get("qualityProfileId") for i in await c.library()]
            pid = max(set(used), key=used.count) if used else min(profiles)
        r = await c.add(folder_import.add_body(c.name, x, root_folder, pid, monitored, search))
        return _compact(
            {
                "added": _cand(c, r) | {"id": r.get("id")},
                "path": r.get("path"),
                "quality_profile": profiles.get(pid),
                "monitored": r.get("monitored"),
                "search": search,
            }
        )

    def _file_summary(c: ArrClient, files: list[dict]) -> list[dict]:
        groups: dict[tuple, int] = {}
        for f in files:
            mi = f.get("mediaInfo") or {}
            k = (
                f.get("seasonNumber"),
                f.get("releaseGroup"),
                mi.get("audioLanguages"),
                mi.get("videoCodec"),
            )
            groups[k] = groups.get(k, 0) + 1
        keys = ("season", "release_group", "audio", "video")
        return [
            {k: v for k, v in zip(keys, g) if v is not None} | {"files": n}
            for g, n in sorted(groups.items(), key=lambda kv: tuple(str(x) for x in kv[0]))
        ]

    @server.tool(annotations=IMPORT, structured_output=False)
    async def arr_import_folder(
        app: str,
        item_id: int,
        folder: str,
        override_rejections: bool = False,
        dry_run: bool = True,
        wait_s: int = 300,
    ) -> str:
        """Manually import a folder (a season pack, a film folder) into one
        Sonarr series or Radarr movie, as Wanted → Manual Import does.

        `folder` is the path as the app sees it (e.g. a qBittorrent save
        path); `item_id` from arr_item or arr_add. Dry run by default: every
        video file with the episodes it matched, quality, languages and any
        rejection. Imports only when every file matched `item_id` (and an
        episode, for Sonarr); fix or move stray files first. Rejections such
        as "Not an upgrade" (a pack replacing mixed releases) block it unless
        `override_rejections`. Uses copy mode, which hardlinks on the same
        filesystem, so the torrent keeps seeding. After the import, reports
        the item's files by season, release group and the audio languages
        the app read from the files (a check that a pack is really English).
        """
        c = get(app, add_apps)
        preview = await c.import_folder_preview(folder)
        p = folder_import.plan(c.name, item_id, preview, override_rejections)
        out = {
            "folder": folder,
            "videos": len(p["rows"]),
            "unmatched": p["unmatched"],
            "rejected": p["rejected"],
            "files": p["rows"][:80],
        }
        if not p["rows"]:
            raise ToolError(f"{c.label} sees no video files under {folder!r}")
        if dry_run or not p["files"]:
            if not dry_run:
                out["not_imported"] = (
                    "unmatched files" if p["unmatched"] else "rejections; pass override_rejections"
                )
            return _compact({"dry_run": dry_run, **out})
        cmd = await c.command("ManualImport", importMode="copy", files=p["files"])
        done = await _wait_command(c, cmd, wait_s)
        out = {k: v for k, v in out.items() if k != "files"}
        out |= {"status": done["status"], "message": done["message"]}
        if done["status"] == "completed":
            out["library"] = _file_summary(c, await c.item_files(item_id))
        return _compact(out)
