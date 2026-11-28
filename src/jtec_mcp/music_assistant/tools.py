"""Music Assistant MCP tools: the state of each provider's library sync."""

from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.music_assistant.client import MusicAssistantClient
from jtec_mcp.music_assistant.sync import summarise

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def register(server: MCPServer, client: MusicAssistantClient) -> None:
    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def music_assistant_sync_status(
        provider: str | None = None, failed_only: bool = False
    ) -> str:
        """How each Music Assistant provider's scheduled library sync went.

        One entry per provider instance (e.g. one OpenSubsonic instance per
        household account), with each media type's sync: `status`
        (success/failed), `last_run`, how long it `took`, `next_run` (UTC)
        and the `error` of a failed run. Providers with a failed sync come
        first; `failed_only` drops the rest. `provider` filters by name or
        instance id (substring).

        `next_track_syncs` lists the upcoming track syncs in time order. Track
        syncs are the long ones (minutes, one request per track plus per
        album); several accounts of one server whose runs overlap can hit its
        rate limit (HTTP 429). Syncs repeat a fixed interval after the last
        run, so their spacing drifts.

        Errors have URL query strings removed: Subsonic URLs carry the
        account's credentials. A private provider's sync can only be started
        by its owner (Settings > Providers), not by an admin over the API.
        """
        return _compact(summarise(await client.tasks(), provider, failed_only))
