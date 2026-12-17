"""Mealie MCP tools: import a recipe from a web page with structured
(scalable) ingredients, read one back, and correct it."""

from __future__ import annotations

import json
import re
import uuid

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from jtec_mcp.errors import ToolError
from jtec_mcp.mealie import recipe as rx
from jtec_mcp.mealie.client import MealieClient

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
IMPORT = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
UPDATE = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)
LOW_CONFIDENCE = 0.85


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _slug(ref: str) -> str:
    """A slug from a slug or a recipe page URL (.../r/<slug>)."""
    m = re.search(r"/r/([^/?#]+)", ref)
    return m.group(1) if m else ref.strip()


async def _resolve(client: MealieClient, kind: str, name: str, create: bool, made: list) -> dict:
    """{id, name} of an existing food or unit called `name`, creating it when
    allowed; {name} alone (id None) when it would be created."""
    lookup, make = (
        (client.foods, client.create_food) if kind == "food" else (client.units, client.create_unit)
    )
    if hit := rx.pick(name, await lookup(name)):
        return {"id": hit["id"], "name": hit["name"]}
    if not create:
        made.append(f"{kind}: {name}")
        return {"id": None, "name": name}
    new = await make(name)
    made.append(f"{kind}: {new['name']}")
    return {"id": new["id"], "name": new["name"]}


async def _structure(
    client: MealieClient, lines: list[str], create: bool
) -> tuple[list[dict], dict]:
    """Parse ingredient lines with Mealie's parser and link each unit and food
    to Mealie's lists. Returns the recipe ingredients and a report."""
    parsed = await client.parse(lines)
    made: list[str] = []
    out, low = [], []
    for line, p in zip(lines, parsed, strict=True):
        ing = p.get("ingredient") or {}
        conf = (p.get("confidence") or {}).get("average")
        unit = food = None
        if (u := ing.get("unit")) and u.get("name"):
            unit = (
                {"id": u["id"], "name": u["name"]}
                if u.get("id")
                else await _resolve(client, "unit", u["name"], create, made)
            )
        if (f := ing.get("food")) and f.get("name"):
            food = (
                {"id": f["id"], "name": f["name"]}
                if f.get("id")
                else await _resolve(client, "food", f["name"], create, made)
            )
        if conf is not None and conf < LOW_CONFIDENCE:
            low.append({"line": line, "confidence": round(conf, 2)})
        out.append(
            {
                "quantity": ing.get("quantity") or 0,
                "unit": unit,
                "food": food,
                "note": ing.get("note") or "",
                "originalText": line,
                "referenceId": str(uuid.uuid4()),
                "title": None,
            }
        )
    report = {
        "parsed": [
            " | ".join(
                x
                for x in (
                    f"{i['quantity']:g}" if i["quantity"] else "",
                    (i["unit"] or {}).get("name", ""),
                    (i["food"] or {}).get("name", ""),
                    i["note"],
                )
                if x
            )
            for i in out
        ]
    }
    if made:
        report["new_foods_and_units" if create else "would_create"] = made
    if low:
        report["low_confidence"] = low
    return out, report


