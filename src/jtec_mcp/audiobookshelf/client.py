"""Thin async client for Audiobookshelf's REST API (advplyr/audiobookshelf).
There's no maintained Python client covering scans and matches; these are the
few endpoints the tools use, from the server's controllers.

Pitfalls (v2.38):
- Auth is an API key (Settings > API Keys) as `Authorization: Bearer`. Scans
  and matches need a user with update rights; library scans need an admin.
- `GET /api/search/books` (provider `audible.<region>`) searches by title and
  author only: an ASIN there finds nothing. Match (`POST /api/items/<id>/match`)
  does take `asin` and looks it up directly.
- A match returns `{updated, libraryItem}`, or `{warning}` when the provider
  found nothing. `overrideDetails` replaces existing title/author/series etc.
- In `metadata.json` next to the files, null or missing keys are ignored but an
  empty string overrides, and that file outranks everything else on a rescan.
- `duration` in search results is minutes; an item's `media.duration` is seconds.
- Providers: `audible` is the US store (audible.com), the rest `audible.<cc>`
  (uk, ca, au, fr, de, jp, it, in, es). Some titles exist only in one store:
  Recorded Books audiobooks are often US-only, and the UK search doesn't
  find them.
"""

from __future__ import annotations

import httpx

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import check


class AudiobookshelfClient:
    def __init__(
        self,
        service: ServiceConfig,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        opts = service.options
        self.options = opts
        # Audible marketplace for searches and matches.
        self.region = opts.get("region", "uk")
        self._http = httpx.AsyncClient(
            base_url=f"{service.url}/api",
            headers={"Authorization": f"Bearer {api_key}"},
            verify=service.verify_tls,
            # Audible lookups go out to the internet from ABS.
            timeout=60,
            transport=transport,
        )

    @property
    def provider(self) -> str:
        return self.provider_for(None)

    def provider_for(self, region: str | None) -> str:
        """ABS provider for an Audible marketplace (default: the configured one)."""
        r = (region or self.region or "").strip().lower()
        return "audible" if r in ("", "us", "com") else f"audible.{r}"

    async def libraries(self) -> list[dict]:
        r = await self._http.get("/libraries")
        return check(r, "Audiobookshelf").json().get("libraries", [])

    async def items(self, library_id: str) -> list[dict]:
        """Every item in a library (minified)."""
        out: list[dict] = []
        page = 0
        while True:
            r = await self._http.get(
                f"/libraries/{library_id}/items", params={"limit": 200, "page": page}
            )
            body = check(r, "Audiobookshelf").json()
            out.extend(body.get("results", []))
            page += 1
            if page * 200 >= body.get("total", 0):
                return out

    async def item(self, item_id: str) -> dict:
        r = await self._http.get(f"/items/{item_id}", params={"expanded": 1})
        return check(r, "Audiobookshelf").json()

    async def scan_library(self, library_id: str) -> None:
        check(await self._http.post(f"/libraries/{library_id}/scan"), "Audiobookshelf")

    async def scan_item(self, item_id: str) -> str:
        """Rescan one item's folder; returns ABS's result (UPDATED, UPTODATE,
        REMOVED, ...)."""
        r = await self._http.post(f"/items/{item_id}/scan")
        body = check(r, "Audiobookshelf").json() if r.content else {}
        return (body or {}).get("result") or "?"

    async def search_audible(
        self, title: str, author: str = "", region: str | None = None
    ) -> list[dict]:
        params = {"provider": self.provider_for(region), "title": title}
        if author:
            params["author"] = author
        r = await self._http.get("/search/books", params=params)
        return check(r, "Audiobookshelf").json() or []

    async def match(self, item_id: str, asin: str, region: str | None = None) -> dict:
        body = {
            "provider": self.provider_for(region),
            "asin": asin,
            "overrideDetails": True,
            "overrideCover": True,
        }
        r = await self._http.post(f"/items/{item_id}/match", json=body)
        return check(r, "Audiobookshelf").json()

    async def update_metadata(self, item_id: str, metadata: dict) -> dict:
        r = await self._http.patch(f"/items/{item_id}/media", json={"metadata": metadata})
        return check(r, "Audiobookshelf").json()
