"""Thin async client for Mealie's REST API (mealie-recipes/mealie, v3).
Mealie serves an OpenAPI spec at `/openapi.json`; the tools use only a few
endpoints, so they're written by hand here. (`aiomealie` exists but doesn't
cover the ingredient parser, foods or full recipe updates.)

Pitfalls (v3.x):
- Auth is a user's API token (Profile > API Tokens) as `Authorization: Bearer`.
  Recipes are created in that user's household.
- `POST /api/recipes/create/url` returns the new slug as a bare JSON string.
  Importing the same page twice makes `<slug>-1`; it doesn't refuse.
- Scraped ingredients arrive unparsed: the whole line is in `note`, quantity 0,
  no unit or food. Mealie's servings scaler then leaves them alone.
- `POST /api/parser/ingredients` (`strategy` nlp, brute or openai) returns a
  unit and food per line; an unmatched one has `id: null` and must exist
  before the recipe is saved.
- `PUT /api/recipes/<slug>` takes the whole recipe. Units and foods inside an
  ingredient need `name` as well as `id`, or it's a 422.
- There is no `cookTime`: the UI's "Cook Time" is `performTime`, and a
  `cookTime` key in a PUT is silently dropped.
- `POST /api/recipes/create/url` behind a proxy can outlive a short route
  timeout (it scrapes the page first): give it a long client timeout.
"""

from __future__ import annotations

import httpx

from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import check

S = "Mealie"


class MealieClient:
    def __init__(
        self,
        service: ServiceConfig,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.url = service.url.rstrip("/")
        self._http = httpx.AsyncClient(
            base_url=f"{self.url}/api",
            headers={"Authorization": f"Bearer {api_key}"},
            verify=service.verify_tls,
            timeout=90,
            transport=transport,
        )

    async def group_slug(self) -> str:
        """The token user's group slug, used in recipe page URLs (/g/<slug>/r/...)."""
        if not getattr(self, "_group", None):
            self._group = check(await self._http.get("/groups/self"), S).json().get("slug", "home")
        return self._group

    async def recipe(self, slug: str) -> dict:
        return check(await self._http.get(f"/recipes/{slug}"), S).json()

    async def search(self, query: str, per_page: int = 20) -> list[dict]:
        r = await self._http.get("/recipes", params={"search": query, "perPage": per_page})
        return check(r, S).json().get("items", [])

    async def test_scrape(self, url: str) -> dict:
        """Scrape a page without saving it."""
        r = await self._http.post("/recipes/test-scrape-url", json={"url": url})
        return check(r, S).json()

    async def create_from_url(self, url: str, include_tags: bool = False) -> str:
        r = await self._http.post(
            "/recipes/create/url", json={"url": url, "includeTags": include_tags}
        )
        return check(r, S).json()

    async def update(self, slug: str, recipe: dict) -> dict:
        return check(await self._http.put(f"/recipes/{slug}", json=recipe), S).json()

    async def parse(self, lines: list[str], strategy: str = "nlp") -> list[dict]:
        r = await self._http.post(
            "/parser/ingredients", json={"strategy": strategy, "ingredients": lines}
        )
        return check(r, S).json()

    async def foods(self, search: str) -> list[dict]:
        r = await self._http.get("/foods", params={"search": search, "perPage": 50})
        return check(r, S).json().get("items", [])

    async def create_food(self, name: str) -> dict:
        return check(await self._http.post("/foods", json={"name": name}), S).json()

    async def units(self, search: str) -> list[dict]:
        r = await self._http.get("/units", params={"search": search, "perPage": 50})
        return check(r, S).json().get("items", [])

    async def create_unit(self, name: str) -> dict:
        return check(await self._http.post("/units", json={"name": name}), S).json()
