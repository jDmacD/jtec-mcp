"""audiobookshelf_* tools: name audiobooks the way Audible does.

- audiobookshelf_audible_search: Audible candidates (ASINs) for a title.
- audiobookshelf_import: an slskd download -> `<Author>/<Title>/` in the
  Audiobookshelf library (through FileBrowser), scanned and matched to an ASIN.
  Registered when FileBrowser and slskd are configured too.
- audiobookshelf_match: re-match a book already in the library.
- audiobookshelf_rescan: rescan one book's folder after files changed in it.

Options (`[services.audiobookshelf]`):

    region = "uk"                # default Audible marketplace; each tool takes `region`
    library = "Audiobooks"       # ABS library name (default: the first book library)
    books_source = "books"       # FileBrowser source and folder of that library
    books_dir = "/audiobooks"
    slskd_source = "slskd"       # FileBrowser source and folder of slskd's downloads
    slskd_dir = "/downloads"
"""

from __future__ import annotations

import asyncio
import time
from pathlib import PurePosixPath

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.audiobookshelf import naming
from jtec_mcp.audiobookshelf.client import AudiobookshelfClient
from jtec_mcp.errors import ToolError
from jtec_mcp.filebrowser.client import FilebrowserClient
from jtec_mcp.slskd.client import SlskdClient
from jtec_mcp.slskd.tools import _compact

READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
WRITE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)
SCAN_WAIT_S = 180


def _summary(item: dict) -> dict:
    """An ABS library item's naming-relevant metadata."""
    media = item.get("media") or {}
    meta = media.get("metadata") or {}
    series = meta.get("series")
    if isinstance(series, list):
        series = [
            f"{s.get('name')} #{s['sequence']}" if s.get("sequence") else s.get("name")
            for s in series
        ]
    else:
        series = meta.get("seriesName") or None
    narrators = meta.get("narrators")
    out = {
        "id": item.get("id"),
        "title": meta.get("title"),
        "subtitle": meta.get("subtitle") or None,
        "author": meta.get("authorName")
        or ", ".join(a.get("name", "") for a in meta.get("authors") or [])
        or None,
        "narrator": ", ".join(narrators)
        if isinstance(narrators, list)
        else meta.get("narratorName"),
        "series": series or None,
        "asin": meta.get("asin"),
        "hours": round(media["duration"] / 3600, 1) if media.get("duration") else None,
        "path": item.get("relPath"),
    }
    return {k: v for k, v in out.items() if v}


async def _find_item(abs_: AudiobookshelfClient, library_id: str, query: str) -> dict:
    items = await abs_.items(library_id)
    exact = [i for i in items if i.get("id") == query]
    if exact:
        return exact[0]
    q = query.casefold()
    hits = [
        i
        for i in items
        if q in ((i.get("media") or {}).get("metadata") or {}).get("title", "").casefold()
    ]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ToolError(f"no book in the library matches {query!r}")
    raise ToolError(
        "several books match; pass an id: "
        + _compact(
            [
                {
                    "id": i["id"],
                    "title": i["media"]["metadata"].get("title"),
                    "path": i.get("relPath"),
                }
                for i in hits
            ]
        )
    )


async def _library(abs_: AudiobookshelfClient) -> dict:
    wanted = abs_.options.get("library")
    books = [lib for lib in await abs_.libraries() if lib.get("mediaType") == "book"]
    for lib in books:
        if wanted is None or lib.get("name") == wanted:
            return lib
    raise ToolError(f"no Audiobookshelf book library named {wanted!r}")


async def _finish(
    abs_: AudiobookshelfClient,
    item_id: str,
    asin: str,
    keep_subtitle: bool,
    region: str | None = None,
) -> tuple[dict, list[str]]:
    """Match an item to the ASIN, then blank a series-position subtitle."""
    notes: list[str] = []
    result = await abs_.match(item_id, asin, region)
    if result.get("warning"):
        raise ToolError(f"Audiobookshelf match: {result['warning']}")
    item = result.get("libraryItem") or await abs_.item(item_id)
    meta = (item.get("media") or {}).get("metadata") or {}
    if not keep_subtitle and naming.series_position_subtitle(
        meta.get("subtitle"), meta.get("series")
    ):
        notes.append(f"subtitle {meta['subtitle']!r} blanked (series position)")
        item = (await abs_.update_metadata(item_id, {"subtitle": None})).get(
            "libraryItem"
        ) or await abs_.item(item_id)
    return item, notes


