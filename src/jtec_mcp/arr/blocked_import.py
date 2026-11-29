"""Pure: decide whether an import-blocked download can be imported against
the movie its grab history names.

Radarr and Whisparr block imports they can't match on their own, e.g.
"Found matching movie via grab history, but release was matched to movie
by ID. Manual Import required." or "Unable to parse download". The grab
history still records which movie the download was grabbed for, so a
manual import against that movie is what a person would do in the UI.
"""

from __future__ import annotations

MIN_VIDEO_BYTES = 100 * 1024 * 1024  # smaller files are samples and extras
# The manual-import preview reports "Unknown Movie" even when it is given
# the movie id, so it says nothing about whether the import is safe.
BENIGN_REJECTIONS = frozenset({"Unknown Movie"})


def is_blocked(record: dict) -> bool:
    """A completed download the app won't import by itself."""
    return record.get("trackedDownloadState") == "importBlocked" and record.get("status") in (
        "completed",
        None,
    )


def grabbed_movie_ids(history: list[dict]) -> set[int]:
    return {h["movieId"] for h in history if h.get("eventType") == "grabbed" and h.get("movieId")}


def plan(history: list[dict], preview: list[dict] | None) -> dict:
    """What to do with one blocked download.

    Returns {"action": "import", "movie_id", "file"} or
    {"action": "skip", "reason"}. `preview` is the manual-import preview for
    the download and the movie (None when there is no single movie to ask
    about).
    """
    movies = grabbed_movie_ids(history)
    if len(movies) != 1:
        return {"action": "skip", "reason": f"grab history names {len(movies)} movies"}
    movie_id = next(iter(movies))
    videos = [f for f in preview or [] if (f.get("size") or 0) >= MIN_VIDEO_BYTES]
    if len(videos) != 1:
        return {"action": "skip", "reason": f"{len(videos)} video files in the download"}
    f = videos[0]
    reasons = sorted({r.get("reason") for r in f.get("rejections") or []} - BENIGN_REJECTIONS)
    if reasons:
        return {"action": "skip", "reason": "; ".join(reasons)}
    return {"action": "import", "movie_id": movie_id, "file": f}


def import_file(f: dict, movie_id: int, download_id: str) -> dict:
    """The file entry of a ManualImport command."""
    return {
        "path": f["path"],
        "movieId": movie_id,
        "quality": f.get("quality"),
        "languages": f.get("languages") or [],
        "releaseGroup": f.get("releaseGroup"),
        "downloadId": download_id,
        "indexerFlags": 0,
    }
