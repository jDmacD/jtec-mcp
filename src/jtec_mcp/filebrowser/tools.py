"""files_* tools: browse, search, copy between and drop files into
FileBrowser Quantum's sources. What the agent may see and write is whatever the API token's user
may; files_sources says which sources accept uploads."""

from __future__ import annotations

import time
from pathlib import Path, PurePosixPath
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.errors import ToolError
from jtec_mcp.filebrowser.client import FilebrowserClient, norm
from jtec_mcp.slskd.tools import _compact

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)


def _entry(item: dict, *, source: str | None = None, path: str | None = None) -> dict:
    out = {
        "source": source,
        "path": path,
        "name": None if path else item.get("name"),
        "type": "dir" if item.get("type") == "directory" else item.get("type"),
        "size": item.get("size"),
        "modified": (item.get("modified") or "")[:19] or None,
    }
    return {k: v for k, v in out.items() if v is not None}


def search_results(raw: list[dict], kind: str) -> list[dict]:
    """Search hits as {source, path, type, size, modified}, folders first."""
    out = []
    for hit in raw:
        p = hit.get("path") or ""
        is_dir = p.endswith("/") or hit.get("type") == "directory"
        if (kind == "files" and is_dir) or (kind == "dirs" and not is_dir):
            continue
        out.append(
            _entry(
                {**hit, "type": "directory" if is_dir else hit.get("type")},
                source=hit.get("source"),
                path=norm(p) + ("/" if is_dir else ""),
            )
        )
    out.sort(key=lambda e: (e["type"] != "dir", e.get("source", ""), e["path"].lower()))
    return out


