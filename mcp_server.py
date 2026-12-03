"""Read-only Model Context Protocol tools for Pantry Planner."""

import os
from collections.abc import Callable
from datetime import date, timedelta

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations


READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    openWorldHint=False,
)


def make_mcp_server(
    *,
    list_inventory: Callable[[], list[dict]],
    list_recipes: Callable[[], list[dict]],
    planning_candidates: Callable[..., list[dict]],
    get_recipe: Callable[[int], dict],
    get_plan: Callable[[str | None], dict],
    preferences: Callable[[], dict],
    shopping_list: Callable[[str | None], dict],
) -> FastMCP:
    """Bind MCP tools to the app's existing data-access functions."""
    allowed_hosts = [
        host.strip()
        for host in os.getenv(
            "MCP_ALLOWED_HOSTS",
            "localhost,localhost:*,127.0.0.1,127.0.0.1:*,"
            "pantry-planner,pantry-planner:*",
        ).split(",")
        if host.strip()
    ]
    server = FastMCP(
        "pantry-planner",
        stateless_http=True,
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            allowed_hosts=allowed_hosts,
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"],
        ),
    )

    @server.tool(annotations=READ_ONLY)
    def get_planning_context(week_start: str, candidate_limit: int = 60) -> dict:
        """Read inventory, ranked dinner candidates, and plans for the requested week.

        Use before creating a weekly dinner plan. week_start must be a
        Monday in YYYY-MM-DD format. `candidates` are the top dinner recipes
        (max candidate_limit, up to 200) ranked by the app's own planner
        score: family thumbs, pantry coverage, source rating and a
        recently-cooked penalty. Each lists which nights it fits (weeknight
        recipes need 30g+ protein), its main proteins and up to 8 missing
        ingredients. Call get_recipe for full ingredients and steps.
        Previous week's meal statuses are included to avoid repeats.
        """
        start = date.fromisoformat(week_start)
        if start.weekday() != 0:
            raise ValueError("week_start must be a Monday")
        return {
            "week_start": week_start,
            "inventory": list_inventory(),
            "candidates": planning_candidates(week_start, candidate_limit),
            "previous_week": get_plan((start - timedelta(days=7)).isoformat()),
            "target_week": get_plan(week_start),
        }

    @server.tool(annotations=READ_ONLY)
    def get_recipe_details(recipe_id: int) -> dict:
        """Read one recipe's ingredients (qty/unit/name), steps, times, yield
        and source nutrition. Raw source markup and reader reviews are omitted."""
        recipe = get_recipe(recipe_id)
        meta = recipe.get("metadata") or {}
        keep = ("source_name", "description", "yield_text", "times", "nutrition",
                "ingredient_sections", "instructions", "rating")
        recipe["metadata"] = {k: meta[k] for k in keep if k in meta}
        return recipe

    @server.tool(annotations=READ_ONLY)
    def get_inventory() -> list[dict]:
        """Read current pantry, refrigerator, and freezer stock and quantities."""
        return list_inventory()

    @server.tool(annotations=READ_ONLY)
    def get_weekly_plan(week_start: str) -> dict:
        """Read the saved dinner plan and cooked statuses for a given Monday."""
        return get_plan(week_start)

    @server.tool(annotations=READ_ONLY)
    def get_shopping_list(week_start: str) -> dict:
        """Read ingredients missing from stock for a saved week's dinners."""
        return shopping_list(week_start)

    return server
