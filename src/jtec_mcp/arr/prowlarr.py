"""Prowlarr tools: indexer status, tests, enabling or disabling an indexer,
and free-text search across the indexers (with a grab to Prowlarr's
download client).

Search (`GET /api/v1/search`, the call arr-mcp's prowlarr_search makes):
`query`, `type` (search, tvsearch, movie, music, book), repeated
`categories` and `indexerIds`. Results carry `downloadUrl`/`magnetUrl`
with Prowlarr's API key in them: never return those. A grab is
`POST /api/v1/search` with `{guid, indexerId}` from a recent search; Prowlarr
looks the release up in its cache and sends it to its own download client.
"""

from __future__ import annotations

import json

import httpx
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.arr.client import ArrClient
from jtec_mcp.errors import ToolError

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
TEST = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)
# An indexer behind FlareSolverr can take over a minute per test.
TEST_TIMEOUT = 180

SEARCH_TIMEOUT = 180
GRAB = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
# Prowlarr category ids, for the tool docs and the results.
CATEGORIES = {
    2000: "movies",
    3000: "audio",
    3030: "audiobook",
    5000: "tv",
    7000: "books",
    7020: "ebook",
}

CHANGE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _failures(result: dict) -> list[str] | None:
    msgs = [f.get("errorMessage") for f in result.get("validationFailures") or []]
    return [m for m in msgs if m] or None


def _release(r: dict) -> dict:
    """A search result as the agent needs it (no download URLs: they hold the API key)."""
    cats = [x.get("id") for x in r.get("categories") or []]
    return {
        "guid": r.get("guid"),
        "indexer_id": r.get("indexerId"),
        "indexer": r.get("indexer"),
        "title": r.get("title"),
        "mb": round((r.get("size") or 0) / 1e6, 1),
        "seeders": r.get("seeders"),
        "leechers": r.get("leechers"),
        "files": r.get("files"),
        "categories": [CATEGORIES.get(x, x) for x in cats if x is not None] or None,
        "published": (r.get("publishDate") or "")[:10] or None,
        "protocol": r.get("protocol"),
    }