def register(
    server: MCPServer,
    abs_: AudiobookshelfClient,
    fb: FilebrowserClient | None = None,
    slskd: SlskdClient | None = None,
) -> None:
    @server.tool(annotations=READ, structured_output=False)
    async def audiobookshelf_audible_search(
        title: str, author: str = "", language: str = "English", region: str = ""
    ) -> str:
        """Audible candidates for a book, for picking the ASIN that
        audiobookshelf_import and audiobookshelf_match name the book after.

        Searched through Audiobookshelf in its configured marketplace, by title
        and (optionally) author; an ASIN can't be searched here. Each result has
        asin, title, subtitle, author, narrator, series, minutes (runtime),
        year, language and abridged. `language` keeps only that language
        ("" for all). Compare `minutes` with the download's runtime and pick
        the narration you have. `region` picks the Audible marketplace (us, uk, de, ...; default: the
        configured one). Some books are in one store only, e.g. Recorded Books
        titles in the US store. Nothing found: try region="us"."""
        raw = await abs_.search_audible(title, author, region or None)
        out = [naming.candidate(r) for r in raw]
        if language:
            out = [c for c in out if (c.get("language") or "").casefold() == language.casefold()]
        return _compact(out)

    @server.tool(annotations=WRITE, structured_output=False)
    async def audiobookshelf_match(
        book: str,
        asin: str,
        keep_subtitle: bool = False,
        dry_run: bool = True,
        region: str = "",
    ) -> str:
        """Re-match a book already in the Audiobookshelf library to an Audible
        ASIN, so its title, author, narrator, series, description and cover
        follow Audible. `book` is an item id or part of its title.

        A subtitle that only names the series position ("The Expanse, Book 8")
        is then blanked, since Music Assistant shows "<title> | <subtitle>";
        `keep_subtitle` keeps it. Dry run (default) shows the current metadata.
        Folders with a metadata.json (written by Chaptarr) are flagged: that
        file outranks the match when ABS rescans the folder. `region` picks the Audible marketplace (us, uk, de, ...; default: the
        configured one). Some books are in one store only, e.g. Recorded Books
        titles in the US store."""
        lib = await _library(abs_)
        found = await _find_item(abs_, lib["id"], book)
        item = await abs_.item(found["id"])
        notes = []
        if any(
            (f.get("metadata") or {}).get("filename") == "metadata.json"
            for f in item.get("libraryFiles") or []
        ):
            notes.append("folder has a metadata.json, which wins over this match on a rescan")
        if dry_run:
            return _compact(
                {"dry_run": True, "current": _summary(item), "asin": asin, "notes": notes or None}
            )
        item, more = await _finish(abs_, item["id"], asin, keep_subtitle, region or None)
        return _compact({"matched": _summary(item), "notes": (notes + more) or None})

    @server.tool(annotations=WRITE, structured_output=False)
    async def audiobookshelf_rescan(book: str) -> str:
        """Rescan one book's folder, e.g. after files_copy added a missing
        chapter: Audiobookshelf may not notice files written from elsewhere.
        `book` is an item id or part of its title. Returns ABS's result
        (UPDATED, UPTODATE, ...) and the book's runtime and file count
        before and after; the Audible match is kept."""
        lib = await _library(abs_)
        found = await _find_item(abs_, lib["id"], book)
        before = await abs_.item(found["id"])
        result = await abs_.scan_item(found["id"])
        after = await abs_.item(found["id"])

        def stats(i: dict) -> dict:
            media = i.get("media") or {}
            return {
                "hours": round((media.get("duration") or 0) / 3600, 2),
                "audio_files": len(media.get("audioFiles") or []),
            }

        return _compact(
            {
                "book": _summary(after),
                "result": result,
                "before": stats(before),
                "after": stats(after),
            }
        )

    if fb is None or slskd is None:
        return

    books_source = abs_.options.get("books_source", "books")
    books_dir = abs_.options.get("books_dir", "/audiobooks")
    slskd_source = abs_.options.get("slskd_source", "slskd")
    slskd_dir = abs_.options.get("slskd_dir", "/downloads")

    async def list_files(source: str, path: str, depth: int = 1) -> list[dict]:
        """Files under a folder, with paths relative to it (one level of
        subfolders, for disc folders)."""
        info = await fb.resource(source, path)
        if info is None:
            raise ToolError(f"{source}:{path} doesn't exist")
        out = [{"name": f["name"], "size": f.get("size")} for f in info.get("files") or []]
        if depth:
            for d in info.get("folders") or []:
                sub = await list_files(source, f"{path}/{d['name']}", depth - 1)
                out += [{**f, "name": f"{d['name']}/{f['name']}"} for f in sub]
        return out

    @server.tool(annotations=WRITE, structured_output=False)
    async def audiobookshelf_import(
        slskd_folder: str,
        asin: str,
        title: str,
        author: str = "",
        include: str = "",
        keep_subtitle: bool = False,
        delete_source: bool | None = None,
        dry_run: bool = True,
        region: str = "",
    ) -> str:
        """Put a finished slskd audiobook download into the Audiobookshelf
        library, named the way Audible names it.

        `slskd_folder` is the folder under slskd's downloads (`local_folder` in
        slskd_downloads; wait for every file to finish first). `asin` comes
        from audiobookshelf_audible_search, and `title`/`author` must find it
        again there (the search can't look up an ASIN directly), in the same
        `region` (Audible marketplace; default: the configured one).

        Steps: copy the audio files and cover images (not ebooks, cue sheets
        etc.) through FileBrowser to `<books_dir>/<Author>/<Title>/` (Audible's
        first author and title; an existing author folder spelt differently,
        e.g. "James S.A. Corey", is reused); scan the library; match the new
        item to the ASIN (title, author, narrator, series, cover); blank a
        subtitle that only names the series position unless `keep_subtitle`;
        compare the runtime with Audible's (warns past 3%); then, if
        `delete_source` and there was no warning, delete the slskd folder.
        Dry run (default) shows the destination and the files.

        One folder holding several books (a whole series): import each book
        with `include`, a case-insensitive substring or glob (`*`, `?`, `[`)
        matched against each file's path inside the folder, e.g.
        "Mostly Harmless" or "*Book 05*". Check the dry run's file count and
        runtime. With `include`, `delete_source` defaults to false so the
        other books stay; pass `delete_source=true` on the last one to remove
        the whole folder. Without `include` it defaults to true."""
        cands = [
            c
            for c in await abs_.search_audible(title, author, region or None)
            if (c.get("asin") or "").upper() == asin.upper()
        ]
        if not cands:
            raise ToolError(
                f"ASIN {asin} isn't among Audible's results for {title!r}; check with audiobookshelf_audible_search"
            )
        cand = cands[0]

        src = f"{slskd_dir.rstrip('/')}/{slskd_folder.strip('/')}"
        files = await list_files(slskd_source, src)
        keep, skipped, excluded = naming.pick_files(files, include or None)
        if not naming.has_audio(keep):
            what = f" matching {include!r}" if include else ""
            raise ToolError(f"no audio files{what} in {slskd_source}:{src}")
        if delete_source is None:
            delete_source = not include

        top = await fb.resource(books_source, books_dir)
        if top is None:
            raise ToolError(f"{books_source}:{books_dir} doesn't exist")
        author_dir = naming.author_folder(
            naming.primary_author(cand["author"]), [d["name"] for d in top.get("folders") or []]
        )
        title_dir = naming.safe_name(cand["title"])
        rel = f"{author_dir}/{title_dir}"
        dest = f"{books_dir.rstrip('/')}/{rel}"
        existing = await fb.resource(books_source, dest)
        if existing and naming.has_audio(existing.get("files") or []):
            raise ToolError(
                f"{books_source}:{dest} already holds audio; is this book already imported?"
            )

        plan = {
            "audible": naming.candidate(cand),
            "from": f"{slskd_source}:{src}",
            "to": f"{books_source}:{dest}",
            "files": len(keep),
            "mb": round(sum(f.get("size") or 0 for f in keep) / 1e6),
            "skipped": skipped or None,
            "excluded_by_include": excluded or None,
            "audible_hours": round(cand["duration"] / 60, 1) if cand.get("duration") else None,
            "delete_source": delete_source,
        }
        if dry_run:
            return _compact({"dry_run": True, **plan})

        for d in sorted({str(PurePosixPath(f["name"]).parent) for f in keep}):
            await fb.mkdir(dest if d == "." else f"{dest}/{d}", books_source)
        results = await fb.copy(
            [
                (slskd_source, f"{src}/{f['name']}", books_source, f"{dest}/{f['name']}")
                for f in keep
            ]
        )
        failed = [r for r in results if r.get("message") or r.get("error")]
        if failed:
            raise ToolError(f"copy failed for {len(failed)} file(s): {_compact(failed[:5])}")
        copied = {f["name"]: f.get("size") for f in await list_files(books_source, dest)}
        missing = [f["name"] for f in keep if copied.get(f["name"]) != f.get("size")]
        if missing:
            raise ToolError(f"copied files missing or a different size: {missing[:10]}")

        lib = await _library(abs_)
        await abs_.scan_library(lib["id"])
        item = None
        deadline = time.monotonic() + SCAN_WAIT_S
        while item is None and time.monotonic() < deadline:
            await asyncio.sleep(5)
            item = next((i for i in await abs_.items(lib["id"]) if i.get("relPath") == rel), None)
        if item is None:
            raise ToolError(
                f"files copied to {dest}, but Audiobookshelf hasn't listed {rel!r} after {SCAN_WAIT_S}s; match it later with audiobookshelf_match"
            )

        item, notes = await _finish(abs_, item["id"], cand["asin"], keep_subtitle, region or None)
        warning = naming.duration_warning(
            (item.get("media") or {}).get("duration"), cand.get("duration")
        )
        deleted: bool | str = False
        if delete_source and not warning:
            # The import is done; a failed cleanup is reported, not raised.
            # slskd answers 403 unless `remote_file_management` is enabled.
            try:
                await slskd.delete_download_directory(slskd_folder.strip("/"))
                deleted = True
            except ToolError as e:
                deleted = f"not deleted: {e}"
        return _compact(
            {
                "imported": _summary(item),
                "to": plan["to"],
                "files": plan["files"],
                "skipped": plan["skipped"],
                "notes": notes or None,
                "warning": warning,
                "source_deleted": deleted,
            }
        )