def register(server: MCPServer, fb: FilebrowserClient) -> None:
    async def source_names() -> list[str]:
        return sorted(await fb.sources())

    @server.tool(annotations=READ, structured_output=False)
    async def files_sources() -> str:
        """FileBrowser's sources (top-level folders of the file store): each
        one's index status, folder and file counts, bytes used, and whether
        it accepts uploads (files_upload). Use the names as `source` in the
        other files_* tools."""
        out = []
        for name, s in sorted((await fb.sources()).items()):
            out.append(
                {
                    "name": name,
                    "status": s.get("status"),
                    "writable": not s.get("readOnly", False),
                    "dirs": s.get("numDirs"),
                    "files": s.get("numFiles"),
                    "bytes": s.get("used"),
                }
            )
        return _compact(out)

    @server.tool(annotations=READ, structured_output=False)
    async def files_search(
        query: str,
        sources: list[str] | None = None,
        kind: Literal["any", "files", "dirs"] = "any",
        newer_than_days: float | None = None,
        wildcard: bool = False,
        limit: int = 50,
    ) -> str:
        """Search file and folder names across FileBrowser's index.

        `query` matches names (case-insensitive, words anywhere); with
        `wildcard=true` it's a glob on the name instead, e.g. "*.epub".
        `sources` limits the search (default: all); `kind` keeps only files
        or only folders; `newer_than_days` keeps things modified recently.
        Results are folders first, then by source and path; paths are
        relative to the source (pass them to files_list). The index is
        rebuilt on a schedule, so files added in the last few minutes may be
        missing; files_list reads the disk directly.
        """
        if not query.strip():
            raise ToolError("query is empty")
        names = sources or await source_names()
        newer = int(time.time() - newer_than_days * 86400) if newer_than_days else None
        limit = max(1, min(limit, 500))
        raw = await fb.search(query, names, limit, newer, wildcard)
        results = search_results(raw, kind)
        return _compact(
            {"count": len(results), "maybe_truncated": len(raw) >= limit, "results": results}
        )

    @server.tool(annotations=READ, structured_output=False)
    async def files_list(
        source: str, path: str = "/", limit: int = 200, checksum: bool = False
    ) -> str:
        """List a folder in a FileBrowser source, or show one file.

        A folder gives its subfolders then its files, each with size (bytes)
        and modified time, up to `limit` entries. A file gives its size, type
        and modified time, plus its SHA-256 with `checksum=true` (slow for
        large files). Reads the disk, so it's current even when the search
        index isn't.
        """
        info = await fb.resource(source, path, checksum=checksum)
        if info is None:
            raise ToolError(f"{source}:{norm(path)} doesn't exist")
        if info.get("type") != "directory":
            out = _entry(info, source=source, path=norm(path))
            if sha := (info.get("checksums") or {}).get("sha256"):
                out["sha256"] = sha
            return _compact(out)
        dirs = sorted(info.get("folders") or [], key=lambda d: d.get("name", "").lower())
        files = sorted(info.get("files") or [], key=lambda f: f.get("name", "").lower())
        entries = [_entry(d) for d in dirs] + [_entry(f) for f in files]
        return _compact(
            {
                "source": source,
                "path": norm(path),
                "bytes": info.get("size"),
                "dirs": len(dirs),
                "files": len(files),
                "entries": entries[: max(1, limit)],
                "truncated": len(entries) > limit,
            }
        )

    @server.tool(annotations=WRITE, structured_output=False)
    async def files_upload(file: str, source: str, folder: str = "/", name: str = "") -> str:
        """Upload a local file from this host into a FileBrowser source.

        Puts `file` (a local path) at `folder`/`name` in `source` (`name`
        defaults to the file's own name); missing folders are created. Never
        overwrites: if the same file (by SHA-256) is already there it's left
        alone, and a different file with that name is an error. Only sources
        files_sources lists as writable accept uploads, and even there the
        token's user may be limited to some folders. For books meant for
        Chaptarr, use chaptarr_import_file instead.
        """
        local = Path(file).expanduser()
        if not local.is_file():
            raise ToolError(f"{local} is not a file on this host")
        dest = str(PurePosixPath(norm(folder)) / (name or local.name))
        result = await fb.put(local, dest, source)
        return _compact(
            {"source": source, "path": dest, "bytes": local.stat().st_size, "upload": result}
        )

    @server.tool(annotations=WRITE, structured_output=False)
    async def files_copy(
        from_source: str, from_path: str, to_source: str, to_folder: str, name: str = ""
    ) -> str:
        """Copy a file or folder from one FileBrowser source to another (or
        within one), e.g. a single file out of a finished torrent
        (`qbittorrent`) into a library (`books`).

        Puts it at `to_folder`/`name` in `to_source` (`name` defaults to its
        own name); missing folders are created. Never overwrites: a file of
        the same size already there is left alone (reported as
        `already_there`), anything else there is an error. A copied file's
        size is checked afterwards. The source may be read-only; the
        destination must be writable (files_sources). Libraries don't always
        notice files added this way: rescan the item afterwards (e.g.
        audiobookshelf_rescan).
        """
        src = norm(from_path)
        info = await fb.resource(from_source, src)
        if info is None:
            raise ToolError(f"{from_source}:{src} doesn't exist")
        is_dir = info.get("type") == "directory"
        dest = str(PurePosixPath(norm(to_folder)) / (name or PurePosixPath(src).name))
        there = await fb.resource(to_source, dest)
        if there is not None:
            same = (
                not is_dir
                and there.get("type") != "directory"
                and there.get("size") == info.get("size")
            )
            if same:
                return _compact(
                    {"to": f"{to_source}:{dest}", "bytes": info.get("size"), "already_there": True}
                )
            raise ToolError(f"{to_source}:{dest} already exists and differs; not overwriting")
        await fb.mkdir(norm(to_folder), to_source)
        results = await fb.copy([(from_source, src, to_source, dest)])
        failed = [r for r in results if r.get("message") or r.get("error")]
        if failed:
            raise ToolError(f"copy failed: {_compact(failed)}")
        copied = await fb.resource(to_source, dest)
        if copied is None:
            raise ToolError(f"FileBrowser reported success but {to_source}:{dest} is missing")
        if not is_dir and copied.get("size") != info.get("size"):
            raise ToolError(
                f"{to_source}:{dest} is {copied.get('size')} bytes, expected {info.get('size')}"
            )
        return _compact(
            {
                "from": f"{from_source}:{src}",
                "to": f"{to_source}:{dest}",
                "type": "dir" if is_dir else info.get("type"),
                "bytes": copied.get("size"),
            }
        )
