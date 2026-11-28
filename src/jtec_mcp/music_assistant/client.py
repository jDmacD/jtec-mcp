"""Thin async client for Music Assistant's HTTP API: JSON-RPC style
`POST /api` with `{"command": ..., "args": {...}}` and a bearer token (a
long-lived token from `auth/token/create`, valid one year). The command list is
at `/api-docs/commands.json` on the server. Errors come back as HTTP 4xx/5xx
with an `error` field.

The `music-assistant-client` library speaks the websocket API and pins a model
package to one server release; the two commands used here don't need it."""

from __future__ import annotations

import httpx

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import check


class MusicAssistantClient:
    def __init__(
        self,
        service: ServiceConfig,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._http = httpx.AsyncClient(
            base_url=service.url,
            headers={"Authorization": f"Bearer {api_key}"},
            verify=service.verify_tls,
            timeout=60,
            transport=transport,
        )

    async def command(self, command: str, **args):
        r = await self._http.post("/api", json={"command": command, "args": args})
        return check(r, "Music Assistant").json()

    async def tasks(self) -> list[dict]:
        """Background tasks, including each provider's scheduled library syncs."""
        return await self.command("tasks/list") or []