def register(server: MCPServer, c: ArrClient) -> None:
    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def prowlarr_search(
        query: str,
        categories: list[int] | None = None,
        indexer_ids: list[int] | None = None,
        search_type: str = "search",
        min_seeders: int = 0,
        limit: int = 25,
    ) -> str:
        """Free-text search across Prowlarr's indexers, for things no arr app
        tracks (an audiobook, a one-off release).

        `categories`: Prowlarr ids, e.g. 3030 audiobook, 7000 books, 7020 ebook,
        3000 audio, 2000 movies, 5000 TV (none: all). `indexer_ids` from
        prowlarr_indexers limits the search. `search_type`: search (default),
        tvsearch, movie, music or book. Results are sorted by seeders, those
        under `min_seeders` dropped, `limit` kept. Each has guid and indexer_id
        for prowlarr_grab, title, size (mb), seeders, file count, categories and
        publish date. Indexers behind FlareSolverr can make this take a minute.
        """
        params: dict = {"query": query, "type": search_type}
        if categories:
            params["categories"] = categories
        if indexer_ids:
            params["indexerIds"] = indexer_ids
        try:
            raw = await c.send("GET", "/search", params=params, timeout=SEARCH_TIMEOUT)
        except httpx.TimeoutException:
            raise ToolError(
                f"Prowlarr search timed out after {SEARCH_TIMEOUT}s; narrow it with indexer_ids"
            ) from None
        rel = [_release(r) for r in raw or []]
        rel = [r for r in rel if (r["seeders"] or 0) >= min_seeders]
        rel.sort(key=lambda r: r["seeders"] or 0, reverse=True)
        return _compact(
            {"total": len(raw or []), "shown": len(rel[:limit]), "results": rel[:limit]}
        )

    @server.tool(annotations=GRAB, structured_output=False)
    async def prowlarr_grab(guid: str, indexer_id: int) -> str:
        """Send one prowlarr_search result to Prowlarr's download client
        (qBittorrent), by its `guid` and `indexer_id`. Prowlarr finds the
        release in its search cache, so grab soon after searching; an expired
        one fails and needs a new search. Check progress with
        qbittorrent_torrent."""
        result = await c.send(
            "POST", "/search", json={"guid": guid, "indexerId": indexer_id}, timeout=SEARCH_TIMEOUT
        )
        r = result if isinstance(result, dict) else {}
        return _compact({"grabbed": True, "title": r.get("title"), "indexer": r.get("indexer")})

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def prowlarr_indexers() -> str:
        """Prowlarr's indexers: id, enabled, tags (e.g. a VPN proxy or
        FlareSolverr) and, for failing ones, when the failures began and until
        when Prowlarr is backing off. Ids feed prowlarr_test and
        prowlarr_set_indexer.
        """
        indexers, status, tags = await c.indexers(), await c.indexer_status(), await c.tags()
        by_id = {s["indexerId"]: s for s in status}
        out = []
        for i in sorted(indexers, key=lambda i: i.get("name", "").lower()):
            row = {
                "id": i["id"],
                "name": i.get("name"),
                "enabled": i.get("enable"),
                "tags": [tags.get(t, t) for t in i.get("tags") or []] or None,
            }
            if s := by_id.get(i["id"]):
                row["failing_since"] = s.get("initialFailure")
                row["backoff_until"] = s.get("disabledTill")
            out.append(row)
        return _compact(out)

    @server.tool(annotations=TEST, structured_output=False)
    async def prowlarr_test(indexer_id: int = 0, apps: bool = False) -> str:
        """Test Prowlarr's indexers, or one indexer, or its app connections.

        With no `indexer_id`, tests every enabled indexer; a passing test also
        ends a failure backoff, e.g. after the VPN or FlareSolverr was down.
        `indexer_id` tests one indexer, enabled or not (use it before
        re-enabling). `apps=true` tests the connections to Sonarr, Radarr and
        the others instead.
        """
        if apps:
            results = await c.send("POST", "/applications/testall", timeout=TEST_TIMEOUT)
            names = {a["id"]: a.get("name") for a in await c.get("/applications")}
        elif indexer_id:
            body = await c.get(f"/indexer/{indexer_id}")
            try:
                await c.send("POST", "/indexer/test", json=body, timeout=TEST_TIMEOUT)
                return _compact([{"id": indexer_id, "name": body.get("name"), "ok": True}])
            except httpx.TimeoutException:
                return _compact(
                    [
                        {
                            "id": indexer_id,
                            "name": body.get("name"),
                            "ok": False,
                            "error": f"no answer within {TEST_TIMEOUT}s",
                        }
                    ]
                )
            except ToolError as e:
                return _compact(
                    [{"id": indexer_id, "name": body.get("name"), "ok": False, "error": str(e)}]
                )
        else:
            try:
                results = await c.send("POST", "/indexer/testall", timeout=TEST_TIMEOUT)
            except httpx.TimeoutException as e:
                raise ToolError(
                    f"Prowlarr's test of all indexers took over {TEST_TIMEOUT}s; "
                    "test the slow ones one at a time"
                ) from e
            names = {i["id"]: i.get("name") for i in await c.indexers()}
        return _compact(
            [
                {
                    "id": r.get("id"),
                    "name": names.get(r.get("id")),
                    "ok": r.get("isValid"),
                    "errors": _failures(r),
                }
                for r in results or []
            ]
        )

    @server.tool(annotations=CHANGE, structured_output=False)
    async def prowlarr_set_indexer(indexer_id: int, enabled: bool, force: bool = False) -> str:
        """Enable or disable a Prowlarr indexer.

        Prowlarr tests an indexer when it is saved, so enabling one that fails
        its test is refused with the test's error (run prowlarr_test first).
        `force=true` saves it anyway. Prowlarr then syncs the change to the
        apps.
        """
        body = await c.get(f"/indexer/{indexer_id}")
        if body.get("enable") == enabled:
            return _compact({"id": indexer_id, "name": body.get("name"), "unchanged": True})
        body["enable"] = enabled
        params = {"forceSave": "true"} if force else None
        saved = await c.send(
            "PUT", f"/indexer/{indexer_id}", params=params, json=body, timeout=TEST_TIMEOUT
        )
        return _compact(
            {"id": indexer_id, "name": saved.get("name"), "enabled": saved.get("enable")}
        )
