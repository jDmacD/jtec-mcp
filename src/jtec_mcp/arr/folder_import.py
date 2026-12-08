"""Pure: plan a manual import of a folder (a season pack, a film folder)
against one Sonarr series or Radarr movie, and build the add-item body.

The manual-import preview (`GET /manualimport?folder=`) matches each file on
its own. Passing `seriesId` returns nothing, so the preview is filtered to
the wanted item here. Files that matched another item or no episode are
"unmatched" and block the import: a person should look. "Not an upgrade"
style rejections are reported; they block the import unless the caller
overrides them (replacing mixed releases with one pack is often the point).
"""

from __future__ import annotations

VIDEO_EXT = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".wmv", ".mov")
# Rejections that only say the item isn't identified by name; the caller's
# item id settles that.
BENIGN = frozenset({"Unknown Movie", "Unknown Series"})


def _name(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def plan(app: str, item_id: int, preview: list[dict], override_rejections: bool) -> dict:
    """Rows for every video file, and the ManualImport `files` to send.

    Returns {"rows", "files", "unmatched", "rejected"}; `files` is empty
    when anything is unmatched, or rejected without `override_rejections`.
    """
    rows, files, unmatched, rejected = [], [], 0, 0
    for it in preview:
        path = it.get("path") or ""
        if not path.lower().endswith(VIDEO_EXT):
            continue
        reasons = sorted({r.get("reason") for r in it.get("rejections") or []} - BENIGN - {None})
        row = {
            "file": _name(path),
            "quality": ((it.get("quality") or {}).get("quality") or {}).get("name"),
            "languages": [lang.get("name") for lang in it.get("languages") or []],
        }
        if app == "sonarr":
            eps = it.get("episodes") or []
            matched = (it.get("series") or {}).get("id") == item_id and eps
            row["episodes"] = [f"S{e['seasonNumber']:02d}E{e['episodeNumber']:02d}" for e in eps]
            entry = {
                "seriesId": item_id,
                "episodeIds": [e["id"] for e in eps],
                "releaseType": "seasonPack",
            }
        else:
            mid = (it.get("movie") or {}).get("id")
            # A preview without a movie still imports cleanly when given the id.
            matched = mid in (None, item_id)
            entry = {"movieId": item_id}
        if not matched:
            row["unmatched"] = True
            unmatched += 1
        if reasons:
            row["rejections"] = reasons
            rejected += 1
        rows.append(row)
        if matched:
            files.append(
                {
                    "path": path,
                    "folderName": it.get("folderName"),
                    "quality": it.get("quality"),
                    # Unparsed names come back with no language; the packs
                    # this is for are chosen as English.
                    "languages": it.get("languages") or [{"id": 1, "name": "English"}],
                    "releaseGroup": it.get("releaseGroup"),
                    "indexerFlags": 0,
                    "downloadId": None,
                    **entry,
                }
            )
    if unmatched or (rejected and not override_rejections):
        files = []
    return {"rows": rows, "files": files, "unmatched": unmatched, "rejected": rejected}


def add_body(
    app: str, found: dict, root_folder: str, profile_id: int, monitored: bool, search: bool
) -> dict:
    """The POST body adding a looked-up series or movie."""
    body = dict(found, qualityProfileId=profile_id, rootFolderPath=root_folder, monitored=monitored)
    if app == "sonarr":
        body["seasonFolder"] = True
        body["monitorNewItems"] = "all" if monitored else "none"
        body["seasons"] = [dict(s, monitored=monitored) for s in found.get("seasons") or []]
        body["addOptions"] = {
            "monitor": "all" if monitored else "none",
            "searchForMissingEpisodes": search,
            "searchForCutoffUnmetEpisodes": False,
        }
    else:
        body["addOptions"] = {
            "monitor": "movieOnly" if monitored else "none",
            "searchForMovie": search,
        }
    return body
