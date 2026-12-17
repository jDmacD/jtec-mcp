"""mealie_*: amounts in steps, food matching, URL import with structured
ingredients, duplicate refusal, and updates."""

import json

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from jtec_mcp import server as srv
from jtec_mcp.config import ServiceConfig
from jtec_mcp.errors import ToolError
from jtec_mcp.mealie import recipe as rx
from jtec_mcp.mealie import tools
from jtec_mcp.mealie.client import MealieClient

URL = "https://recipes.example.lan"
PAGE = "https://bread.example.lan/recipes/focaccia/"


@pytest.fixture
def anyio_backend():
    return "asyncio"


# --- pure helpers


def test_step_amounts_finds_weights_and_volumes_not_temperatures():
    steps = [
        "Measure 360g (1½ cups) warm water, sugar and flour.",
        "Mix 20 g warm water with the yeast.",
        "Pour about ¼ cup olive oil into a 12-inch skillet.",
        "Preheat the oven to 500°F/260°C and bake 15-18 minutes.",
        "Measure the dough-mix water.",
    ]
    assert rx.step_amounts(steps) == [
        {"step": 1, "amounts": ["360g", "1½ cups"]},
        {"step": 2, "amounts": ["20 g"]},
        {"step": 3, "amounts": ["¼ cup"]},
    ]


def test_pick_matches_name_plural_and_alias_exactly():
    foods = [
        {"id": "1", "name": "tonic water"},
        {"id": "2", "name": "water"},
        {"id": "3", "name": "egg", "pluralName": "eggs"},
        {"id": "4", "name": "coriander", "aliases": [{"name": "cilantro"}]},
    ]
    assert rx.pick("Water", foods)["id"] == "2"
    assert rx.pick("eggs", foods)["id"] == "3"
    assert rx.pick("cilantro", foods)["id"] == "4"
    assert rx.pick("instant yeast", foods) is None


def test_summary_flags_unparsed_ingredients():
    r = {
        "slug": "focaccia",
        "name": "Focaccia",
        "recipeServings": 8,
        "recipeIngredient": [{"note": "360 g water", "display": "360 g water"}],
        "recipeInstructions": [{"text": "Add 360g water."}],
    }
    out = rx.summary(r, URL)
    assert out["url"] == f"{URL}/g/home/r/focaccia"
    assert out["unparsed_ingredients"] == ["360 g water"]
    assert out["steps_with_amounts"] == [{"step": 1, "amounts": ["360g"]}]


# --- tools against a fake Mealie


class FakeMealie:
    def __init__(self, existing=None):
        self.recipes = dict(existing or {})
        self.foods = [{"id": "f-sugar", "name": "sugar"}]
        self.units = [{"id": "u-g", "name": "gram", "abbreviation": "g"}]
        self.puts = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        p, m = req.url.path, req.method
        body = json.loads(req.content) if req.content else None
        if p == "/api/groups/self":
            return httpx.Response(200, json={"slug": "home"})
        if p == "/api/recipes/test-scrape-url":
            return httpx.Response(200, json={"name": "Focaccia"})
        if p == "/api/recipes" and m == "GET":
            q = req.url.params["search"].lower()
            items = [r for r in self.recipes.values() if q in r["name"].lower()]
            return httpx.Response(200, json={"items": items})
        if p == "/api/recipes/create/url":
            slug = "focaccia" if "focaccia" not in self.recipes else "focaccia-1"
            self.recipes[slug] = {
                "slug": slug,
                "name": "Focaccia",
                "orgURL": body["url"],
                "recipeServings": 8,
                "recipeIngredient": [
                    {"note": "10 g sugar", "display": "10 g sugar", "quantity": 0},
                    {"note": "360 g water", "display": "360 g water", "quantity": 0},
                ],
                "recipeInstructions": [{"id": "s1", "text": "Measure 360g water and sugar."}],
                "notes": [],
            }
            return httpx.Response(201, json=slug)
        if p.startswith("/api/recipes/"):
            slug = p.rsplit("/", 1)[1]
            if slug not in self.recipes:
                return httpx.Response(404, json={"detail": "not found"})
            if m == "PUT":
                for i in body.get("recipeIngredient") or []:
                    for k in ("unit", "food"):
                        if i.get(k) and "name" not in i[k]:
                            return httpx.Response(422, json={"detail": "name required"})
                self.puts.append(body)
                for i in body.get("recipeIngredient") or []:
                    parts = [f"{i['quantity']:g}" if i["quantity"] else ""]
                    parts += [
                        (i.get("unit") or {}).get("name", ""),
                        (i.get("food") or {}).get("name", ""),
                        i["note"],
                    ]
                    i["display"] = " ".join(x for x in parts if x)
                self.recipes[slug] = body
            return httpx.Response(200, json=self.recipes[slug])
        if p == "/api/parser/ingredients":
            out = []
            for line in body["ingredients"]:
                qty, _unit, *food = line.split(" ")
                food = " ".join(food).split(",")[0]
                known = rx.pick(food, self.foods)
                out.append(
                    {
                        "ingredient": {
                            "quantity": float(qty),
                            "unit": {"id": "u-g", "name": "gram"},
                            "food": {"id": known and known["id"], "name": food},
                            "note": line.split(",", 1)[1].strip() if "," in line else "",
                        },
                        "confidence": {"average": 0.99 if known else 0.8},
                    }
                )
            return httpx.Response(200, json=out)
        if p == "/api/foods" and m == "GET":
            return httpx.Response(200, json={"items": self.foods})
        if p == "/api/foods" and m == "POST":
            f = {"id": f"f-{body['name']}", "name": body["name"]}
            self.foods.append(f)
            return httpx.Response(201, json=f)
        return httpx.Response(404, json={"detail": f"unhandled {m} {p}"})