def register(server: MCPServer, client: MealieClient) -> None:
    async def _summary(r: dict) -> dict:
        return rx.summary(r, client.url, await client.group_slug())

    @server.tool(annotations=READ_ONLY, structured_output=False)
    async def mealie_recipe(recipe: str) -> str:
        """A Mealie recipe: servings, times, ingredients, steps and notes.

        `recipe` is a slug, a recipe page URL, or search text (several hits
        return a list of `{slug, name}` to choose from). The result flags
        `unparsed_ingredients` (free text that Mealie's servings scaler
        can't scale) and `steps_with_amounts`: steps that write an amount
        ("360g water"), which stay put when the recipe is scaled.
        """
        slug = _slug(recipe)
        try:
            return _compact(await _summary(await client.recipe(slug)))
        except ToolError:
            hits = await client.search(recipe)
        if not hits:
            raise ToolError(f"no Mealie recipe matches {recipe!r}")
        if len(hits) == 1:
            return _compact(await _summary(await client.recipe(hits[0]["slug"])))
        return _compact({"matches": [{"slug": h["slug"], "name": h["name"]} for h in hits]})

    @server.tool(annotations=IMPORT, structured_output=False)
    async def mealie_import_url(
        url: str,
        structure_ingredients: bool = True,
        include_tags: bool = False,
        force: bool = False,
    ) -> str:
        """Import a recipe from a web page into Mealie, with scalable ingredients.

        Use the recipe's own page, not a site's print view: print views
        (e.g. WP Recipe Maker's `/wprm_print/`) often scale the ingredients
        but not the amounts written in the steps. The import scrapes the
        page's schema.org recipe at its original servings.

        Refuses when a recipe from the same page already exists (`force`
        imports a second copy as `<slug>-1`). With `structure_ingredients`
        (default) each scraped line goes through Mealie's ingredient parser
        and is linked to Mealie's foods and units, creating any that are
        missing, so the servings scaler works. Check `low_confidence` lines.
        Steps that state amounts come back as `steps_with_amounts`: reword
        them with `mealie_update_recipe` to name the ingredient instead.
        `include_tags` keeps the page's keywords as Mealie tags.
        """
        preview = await client.test_scrape(url)
        name = preview.get("name") or ""
        if name and not force:
            for hit in await client.search(name):
                full = await client.recipe(hit["slug"])
                if (full.get("orgURL") or "").rstrip("/") == url.rstrip("/"):
                    raise ToolError(
                        f"already in Mealie as {hit['slug']!r} (from the same page); "
                        "pass force=true to import another copy"
                    )
        slug = await client.create_from_url(url, include_tags)
        recipe = await client.recipe(slug)
        report: dict = {}
        if structure_ingredients and (ings := recipe.get("recipeIngredient")):
            lines = [rx.ingredient_line(i) for i in ings]
            recipe["recipeIngredient"], report = await _structure(client, lines, create=True)
            recipe = await client.update(slug, recipe)
        out = await _summary(recipe)
        if report:
            out.pop("ingredients", None)  # `parsed` shows them with their parts
        return _compact({**out, **report})

    @server.tool(annotations=UPDATE, structured_output=False)
    async def mealie_update_recipe(
        recipe: str,
        ingredients: list[str] | None = None,
        steps: list[str] | None = None,
        notes: list[dict[str, str]] | None = None,
        servings: float | None = None,
        yield_text: str | None = None,
        prep_time: str | None = None,
        cook_time: str | None = None,
        total_time: str | None = None,
        name: str | None = None,
        description: str | None = None,
        dry_run: bool = False,
    ) -> str:
        """Correct a Mealie recipe. Only the arguments given change.

        `recipe` is a slug or recipe page URL. `ingredients` replaces the
        whole list with one line each ("360 g water, warm, for the dough
        mix"); lines are parsed and linked to Mealie's foods and units,
        creating missing ones, so they scale. `steps` replaces every step
        (to keep scaling right, name ingredients rather than restating
        amounts). `notes` replaces the notes: `[{title, text}]`.
        `servings` is the number the ingredient amounts are for. Times are
        free text as Mealie shows them ("30 minutes"). Mealie has only prep,
        cook and total times: put rising, marinating or chilling time in
        `total_time` and a note.

        `dry_run` parses the ingredients and reports what would change and
        which foods or units would be created, without saving or creating
        anything. Returns the recipe as saved, plus any `steps_with_amounts`.
        """
        slug = _slug(recipe)
        r = await client.recipe(slug)
        report: dict = {}
        if ingredients is not None:
            r["recipeIngredient"], report = await _structure(client, ingredients, not dry_run)
            for s in r.get("recipeInstructions") or []:
                s["ingredientReferences"] = []
        if steps is not None:
            old = r.get("recipeInstructions") or []
            r["recipeInstructions"] = [
                {
                    "id": old[i]["id"] if i < len(old) else str(uuid.uuid4()),
                    "title": old[i].get("title") or "" if i < len(old) else "",
                    "summary": "",
                    "text": text,
                    "ingredientReferences": [],
                }
                for i, text in enumerate(steps)
            ]
        if notes is not None:
            r["notes"] = [{"title": n.get("title", ""), "text": n.get("text", "")} for n in notes]
        fields = {
            "recipeServings": servings,
            "recipeYield": yield_text,
            "prepTime": prep_time,
            "performTime": cook_time,  # Mealie's "Cook Time"; it has no cookTime
            "totalTime": total_time,
            "name": name,
            "description": description,
        }
        r |= {k: v for k, v in fields.items() if v is not None}
        if dry_run:
            out = await _summary(r)
            if report:
                out.pop("ingredients", None)
            return _compact({"dry_run": True, **out, **report})
        saved = await client.update(slug, r)
        out = await _summary(saved)
        return _compact({**out, **{k: v for k, v in report.items() if k != "parsed"}})
