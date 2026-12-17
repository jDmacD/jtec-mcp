"""Pure helpers for Mealie recipes: summaries, name matching, and finding
amounts written into steps (which Mealie's servings scaler can't change)."""

from __future__ import annotations

import re

_NUM = r"(?:\d+(?:[.,]\d+)?|\d*\s*[¼½¾⅓⅔⅛]|\d+/\d+)"
_UNIT = (
    r"(?:g|grams?|kg|kilograms?|mg|ml|millilit(?:er|re)s?|l|lit(?:er|re)s?|"
    r"cups?|c|tbsp|tablespoons?|tsp|teaspoons?|oz|ounces?|lbs?|pounds?|cloves?)"
)
AMOUNT = re.compile(rf"(?<![\w/°]){_NUM}\s*{_UNIT}\b", re.IGNORECASE)


def step_amounts(steps: list[str]) -> list[dict]:
    """Steps that state an ingredient amount, e.g. "Measure 360g water".
    Those don't follow Mealie's servings scaler, so a scaled recipe and its
    steps disagree. Temperatures and times aren't matched; pan sizes in
    inches aren't either."""
    out = []
    for i, text in enumerate(steps, 1):
        if found := [m.group(0).strip() for m in AMOUNT.finditer(text or "")]:
            out.append({"step": i, "amounts": found})
    return out


def norm(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def singular(name: str) -> str:
    n = norm(name)
    if n.endswith("ies") and len(n) > 4:
        return n[:-3] + "y"
    if n.endswith("es") and n[-3:-2] in "sxz" or n.endswith(("ches", "shes")):
        return n[:-2]
    if n.endswith("s") and not n.endswith("ss"):
        return n[:-1]
    return n


def pick(name: str, candidates: list[dict]) -> dict | None:
    """The candidate (food or unit) whose name, plural or abbreviation is
    `name`, ignoring case and plurals; None when nothing matches exactly."""
    want = {norm(name), singular(name)}
    for c in candidates:
        names = [c.get("name"), c.get("pluralName"), c.get("abbreviation")]
        names += [a.get("name") for a in c.get("aliases") or []]
        if any(n and (norm(n) in want or singular(n) in want) for n in names):
            return c
    return None


def ingredient_line(ing: dict) -> str:
    return ing.get("display") or ing.get("note") or ""


def summary(recipe: dict, base_url: str, group: str = "home") -> dict:
    """What an agent needs to check a recipe, without Mealie's bookkeeping."""
    ings = recipe.get("recipeIngredient") or []
    steps = [s.get("text") or "" for s in recipe.get("recipeInstructions") or []]
    unparsed = [ingredient_line(i) for i in ings if not i.get("food") and not i.get("unit")]
    out = {
        "slug": recipe.get("slug"),
        "name": recipe.get("name"),
        "url": f"{base_url}/g/{group}/r/{recipe.get('slug')}",
        "source": recipe.get("orgURL"),
        "servings": recipe.get("recipeServings"),
        "yield": recipe.get("recipeYield") or None,
        "times": {
            label: recipe.get(k)
            for label, k in (("prep", "prepTime"), ("cook", "performTime"), ("total", "totalTime"))
            if recipe.get(k)
        },
        "ingredients": [ingredient_line(i) for i in ings],
        "steps": steps,
        "notes": [
            f"{n.get('title')}: {n.get('text')}" if n.get("title") else n.get("text")
            for n in recipe.get("notes") or []
        ],
    }
    if unparsed:
        out["unparsed_ingredients"] = unparsed
    if amounts := step_amounts(steps):
        out["steps_with_amounts"] = amounts
    return out
