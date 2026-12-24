"""OPNsense MCP tools: is a domain blocked, what did a device look up, which
device is this, what did the firewall drop, and pinning a device's address."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.errors import ToolError
from jtec_mcp.opnsense import summary
from jtec_mcp.opnsense.client import OpnsenseClient

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
PIN = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
UNPIN = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _saved(result: dict, what: str) -> str:
    if result.get("result") != "saved":
        raise ToolError(f"OPNsense refused the {what}: {result.get('validations') or result}")
    return result.get("uuid")


def _deleted(result: dict, what: str) -> None:
    if result.get("result") != "deleted":
        raise ToolError(f"OPNsense did not delete the {what}: {result}")


def register(server: MCPServer, client: OpnsenseClient) -> None:
    async def resolve_ip(device: str) -> str:
        """An IP as given, or the single device whose MAC or hostname matches."""
        if summary.is_ip(device):
            return device
        leases, reservations = await asyncio.gather(client.leases(), client.reservations())
        found = [d for d in summary.match_devices(device, leases, reservations, []) if d["ip"]]
        if len(found) != 1:
            names = [(d["ip"], (d["lease"] or {}).get("hostname")) for d in found]
            raise ToolError(f"{device!r} matches {len(found)} devices {names}; pass an IP")
        return found[0]["ip"]

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def opnsense_dns_check(domains: list[str], client_ip: str = "127.0.0.1") -> str:
        """Check whether Unbound's blocklist would block each domain, as seen
        from `client_ip` (policies can be scoped to source networks).

        For each domain: `action` (`Pass` or `Block`), and for blocks the
        list (`bl`, e.g. `ag` = AdGuard, `sb` = Steven Black, `Custom`) and
        the policy name. Parent domains are matched too, so test the exact
        names a site loads (e.g. github.com, octocaptcha.com). To see what a
        device actually looked up, use opnsense_dns_queries.
        """
        if not domains:
            raise ToolError("give at least one domain")

        async def one(d: str) -> dict:
            r = await client.test_blocklist(d.strip().rstrip("."), client_ip)
            out = {"domain": d, "action": r.get("action")}
            policy = r.get("policy") or {}
            if r.get("action") != "Pass":
                out |= {"blocklist": policy.get("bl"), "policy": policy.get("description")}
            return out

        return _compact(await asyncio.gather(*(one(d) for d in domains)))

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def opnsense_dns_queries(
        device: str,
        minutes: int = 60,
        blocked_only: bool = False,
        contains: str | None = None,
        limit: int = 60,
    ) -> str:
        """What one device looked up through Unbound, grouped by domain.

        `device` is an IP, MAC or hostname (resolved through DHCP). Covers
        the last `minutes`. OPNsense returns at most the newest 500 queries
        in the window, so for a busy device shorten `minutes`; `truncated`
        says when the cap was hit. `blocked_only` keeps blocked/dropped
        domains; `contains` keeps domains containing that text. Blocked
        domains come first, then by count; `totals` counts every query by
        action. `time`s are Unix seconds.

        A device with no lookups for a site it visits is resolving elsewhere
        (a corporate VPN or web filter such as Zscaler, DoH in the browser),
        so this firewall's blocklist can't be what blocked it.
        """
        ip = await resolve_ip(device)
        end = int(time.time())
        rows = await client.client_queries(ip, end - minutes * 60, end)
        grouped = summary.group_queries(rows, blocked_only, contains)
        return _compact(
            {
                "device": ip,
                "minutes": minutes,
                "queries": len(rows),
                "truncated": len(rows) >= 500,
                "totals": grouped["totals"],
                "domains_total": len(grouped["domains"]),
                "domains": grouped["domains"][:limit],
            }
        )

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def opnsense_client(query: str) -> str:
        """Find a device on the LAN by IP, MAC or (part of a) hostname.

        Joins its Kea DHCP lease (hostname, MAC vendor, dynamic/static,
        active), its Kea reservation and its Unbound host overrides. A device
        with a reservation and an `A` override is pinned: same address and
        `.lan`-style name whatever DHCP does. An IP match is exact; a
        hostname match is a substring, so it can return several devices.
        """
        leases, reservations, overrides = await asyncio.gather(
            client.leases(), client.reservations(), client.host_overrides()
        )
        found = summary.match_devices(query, leases, reservations, overrides)
        if not found:
            raise ToolError(f"no lease, reservation or host override matches {query!r}")
        return _compact(found)

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def opnsense_firewall_log(
        address: str | None = None,
        action: str | None = "block",
        dstport: str | None = None,
        scan: int = 5000,
        limit: int = 40,
    ) -> str:
        """Firewall-log entries grouped into flows: rule, action, direction,
        source, destination, protocol and port, with counts, first/last time
        and TCP flags.

        Scans the newest `scan` log lines across all interfaces (OPNsense's
        API can't search further back; raise `scan` up to 50000 for a quiet
        address over a longer period, `oldest` says how far it reached), then
        keeps entries where `address` (an IP, MAC or hostname, resolved
        through DHCP) is source or destination, with `action` (`block`,
        `pass`, or null for both) and destination port `dstport`.

        On a block, `new_connections` counts SYNs. Blocks with only
        `PA`/`FA`/`RA` flags are packets for connections pf no longer tracks
        (after sleep, Wi-Fi roaming or an idle timeout), usually harmless
        noise rather than something being refused.
        """
        ip = await resolve_ip(address) if address else None
        rows = await client.firewall_log(max(1, min(scan, 50000)))
        out = summary.group_firewall(rows, ip, action, dstport)
        out["flows_total"] = len(out["flows"])
        out["flows"] = out["flows"][:limit]
        return _compact(out)

    @server.tool(annotations=PIN, structured_output=False)
    async def opnsense_pin_host(
        mac: str,
        ip: str,
        hostname: str,
        domain: str = "lan",
        description: str = "",
        dry_run: bool = True,
    ) -> str:
        """Pin a device: a Kea DHCP reservation (MAC -> IP) plus an Unbound
        host override (`hostname.domain` -> IP, with PTR), then apply both
        services.

        Dry run by default: shows the subnet the IP falls in and any
        conflicts (the IP, MAC or name already reserved or overridden),
        and changes nothing. With `dry_run=false` and no conflicts it adds
        both entries and reconfigures Kea and Unbound. The device keeps its
        old address until it renews its lease (reconnect it, or wait).
        Pick an IP outside the subnet's dynamic pool.
        """
        if not summary.is_ip(ip):
            raise ToolError(f"{ip!r} is not an IP address")
        if not summary.MAC.match(mac):
            raise ToolError(f"{mac!r} is not a MAC address")
        mac = summary.norm_mac(mac)
        fqdn = f"{hostname}.{domain}"
        subnets, reservations, overrides = await asyncio.gather(
            client.subnets(), client.reservations(), client.host_overrides()
        )
        subnet = summary.subnet_for(ip, subnets)
        if subnet is None:
            raise ToolError(f"{ip} is in no Kea subnet: {[s.get('subnet') for s in subnets]}")
        conflicts = summary.pin_conflicts(ip, mac, fqdn, reservations, overrides)
        plan = {
            "reservation": {
                "subnet": subnet.get("subnet"),
                "mac": mac,
                "ip": ip,
                "hostname": hostname,
            },
            "host_override": {"name": fqdn, "A": ip, "ptr": True},
            "conflicts": conflicts,
        }
        if dry_run or conflicts:
            return _compact({"dry_run": True, **plan})

        res_uuid = _saved(
            await client.add_reservation(
                {
                    "subnet": subnet["uuid"],
                    "ip_address": ip,
                    "hw_address": mac,
                    "hostname": hostname,
                    "description": description,
                }
            ),
            "reservation",
        )
        kea = await client.reconfigure_kea()
        host_uuid = _saved(
            await client.add_host_override(
                {
                    "enabled": "1",
                    "hostname": hostname,
                    "domain": domain,
                    "rr": "A",
                    "server": ip,
                    "addptr": "1",
                    "description": description,
                }
            ),
            "host override",
        )
        unbound = await client.reconfigure_unbound()
        return _compact(
            {
                "dry_run": False,
                **plan,
                "reservation_uuid": res_uuid,
                "host_override_uuid": host_uuid,
                "kea": kea.get("status"),
                "unbound": unbound.get("status"),
            }
        )

    @server.tool(annotations=UNPIN, structured_output=False)
    async def opnsense_unpin_host(
        ip: str,
        hostname: str,
        domain: str = "lan",
        dry_run: bool = True,
        force: bool = False,
    ) -> str:
        """Unpin a retired device, the reverse of opnsense_pin_host: delete its
        Kea reservation and Unbound host override(s), then apply each service
        that changed.

        An entry is deleted only if both `ip` and the name match (`hostname`
        for the reservation, `hostname.domain` for an override). Other entries
        on the IP are listed and left alone.

        Dry run by default: shows what would be deleted (keep it: it has what
        opnsense_pin_host needs to recreate the pin), any active lease and any
        `blockers`. With `dry_run=false` it refuses an active lease unless
        `force=true`. It always refuses an override that has aliases, because
        OPNsense deletes them with it: move or remove them first.
        """
        if not summary.is_ip(ip):
            raise ToolError(f"{ip!r} is not an IP address")
        fqdn = f"{hostname}.{domain}"
        leases, reservations, overrides = await asyncio.gather(
            client.leases(), client.reservations(), client.host_overrides()
        )
        found = summary.unpin_matches(ip, hostname, fqdn, reservations, overrides)
        res, hosts = found["reservations"], found["overrides"]
        others = {
            "other_reservations": [
                {"uuid": r.get("uuid"), "hostname": r.get("hostname"), "mac": r.get("hw_address")}
                for r in found["other_reservations"]
            ],
            "other_overrides": [
                {"uuid": o.get("uuid"), "name": f"{o.get('hostname')}.{o.get('domain')}"}
                for o in found["other_overrides"]
            ],
        }
        if len(res) > 1:
            uuids = [r.get("uuid") for r in res]
            raise ToolError(
                f"{len(res)} reservations match {ip} and {hostname!r} ({uuids}); "
                "remove the duplicate in OPNsense first"
            )
        if not res and not hosts:
            raise ToolError(
                f"no reservation or host override matches both {ip} and {fqdn}; "
                f"also on {ip}: {others}"
            )

        aliases = []
        for rows in await asyncio.gather(*(client.host_aliases(o["uuid"]) for o in hosts)):
            aliases += [
                {"uuid": a.get("uuid"), "hostname": a.get("hostname"), "domain": a.get("domain")}
                for a in rows
            ]
        active = summary.active_leases(ip, res[0].get("hw_address") if res else None, leases)
        blockers = []
        if active and not force:
            blockers.append("the device has an active lease (force=true to unpin anyway)")
        if aliases:
            blockers.append("the override has aliases, which OPNsense would delete with it")
        plan = {
            "reservation": {
                "uuid": res[0].get("uuid"),
                "mac": res[0].get("hw_address"),
                "ip": ip,
                "hostname": res[0].get("hostname"),
                "description": res[0].get("description") or "",
            }
            if res
            else None,
            "host_overrides": [
                {
                    "uuid": o.get("uuid"),
                    "hostname": o.get("hostname"),
                    "domain": o.get("domain"),
                    "rr": o.get("rr"),
                    "server": o.get("server"),
                    "enabled": o.get("enabled"),
                    "description": o.get("description") or "",
                }
                for o in hosts
            ],
            "active_leases": active,
            "aliases": aliases,
            **others,
            "blockers": blockers,
        }
        if dry_run:
            return _compact({"dry_run": True, **plan})
        if blockers:
            raise ToolError(f"not unpinning {fqdn}: {'; '.join(blockers)}. Nothing was changed.")

        removed: list[str] = []
        changed: set[str] = set()
        status: dict[str, str | None] = {}
        step = ""
        try:
            if res:
                step = f"deleting reservation {res[0]['uuid']}"
                _deleted(await client.del_reservation(res[0]["uuid"]), "reservation")
                removed.append(f"reservation {res[0]['uuid']}")
                changed.add("kea")
                step = "reconfiguring Kea"
                status["kea"] = (await client.reconfigure_kea()).get("status")
            for o in hosts:
                step = f"deleting host override {o['uuid']}"
                _deleted(await client.del_host_override(o["uuid"]), "host override")
                removed.append(f"host override {o['uuid']}")
                changed.add("unbound")
            if hosts:
                step = "reconfiguring Unbound"
                status["unbound"] = (await client.reconfigure_unbound()).get("status")
        except (ToolError, httpx.HTTPError) as e:
            pending = sorted(changed - status.keys())
            raise ToolError(
                f"unpin of {fqdn} stopped while {step}: {e}. "
                f"Already removed: {', '.join(removed) or 'nothing confirmed'}. "
                f"Removed but not applied (reconfigure in OPNsense): "
                f"{', '.join(pending) or 'none'}."
            ) from e
        return _compact({"dry_run": False, **plan, "removed": removed, **status})