def _tools(fake):
    client = MealieClient(
        ServiceConfig("mealie", URL, "MEALIE"), "k", httpx.MockTransport(fake.handler)
    )
    server = MCPServer("t")
    tools.register(server, client)
    return server


async def _call(server, name, **args):
    result = await server.call_tool(name, args)
    return json.loads(result.content[0].text)


@pytest.mark.anyio
async def test_import_structures_ingredients_and_creates_missing_foods():
    fake = FakeMealie()
    out = await _call(_tools(fake), "mealie_import_url", url=PAGE)
    assert out["slug"] == "focaccia"
    assert out["new_foods_and_units"] == ["food: water"]
    assert out["low_confidence"] == [{"line": "360 g water", "confidence": 0.8}]
    assert out["steps_with_amounts"] == [{"step": 1, "amounts": ["360g"]}]
    saved = fake.puts[-1]["recipeIngredient"]
    assert [i["food"]["id"] for i in saved] == ["f-sugar", "f-water"]
    assert saved[1]["originalText"] == "360 g water"


@pytest.mark.anyio
async def test_import_refuses_a_page_already_imported():
    fake = FakeMealie()
    server = _tools(fake)
    await _call(server, "mealie_import_url", url=PAGE)
    with pytest.raises(ToolError, match="already in Mealie as 'focaccia'"):
        await server.call_tool("mealie_import_url", {"url": PAGE})


@pytest.mark.anyio
async def test_update_dry_run_saves_and_creates_nothing():
    fake = FakeMealie()
    server = _tools(fake)
    await _call(server, "mealie_import_url", url=PAGE, structure_ingredients=False)
    out = await _call(
        server,
        "mealie_update_recipe",
        recipe=f"{URL}/g/home/r/focaccia",
        ingredients=["5 g instant yeast"],
        dry_run=True,
    )
    assert out["dry_run"] is True
    assert out["would_create"] == ["food: instant yeast"]
    assert fake.puts == [] and len(fake.foods) == 1


@pytest.mark.anyio
async def test_update_replaces_steps_keeping_ids_and_sets_fields():
    fake = FakeMealie()
    server = _tools(fake)
    await _call(server, "mealie_import_url", url=PAGE, structure_ingredients=False)
    out = await _call(
        server,
        "mealie_update_recipe",
        recipe="focaccia",
        steps=["Measure the water and sugar.", "Bake."],
        servings=6,
        cook_time="18 minutes",
        notes=[{"title": "Tip", "text": "Use a 10-inch pan."}],
    )
    steps = fake.puts[-1]["recipeInstructions"]
    assert steps[0]["id"] == "s1" and steps[1]["id"] != "s1"
    assert out["servings"] == 6
    assert fake.puts[-1]["performTime"] == "18 minutes" and "cookTime" not in fake.puts[-1]
    assert out["times"] == {"cook": "18 minutes"}
    assert out["notes"] == ["Tip: Use a 10-inch pan."]
    assert "steps_with_amounts" not in out


@pytest.mark.anyio
async def test_recipe_falls_back_to_search():
    fake = FakeMealie()
    server = _tools(fake)
    await _call(server, "mealie_import_url", url=PAGE, structure_ingredients=False)
    out = await _call(server, "mealie_recipe", recipe="Focacc")
    assert out["slug"] == "focaccia"
    assert out["unparsed_ingredients"] == ["10 g sugar", "360 g water"]


@pytest.mark.anyio
async def test_registers_when_configured(monkeypatch):
    monkeypatch.setenv("MEALIE_T", "k")
    services = {"mealie": ServiceConfig("mealie", URL, "MEALIE_T")}
    names = {t.name for t in await srv.build(services).list_tools()}
    assert {"mealie_recipe", "mealie_import_url", "mealie_update_recipe"} <= names
