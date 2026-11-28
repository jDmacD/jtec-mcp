"""Bitwarden Secrets Manager MCP tools, value-blind: list secrets and create
them without a secret value ever passing through the agent.

There is deliberately no tool that returns a value."""

from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.bws.client import BwsClient
from jtec_mcp.bws.values import generate, read_input
from jtec_mcp.errors import ToolError

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
CREATE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _short(secret: dict) -> dict:
    note = (secret.get("note") or "").strip()
    return {
        "key": secret.get("key"),
        "id": secret.get("id"),
        "note": note[:120] + ("…" if len(note) > 120 else ""),
        "revised": (secret.get("revisionDate") or "")[:10],
    }


def register(server: MCPServer, client: BwsClient) -> None:
    async def _ensure_new(key: str) -> None:
        if any(s.get("key") == key for s in await client.list_secrets()):
            raise ToolError(
                f"a secret named {key!r} already exists in the project; pick another name"
            )

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def bws_secrets(search: str | None = None, limit: int = 100) -> str:
        """Secrets in the configured Bitwarden Secrets Manager project: key,
        id, note and last revision date, sorted by key. Never their values.

        `search` filters by a case-insensitive substring of the key or note.
        Use the id in an ExternalSecret (`remoteRef.key`): the cluster's
        Bitwarden store looks secrets up by id, not by name.
        """
        found = sorted(await client.list_secrets(), key=lambda s: (s.get("key") or "").lower())
        if search:
            needle = search.lower()
            found = [s for s in found if needle in f"{s.get('key')} {s.get('note') or ''}".lower()]
        return _compact(
            {"total": len(found), "secrets": [_short(s) for s in found[: max(limit, 1)]]}
        )

    @server.tool(annotations=CREATE, structured_output=False)
    async def bws_create_generated_secret(
        key: str, length: int = 32, alphabet: str = "alnum", note: str | None = None
    ) -> str:
        """Create a secret with a random value generated here, and return its
        id. The value is never shown, so use this for passwords and tokens
        that only machines read (e.g. an ExternalSecret).

        `alphabet` is `alnum` (letters and digits), `urlsafe` (plus `-_`) or
        `hex`; `length` is 16 to 256 characters. `note` is stored with the
        secret: say what uses it. Refuses a key that already exists in the
        project, since name lookups (secretspec) need unique keys.
        """
        await _ensure_new(key)
        created = await client.create(key, generate(alphabet, length), note)
        return _compact({"created": _short(created), "length": length, "alphabet": alphabet})

    @server.tool(annotations=CREATE, structured_output=False)
    async def bws_create_secret_from_file(
        key: str, path: str, note: str | None = None, keep_trailing_newline: bool = False
    ) -> str:
        """Create a secret whose value is the contents of a local file (e.g. a
        token a tool wrote, or a file decrypted from sops), and return its id.
        The value is never shown.

        The file must be a regular file of at most 64 KiB inside one of the
        configured `input_dirs`. One trailing newline is dropped unless
        `keep_trailing_newline`. Delete the file afterwards if it held a
        plaintext secret. Refuses a key that already exists in the project.
        """
        value = read_input(path, client.input_dirs, keep_trailing_newline)
        await _ensure_new(key)
        created = await client.create(key, value, note)
        return _compact({"created": _short(created), "bytes": len(value.encode())})
