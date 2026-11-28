"""Bitwarden Secrets Manager through the `bws` CLI, value-blind.

Secrets are end-to-end encrypted, so there is no plain HTTP API to call; the
official clients are the `bws` CLI and the `bitwarden-sdk` package (a native
wheel under the Bitwarden SDK licence). This wraps `bws`, which the flake
already ships for secretspec.

Secret values never leave this module: listings drop them, and created
secrets are reported by id. The access token goes to `bws` in its
environment. `bws secret create` takes the value as an argument, so it is
briefly visible in the local process list; acceptable on a single-user host.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import ToolError

_KEEP = ("id", "key", "note", "projectId", "creationDate", "revisionDate")


def _blind(secret: dict) -> dict:
    """A secret without its value."""
    return {k: secret.get(k) for k in _KEEP}


class BwsClient:
    def __init__(self, service: ServiceConfig, api_key: str, runner=None):
        self.project_id = service.options.get("project_id")
        if not self.project_id:
            raise ValueError("services.bws needs project_id")
        self.input_dirs = [os.path.realpath(d) for d in service.options.get("input_dirs", [])]
        self._server_url = service.url
        self._token = api_key
        self._run = runner or self._exec

    async def _exec(self, args: list[str]) -> str:
        bws = shutil.which("bws")
        if not bws:
            raise ToolError("bws CLI not found on PATH")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "BWS_ACCESS_TOKEN": self._token,
        }
        proc = await asyncio.create_subprocess_exec(
            bws,
            *args,
            "--server-url",
            self._server_url,
            "--output",
            "json",
            "--color",
            "no",
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            # bws errors don't echo secret values; keep the first lines only
            msg = err.decode(errors="replace").strip().splitlines()[:3]
            raise ToolError(f"bws {args[0]} {args[1]} failed: {' '.join(msg)}")
        return out.decode()

    async def list_secrets(self) -> list[dict]:
        return [_blind(s) for s in json.loads(await self._run(["secret", "list", self.project_id]))]

    async def create(self, key: str, value: str, note: str | None) -> dict:
        args = ["secret", "create", key, value, self.project_id]
        if note:
            args += ["--note", note]
        return _blind(json.loads(await self._run(args)))
