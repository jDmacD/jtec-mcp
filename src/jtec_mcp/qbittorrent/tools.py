"""qBittorrent MCP tools: inspect a torrent, diagnose a stalled swarm, recategorise,
force a recheck."""

from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.errors import ToolError
from jtec_mcp.qbittorrent import swarm
from jtec_mcp.qbittorrent.client import QbittorrentClient

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
HASH_LEN = (40, 64)


def _is_hash(q: str) -> bool:
    return len(q) in HASH_LEN and all(c in "0123456789abcdefABCDEF" for c in q)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


async def inspect(client: QbittorrentClient, t: dict) -> dict:
    """A torrent's summary, plus its swarm diagnosis and trackers."""
    h = t["hash"]
    out = swarm.summarize(t)
    out["swarm"] = swarm.diagnose(t, await client.peers(h))
    out["swarm"].update(swarm.tracker_summary(await client.trackers(h)))
    return out


async def _select(client: QbittorrentClient, query: str, hashes: list[str] | None) -> list[dict]:
    """Torrents by `hashes`, or by `query` (an info-hash or part of the name)."""
    q = query.strip()
    if hashes:
        found = await client.torrents(hashes=hashes)
    elif q and _is_hash(q):
        found = await client.torrents(hashes=[q])
    elif q:
        found = [t for t in await client.torrents() if q.lower() in (t.get("name") or "").lower()]
    else:
        raise ToolError("give `query` or `hashes`")
    if not found:
        raise ToolError(f"no torrent matches {hashes or query!r}")
    return found


def register(server: MCPServer, client: QbittorrentClient) -> None:
    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def qbittorrent_torrent(query: str = "", state: str = "", limit: int = 3) -> str:
        """Inspect torrents in qBittorrent and diagnose why they are stuck.

        `query` is an info-hash or a case-insensitive part of the name. Without
        a query, `state` picks torrents by qBittorrent's filter (`stalled`,
        `downloading`, `errored`, ...); with neither, it checks every stalled
        download, including magnets stuck fetching metadata. Up to `limit`
        matches get the full check: peers (how many are seeds, how many sit at
        the same percentage, whether any seed is sending), availability and
        trackers, with plain-language
        `findings` (e.g. a swarm stuck at 64% behind a seed that never sends).
        Further matches are listed by name only. For a download an arr app
        grabbed, arr_queue shows the same check next to the arr's own status.
        """
        q = query.strip()
        if q and _is_hash(q):
            found = await client.torrents(hashes=[q])
        elif q or state:
            found = await client.torrents(filter=state or None)
            if q:
                found = [t for t in found if q.lower() in (t.get("name") or "").lower()]
        else:
            # qBittorrent's own stalled filters leave out magnets stuck on metadata.
            found = [t for t in await client.torrents() if swarm.is_stalled(t)]
            if not found:
                return _compact({"torrents": [], "note": "no stalled downloads"})
        if not found:
            raise ToolError(f"no torrent matches {query or state!r}")
        found.sort(key=lambda t: t.get("added_on") or 0, reverse=True)
        checked = [await inspect(client, t) for t in found[: max(limit, 1)]]
        rest = [t.get("name") for t in found[max(limit, 1) :]]
        return _compact({"torrents": checked, "more": rest or None})

    @server.tool(annotations=WRITE, structured_output=False)
    async def qbittorrent_set_category(
        category: str,
        query: str = "",
        hashes: list[str] | None = None,
        from_category: str = "",
        auto_manage: bool = True,
        dry_run: bool = True,
    ) -> str:
        """Move torrents to another qBittorrent category, e.g. a Prowlarr grab
        into the category an arr app imports from.

        Pick torrents by `hashes`, or by `query` (case-insensitive part of the
        name); `from_category` narrows either (e.g. "prowlarr", where
        prowlarr_grab's downloads land). `category` must already exist in
        qBittorrent. With `auto_manage` (default) automatic torrent management
        is turned on too, so qBittorrent moves the data to the category's save
        path; without it the files stay where they are. A move within one
        filesystem is a rename, across filesystems a full copy (state
        `moving`). Dry run by default: lists each torrent's current and new
        category and save path. Done torrents keep seeding.
        """
        cats = await client.categories()
        if category not in cats:
            raise ToolError(f"no category {category!r}; existing: {sorted(cats)}")
        found = await _select(client, query, hashes)
        if from_category:
            found = [t for t in found if t.get("category") == from_category]
        if not found:
            raise ToolError(f"no torrent matches {hashes or query!r} in {from_category!r}")
        new_path = (cats[category].get("savePath") or "") if auto_manage else None
        rows = [
            {
                "name": t.get("name"),
                "hash": t["hash"],
                "category": t.get("category") or None,
                "save_path": t.get("save_path"),
                "new_save_path": new_path or t.get("save_path"),
                "progress_pct": round((t.get("progress") or 0) * 100, 1),
            }
            for t in found
        ]
        if dry_run:
            return _compact({"dry_run": True, "category": category, "torrents": rows})
        hs = [t["hash"] for t in found]
        await client.set_category(hs, category)
        if auto_manage:
            await client.set_auto_management(hs, True)
        after = {t["hash"]: t for t in await client.torrents(hashes=hs)}
        for r in rows:
            a = after.get(r["hash"], {})
            r.update(
                category=a.get("category"),
                save_path=a.get("save_path"),
                auto_managed=a.get("auto_tmm"),
                state=a.get("state"),
            )
            r.pop("new_save_path")
        return _compact({"category": category, "torrents": rows})

    @server.tool(annotations=WRITE, structured_output=False)
    async def qbittorrent_recheck(
        query: str = "", hashes: list[str] | None = None, dry_run: bool = True
    ) -> str:
        """Force qBittorrent to re-verify torrents' data against their piece
        hashes, e.g. after the filesystem reported corrupt blocks (btrfs csum
        failures) in a downloaded file.

        Pick torrents by `hashes`, or by `query` (an info-hash or part of the
        name). Pieces that fail (bad data, or a read error from the disk) are
        marked missing and downloaded again in place, so an arr import that
        hardlinks the file is repaired too. The whole torrent is re-read, so a
        large one takes a while (state `checkingUP`/`checkingDL`); follow it
        with qbittorrent_torrent. Dry run by default: lists what would be
        rechecked.
        """
        found = await _select(client, query, hashes)
        rows = [
            {
                "name": t.get("name"),
                "hash": t["hash"],
                "state": t.get("state"),
                "progress_pct": round((t.get("progress") or 0) * 100, 1),
                "size_gb": round((t.get("size") or 0) / 1e9, 2),
            }
            for t in found
        ]
        if dry_run:
            return _compact({"dry_run": True, "torrents": rows})
        hs = [t["hash"] for t in found]
        await client.recheck(hs)
        after = {t["hash"]: t for t in await client.torrents(hashes=hs)}
        for r in rows:
            r["state"] = after.get(r["hash"], {}).get("state")
        return _compact({"rechecked": len(rows), "torrents": rows})
