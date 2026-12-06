"""Thin async client for Tunarr's REST API (https://tunarr.com). Tunarr has no
API authentication, so the service is registered without a key; keep it on the
LAN. The server publishes its OpenAPI spec at /openapi.json."""

from __future__ import annotations

from zoneinfo import ZoneInfo

import httpx

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import check


class TunarrClient:
    def __init__(
        self,
        service: ServiceConfig,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.options = service.options
        # Local time zone for the schedule check (closing times, parts of day).
        self.tz = ZoneInfo(service.options.get("timezone", "UTC"))
        # Title (or part of one) of the programme a channel loops while off air.
        self.off_air_title = service.options.get("off_air_title")
        self._http = httpx.AsyncClient(
            base_url=service.url,
            verify=service.verify_tls,
            timeout=60,
            transport=transport,
        )

    async def channels(self) -> list[dict]:
        return check(await self._http.get("/api/channels"), "Tunarr").json()

    async def xmltv(self) -> str:
        return check(await self._http.get("/api/xmltv.xml"), "Tunarr").text

    async def refresh_xmltv(self) -> None:
        """Regenerate the XMLTV file from the channels' current lineups."""
        check(await self._http.post("/api/xmltv/refresh"), "Tunarr")
