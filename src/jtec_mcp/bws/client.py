"""Bitwarden Secrets Manager through the `bws` CLI, value-blind.

Secrets are end-to-end encrypted, so there is no plain HTTP API to call; the
official clients are the `bws` CLI and the `bitwarden-sdk` package (a native
wheel under the Bitwarden SDK licence). This wraps `bws`, which the flake
already ships for secretspec.

Secret values never leave this module: listings drop them, and created
secrets are reported by id. Nothing `bws` prints on failure is passed on:
its errors can quote arguments, and so the value. The access token goes to
`bws` in its environment.

`bws secret create` (2.1.0) takes the value only as a positional argument,
with no stdin or file form, so it is visible in the local process list (e.g.
`ps`, `/proc/<pid>/cmdline`) while the command runs; acceptable on a
single-user host.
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
        # The global options go first: `args` may end in `--` and positionals.
        proc = await asyncio.create_subprocess_exec(
            bws,
            "--server-url",
            self._server_url,
            "--output",
            "json",
            "--color",
            "no",
            *args,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        if proc.returncode != 0:
            raise ToolError(
                f"bws {args[0]} {args[1]} failed with exit code {proc.returncode}. "
                "Its error output is withheld because it can quote secret values; "
                "check the access token, server URL and project_id."
            )
        return out.decode(errors="replace")

    async def _json(self, args: list[str]):
        out = await self._run(args)
        try:
            return json.loads(out)
        except ValueError:
            # `from None`: the decode error carries the whole output, values included.
            raise ToolError(f"bws {args[0]} {args[1]} returned output that isn't JSON") from None

    async def list_secrets(self) -> list[dict]:
        return [_blind(s) for s in await self._json(["secret", "list", self.project_id])]

    async def create(self, key: str, value: str, note: str | None) -> dict:
        args = ["secret", "create"]
        if note:
            args.append(f"--note={note}")
        # After `--`, a value such as a PEM key isn't parsed as an option.
        args += ["--", key, value, self.project_id]
        return _blind(await self._json(args))
