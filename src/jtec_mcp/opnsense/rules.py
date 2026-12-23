"""Read-only OPNsense tools: port forwards and firewall aliases.

A service of its own (`opnsense_ro`) with its own API user, because OPNsense's
"Destination NAT" privilege covers writing too: that user also gets "System:
Deny config write", which would break the write tools of `opnsense`.
"""

from __future__ import annotations

import json
import re

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.errors import ToolError
from jtec_mcp.opnsense.client import OpnsenseClient

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)


def _on(value) -> bool:
    return str(value).lower() in ("1", "true")


def _side(row: dict, side: str) -> dict:
    out = {
        "network": row.get(f"{side}.network") or "any",
        "port": row.get(f"{side}.port") or "any",
    }
    if _on(row.get(f"{side}.not")):
        out["inverted"] = True
    return out


def nat_rule(row: dict) -> dict:
    """The fields that decide who reaches what; everything else is dropped."""
    return {
        "description": row.get("descr") or "",
        "enabled": not _on(row.get("disabled")),
        "automatic": _on(row.get("is_automatic")),
        "interface": row.get("%interface") or row.get("interface") or "",
        "ip": row.get("%ipprotocol") or row.get("ipprotocol") or "any",
        "protocol": row.get("%protocol") or row.get("protocol") or "any",
        "source": _side(row, "source"),
        "destination": _side(row, "destination"),
        "target": row.get("target") or "",
        "target_port": row.get("local-port") or "",
        "no_redirect": _on(row.get("nordr")),
        # "": a separate filter rule must admit the traffic; "pass": the
        # forward admits it by itself, whatever the filter rules say.
        "filter_rule": row.get("pass") or "manual",
        "log": _on(row.get("log")),
    }


def _content(row: dict) -> list[str]:
    """What an alias is made of. A download URL can carry a login or a token,
    so its user info and query are cut."""
    items = str(row.get("content") or "").splitlines()
    return [re.sub(r"(://)[^/@]*@|\?.*", r"\1", i) if "://" in i else i for i in items if i]


def alias(row: dict, entries: int) -> dict:
    """Named fields only: an alias row can also hold the user name and
    password of its download URL."""
    content = _content(row)
    out = {
        "name": row.get("name"),
        "type": row.get("%type") or row.get("type"),
        "enabled": _on(row.get("enabled")),
        "description": row.get("description") or "",
        "entries_in_use": row.get("current_items"),
        "last_updated": row.get("last_updated") or None,
        "content_total": len(content),
        "content": content[:entries],
    }
    return out


def register(server: MCPServer, client: OpnsenseClient) -> None:
    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def opnsense_nat_rules(contains: str | None = None) -> str:
        """The firewall's port forwards (destination NAT), in rule order: what
        a connection from outside can reach, and from which sources.

        Each has its interface, protocol, source, destination and the internal
        `target` and `target_port`. A source or target may be an alias; look
        it up with opnsense_aliases. `filter_rule` is `pass` when the forward
        admits traffic by itself, `rule` when it has its own linked filter
        rule, and `manual` when a separate filter rule must allow it.
        `automatic` rules are OPNsense's own. `contains` keeps rules with that
        text in any of these fields. Outbound and 1:1 NAT aren't covered.
        """
        rules = [nat_rule(r) for r in await client.nat_rules()]
        if contains:
            rules = [r for r in rules if contains.lower() in json.dumps(r).lower()]
        return json.dumps({"total": len(rules), "rules": rules}, separators=(",", ":"))

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def opnsense_aliases(contains: str | None = None, entries: int = 30) -> str:
        """Firewall aliases: the named address, network and port lists that
        rules refer to.

        `content` is what is configured (for a URL table, its URL without
        any login or query), cut to
        `entries` items with `content_total` giving the full count.
        `entries_in_use` is how many addresses the firewall holds now and
        `last_updated` when a downloaded list was last refreshed, so an empty
        or stale list shows. `contains` keeps aliases with that text in their
        name, description or content.
        """
        if entries < 0:
            raise ToolError("entries must be 0 or more")
        rows = await client.aliases()
        if contains:
            needle = contains.lower()
            rows = [
                r
                for r in rows
                if any(
                    needle in str(text or "").lower()
                    for text in (r.get("name"), r.get("description"), *_content(r))
                )
            ]
        found = [alias(r, entries) for r in rows]
        return json.dumps({"total": len(found), "aliases": found}, separators=(",", ":"))
