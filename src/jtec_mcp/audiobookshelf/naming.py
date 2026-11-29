"""Pure helpers for audiobookshelf_import: Audible candidates, folder names,
which downloaded files to bring along, and the checks made after a match."""

from __future__ import annotations

import fnmatch
import re
from pathlib import PurePosixPath

AUDIO = {".mp3", ".m4a", ".m4b", ".flac", ".ogg", ".opus", ".aac", ".wma"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
# Runtime differences above this share of Audible's runtime are reported:
# usually an abridged copy, another narration, or missing files.
DURATION_TOLERANCE = 0.03


def candidate(raw: dict) -> dict:
    """An Audible search result as the agent needs it to choose an ASIN."""
    series = [
        f"{s.get('series')} #{s['sequence']}" if s.get("sequence") else s.get("series")
        for s in raw.get("series") or []
    ]
    out = {
        "asin": raw.get("asin"),
        "title": raw.get("title"),
        "subtitle": raw.get("subtitle") or None,
        "author": raw.get("author"),
        "narrator": raw.get("narrator") or None,
        "series": series or None,
        "minutes": raw.get("duration"),
        "year": raw.get("publishedYear"),
        "language": raw.get("language"),
        "abridged": raw.get("abridged") or None,
        "publisher": raw.get("publisher"),
    }
    return {k: v for k, v in out.items() if v is not None}


def safe_name(name: str) -> str:
    """A folder name from a title or author: no path separators or characters
    that are awkward on Windows/SMB shares, no trailing dots or spaces."""
    name = name.replace("/", "-").replace("\\", "-").replace(":", " -")
    name = re.sub(r'[<>"|?*\x00-\x1f]', "", name)
    # Trailing dots and spaces: "And Another Thing ..." -> "And Another Thing".
    name = re.sub(r"[\s.]+$", "", re.sub(r"\s+", " ", name).strip())
    return name or "Unknown"


def _fold(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def author_folder(author: str, existing: list[str]) -> str:
    """The author's folder: an existing one that differs only in spacing or
    punctuation ("James S.A. Corey" for "James S. A. Corey") is reused, so an
    author's books stay together; otherwise the Audible spelling."""
    want = _fold(author)
    for name in existing:
        if _fold(name) == want:
            return name
    return safe_name(author)


def primary_author(author: str) -> str:
    """Audible joins several authors with ", "; the folder takes the first."""
    return author.split(",")[0].strip() or author


def included(name: str, include: str | None) -> bool:
    """Whether a file's path (relative to the download folder) is wanted:
    a glob when `include` has * ? or [, otherwise a substring; both ignore
    case. No `include` wants everything."""
    if not include:
        return True
    name, pattern = name.casefold(), include.casefold()
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatchcase(name, pattern)
    return pattern in name


def pick_files(files: list[dict], include: str | None = None) -> tuple[list[dict], list[str], int]:
    """Files to copy (audio and cover images matching `include`), the names
    of other files left behind, and how many files `include` left out."""
    keep, skipped, excluded = [], [], 0
    for f in files:
        if not included(f["name"], include):
            excluded += 1
            continue
        ext = PurePosixPath(f["name"]).suffix.lower()
        (keep if ext in AUDIO | IMAGES else skipped).append(f)
    return keep, [f["name"] for f in skipped], excluded


def has_audio(files: list[dict]) -> bool:
    return any(PurePosixPath(f["name"]).suffix.lower() in AUDIO for f in files)


def series_position_subtitle(subtitle: str | None, series: list[dict] | None) -> bool:
    """True when the subtitle only names one of the book's series and its
    position ("The Expanse, Book 8" on The Expanse #8). Music Assistant shows
    "<title> | <subtitle>", so such subtitles make series look inconsistent.
    `series` items have `name` and `sequence` (ABS item) or `series` and
    `sequence` (Audible search result)."""
    if not subtitle:
        return False
    lowered = subtitle.casefold()
    for s in series or []:
        name = s.get("name") or s.get("series") or ""
        seq = str(s.get("sequence") or "").strip()
        if not name or not seq:
            continue
        name = re.sub(r"\(.*?\)", "", name).casefold().strip().removeprefix("the ").strip()
        if name and name in lowered and re.search(rf"(?<![\d.]){re.escape(seq)}(?![\d.])", lowered):
            return True
    return False


def duration_warning(item_seconds: float | None, audible_minutes: int | None) -> str | None:
    """A warning when the files' runtime is far from Audible's."""
    if not item_seconds or not audible_minutes:
        return None
    want = audible_minutes * 60
    off = abs(item_seconds - want) / want
    if off <= DURATION_TOLERANCE:
        return None
    return (
        f"runtime {item_seconds / 3600:.1f} h vs Audible {want / 3600:.1f} h "
        f"({off:.0%} off): abridged, another edition, or files missing?"
    )
