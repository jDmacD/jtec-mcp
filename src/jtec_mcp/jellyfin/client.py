"""Thin async client for Jellyfin's REST API (the server publishes its OpenAPI
spec at /api-docs/openapi.json). Auth is an API key sent as
`Authorization: MediaBrowser Token="<key>"`."""

from __future__ import annotations

import httpx

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import check

ITEM_FIELDS = "MediaSources,Path"


class JellyfinClient:
    def __init__(
        self,
        service: ServiceConfig,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._http = httpx.AsyncClient(
            base_url=service.url,
            headers={"Authorization": f'MediaBrowser Token="{api_key}"'},
            verify=service.verify_tls,
            timeout=30,
            transport=transport,
        )

    async def _get(self, path: str, **params):
        r = check(await self._http.get(path, params=params or None), "Jellyfin")
        return r.json() if r.content else None

    async def sessions(self, active_within_s: int = 900) -> list[dict]:
        return await self._get("/Sessions", activeWithinSeconds=active_within_s)

    async def search(self, term: str, types: str = "Movie,Series,Episode", limit: int = 10):
        data = await self._get(
            "/Items",
            searchTerm=term,
            IncludeItemTypes=types,
            Recursive="true",
            Fields=ITEM_FIELDS,
            Limit=limit,
        )
        return data.get("Items", [])

    async def item(self, item_id: str) -> dict | None:
        data = await self._get("/Items", ids=item_id, Fields=ITEM_FIELDS)
        items = data.get("Items", [])
        return items[0] if items else None

    async def episodes(self, series_id: str, season: int | None = None) -> list[dict]:
        params = {"Fields": ITEM_FIELDS}
        if season is not None:
            params["season"] = season
        return (await self._get(f"/Shows/{series_id}/Episodes", **params)).get("Items", [])

    # Live TV and scheduled tasks (used by tunarr_guide_refresh).

    async def livetv_channels(self) -> list[dict]:
        data = await self._get("/LiveTv/Channels", enableImages="false", enableUserData="false")
        return data.get("Items", [])

    async def livetv_programs(self, channel_ids: list[str], since: str, until: str) -> list[dict]:
        """Programmes starting in [since, until) (ISO 8601 UTC), paged."""
        out, start = [], 0
        while True:
            data = await self._get(
                "/LiveTv/Programs",
                channelIds=",".join(channel_ids),
                minStartDate=since,
                maxStartDate=until,
                startIndex=start,
                limit=500,
                enableImages="false",
                enableUserData="false",
                enableTotalRecordCount="true",
            )
            items = data.get("Items", [])
            out += items
            start += len(items)
            if not items or start >= data.get("TotalRecordCount", 0):
                return out

    async def scheduled_tasks(self) -> list[dict]:
        return await self._get("/ScheduledTasks", isHidden="false")

    async def scheduled_task(self, task_id: str) -> dict:
        return await self._get(f"/ScheduledTasks/{task_id}")

    async def start_task(self, task_id: str) -> None:
        check(await self._http.post(f"/ScheduledTasks/Running/{task_id}"), "Jellyfin")
