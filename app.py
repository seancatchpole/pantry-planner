"""Freezer & Pantry inventory + weekly dinner planner API."""
import http.client
import json
import os
import random
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from typing import Literal

from pydantic import BaseModel, field_validator

from recipe_import import NON_DINNER_TAGS
from units import compatible, convert

BASE = Path(__file__).parent
DB_PATH = Path(os.environ.get("PANTRY_DB", BASE / "data" / "pantry.db"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
MIN_WEEKNIGHT_PROTEIN = float(os.environ.get("MIN_WEEKNIGHT_PROTEIN", 30))
MIN_WEEKEND_PROTEIN = float(os.environ.get("MIN_WEEKEND_PROTEIN", 20))
# Household time zone for "today" / "this week". Containers run on UTC, which
# rolls the date (and on Sunday evening, the week) over hours early in the US.
LOCAL_TZ = ZoneInfo(os.environ["PANTRY_TZ"]) if os.environ.get("PANTRY_TZ") else None


def today() -> date:
    return datetime.now(LOCAL_TZ).date()

@asynccontextmanager
async def lifespan(_: FastAPI):
    # Mounted ASGI applications do not run their own lifespan handlers.
    async with pantry_mcp.session_manager.run():
        yield


app = FastAPI(title="Pantry Planner", lifespan=lifespan)


class _Conn(sqlite3.Connection):
    """`with db() as conn:` commits (or rolls back on error) and then closes.
    Plain sqlite3 connections only commit on __exit__, which leaked handles."""
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def db():
    # timeout = SQLite busy_timeout: the UI, receipt agent and MCP can write concurrently.
    conn = sqlite3.connect(DB_PATH, factory=_Conn, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def week_param(week_start: str | None) -> date:
    """Parse a ?week_start= query value; default to this week's Monday."""
    if not week_start:
        return monday_of(today())
    try:
        return date.fromisoformat(week_start)
    except ValueError:
        raise HTTPException(422, "week_start must be a date in YYYY-MM-DD format") from None


def require_recipe(conn, recipe_id: int):
    if not conn.execute("SELECT 1 FROM recipes WHERE id=?", (recipe_id,)).fetchone():
        raise HTTPException(404, f"recipe {recipe_id} not found")


def init_db():
    with db() as conn:
        _init_schema(conn)


def _init_schema(conn):
    # WAL lets readers proceed during a write; the setting persists in the DB file.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT DEFAULT '',
            location TEXT DEFAULT 'pantry',
            qty REAL DEFAULT 1,
            unit TEXT DEFAULT '',
            source TEXT DEFAULT '',
            added_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            kind TEXT NOT NULL CHECK(kind IN ('weeknight','weekend')),
            minutes INTEGER DEFAULT 30,
            servings INTEGER DEFAULT 4,
            protein_per_serving REAL DEFAULT 0,
            ingredients TEXT DEFAULT '[]',
            steps TEXT DEFAULT '',
            tags TEXT DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id),
            slot TEXT DEFAULT 'dinner',
            status TEXT DEFAULT 'planned',
            cooked_at TEXT
        );
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id),
            thumbs INTEGER NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE TABLE IF NOT EXISTS consumption (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id INTEGER,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id),
            date TEXT DEFAULT (date('now'))
        );
        CREATE TABLE IF NOT EXISTS shopping_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            week_start TEXT NOT NULL,
            name TEXT NOT NULL,
            qty REAL DEFAULT 1,
            unit TEXT DEFAULT '',
            hint TEXT DEFAULT '',
            note TEXT DEFAULT '',
            source TEXT DEFAULT 'gap',
            checked INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_shopping_week ON shopping_items(week_start);
        """
    )
    from recipe_import import migrate
    migrate(conn)
    if conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0] == 0:
        from seed_data import RECIPES
        for r in RECIPES:
            conn.execute(
                "INSERT INTO recipes(name,kind,minutes,servings,protein_per_serving,ingredients,steps,tags) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (r["name"], r["kind"], r["minutes"], r["servings"],
                 r["protein_per_serving"], json.dumps(r["ingredients"]),
                 r["steps"], ",".join(r.get("tags", []))),
            )


init_db()


def norm(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


# Synonyms token-inclusion can't bridge (no shared tokens, e.g. scallions vs
# green onions). Deliberately tiny and high-confidence: over-merging different
# pantry items (heavy cream vs milk) is worse than a missed match.
ALIAS_GROUPS = [
    ("scallions", "green onions", "spring onions"),
    ("cilantro", "fresh coriander"),
    ("bell peppers", "sweet peppers"),
    ("red pepper flakes", "crushed red pepper", "chili flakes", "chile flakes"),
    ("eggplant", "aubergine"),
    ("zucchini", "courgette", "courgettes"),
    ("heavy cream", "heavy whipping cream", "whipping cream"),
    ("kosher salt", "coarse salt", "sea salt"),
    ("cannellini beans", "white beans"),
    ("cornstarch", "cornflour"),
    ("celeriac", "celery root"),
]
_ALIAS_LOOKUP = {syn: grp[0] for grp in ALIAS_GROUPS for syn in grp}


def alias_norm(s: str) -> str:
    """norm() + canonical synonym substitution (longest phrase first)."""
    n = norm(s)
    if n in _ALIAS_LOOKUP:
        return _ALIAS_LOOKUP[n]
    for syn in sorted(_ALIAS_LOOKUP, key=len, reverse=True):
        n = re.sub(r"(?<![a-z])" + re.escape(syn) + r"(?![a-z])", _ALIAS_LOOKUP[syn], n, count=1)
    return n


def _singular(t: str) -> str:
    """Crude plural folding so 'eggs' ~ 'egg'. Applied to both sides, so odd
    stems ('molass') are harmless as long as they are consistent."""
    if len(t) > 3 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("oes"):
        return t[:-2]
    if len(t) > 4 and t.endswith(("ches", "shes", "xes")):
        return t[:-2]
    if len(t) > 3 and t.endswith("s") and not t.endswith(("ss", "us", "is")):
        return t[:-1]
    return t


def name_tokens(s: str) -> tuple:
    return tuple(_singular(t) for t in alias_norm(s).split())


# A word right after the shared name turns it into a different product:
# "chicken" is not "chicken broth", "lemon" is not "lemon juice".
COMPOUND_NEXT = frozenset((
    "broth stock bouillon sauce paste powder flake cheese juice zest extract seed "
    "flour chip vinegar cider milk oil butter cream jam jelly syrup water wine noodle "
    "tortilla"
).split())


def tokens_match(a: tuple, b: tuple) -> bool:
    """Whole-word containment: every word of the shorter name appears in the longer
    one ('chicken thighs' ~ 'boneless skinless chicken thighs'), and the shorter
    name's last word is not followed by a compound-forming word."""
    if not a or not b:
        return False
    if a == b:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if not set(short) <= set(long):
        return False
    head = short[-1]
    return any(t == head and (i + 1 == len(long) or long[i + 1] not in COMPOUND_NEXT)
               for i, t in enumerate(long))


def similar(a: str, b: str) -> bool:
    return tokens_match(name_tokens(a), name_tokens(b))


HEADER_RE = re.compile(r"^(for the|finishing|topping|seasoned crumb|to taste|serve with)", re.I)

PROTEIN_BUCKETS = {
    "chicken": ("chicken",),
    "beef": ("beef", "steak", "short rib", "brisket"),
    "pork": ("pork", "sausage", "kielbasa", "pancetta"),
    "fish": ("salmon", "fish", "tuna", "cod", "whitefish"),
    "shellfish": ("shrimp",),
    "turkey": ("turkey",),
    "lamb": ("lamb",),
}
# Dish names that imply a protein but would misfire as ingredient words
# ("chili powder" is not beef). Only matched against the recipe name.
DISH_BUCKETS = {
    "chicken": ("gai pad", "katsu"),
    "beef": ("bolognese", "burger", "chili"),
    "pork": ("carnitas",),
    "shellfish": ("scampi",),
}


def _bucket_regexes(table):
    return {b: re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")(?:e?s)?\b")
            for b, words in table.items()}


_PROTEIN_RX = _bucket_regexes(PROTEIN_BUCKETS)
_DISH_RX = _bucket_regexes(DISH_BUCKETS)
# Ingredient lines that name a protein only as flavoring: "chicken broth", "fish sauce".
_FLAVORING_RX = re.compile(r"\b(?:broth|stock|bouillon|base|sauce|powder|paste|fat|drippings|"
                           r"gelatin|seasoning|flakes?)\b")


def protein_buckets(rec) -> set:
    name = rec["name"].lower()
    found = {b for b, rx in _PROTEIN_RX.items() if rx.search(name)}
    found |= {b for b, rx in _DISH_RX.items() if rx.search(name)}
    for ing in rec["ingredients"]:
        n = (ing.get("name") or "").lower()
        if n and not is_ing_header(n) and not _FLAVORING_RX.search(n):
            found |= {b for b, rx in _PROTEIN_RX.items() if rx.search(n)}
    return found


def is_ing_header(name: str) -> bool:
    """NYT-import artifacts: section headers scraped as ingredients ('For the tacos:')."""
    return bool(HEADER_RE.match(name.strip())) or name.strip().endswith(":")


# ---------------- inventory ----------------

Location = Literal["pantry", "fridge", "freezer"]
Kind = Literal["weeknight", "weekend"]


class ItemIn(BaseModel):
    name: str
    qty: float = 1
    unit: str = ""
    location: Location = "pantry"
    category: str = ""
    source: str = ""

    @field_validator("location", mode="before")
    @classmethod
    def _location(cls, v):
        # Forgiving about case/blank ("Freezer", "") so agent-filled receipts still post.
        return str(v or "").strip().lower() or "pantry"


class ReceiptIn(BaseModel):
    source: str = "grocery run"
    items: list[ItemIn]


@app.get("/api/inventory")
def list_inventory():
    with db() as conn:
        rows = conn.execute("SELECT * FROM inventory ORDER BY location, name").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/inventory")
def add_item(item: ItemIn):
    with db() as conn:
        for r in conn.execute("SELECT * FROM inventory").fetchall():
            # Merge only when the units are comparable (2 lb onto 3 cups is meaningless);
            # the row keeps its unit and the added qty is converted into it.
            if similar(r["name"], item.name) and compatible(r["unit"], item.unit):
                location = item.location if "location" in item.model_fields_set else r["location"]
                conn.execute(
                    "UPDATE inventory SET qty = qty + ?, location = ?, updated_at = datetime('now') WHERE id = ?",
                    (convert(item.qty, item.unit, r["unit"]), location, r["id"]))
                return {"merged": r["id"], "name": r["name"]}
        cur = conn.execute(
            "INSERT INTO inventory(name,category,location,qty,unit,source) VALUES(?,?,?,?,?,?)",
            (item.name, item.category, item.location, item.qty, item.unit, item.source))
        return {"added": cur.lastrowid, "name": item.name}


@app.post("/api/receipt")
def add_receipt(rec: ReceiptIn):
    # exclude_unset keeps "was a location given?" visible to add_item's merge.
    results = [add_item(ItemIn(**{**i.model_dump(exclude_unset=True), "source": i.source or rec.source}))
               for i in rec.items]
    return {"added_or_merged": len(results), "detail": results}


@app.patch("/api/inventory/{item_id}")
def patch_item(item_id: int, item: ItemIn):
    with db() as conn:
        if not conn.execute(
                "UPDATE inventory SET name=?, qty=?, unit=?, location=?, category=?, "
                "updated_at=datetime('now') WHERE id=?",
                (item.name, item.qty, item.unit, item.location, item.category, item_id)).rowcount:
            raise HTTPException(404, "not found")
    return {"ok": True}


@app.delete("/api/inventory/{item_id}")
def delete_item(item_id: int):
    with db() as conn:
        conn.execute("DELETE FROM inventory WHERE id=?", (item_id,))
    return {"ok": True}


# ---------------- recipes ----------------

def recipe_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["ingredients"] = json.loads(d.get("ingredients") or "[]")
    d["tags"] = [t for t in (d.get("tags") or "").split(",") if t]
    d["metadata"] = json.loads(d.get("metadata") or "{}")
    return d


@app.get("/api/recipes")
def list_recipes():
    with db() as conn:
        rows = conn.execute("SELECT * FROM recipes ORDER BY kind, name").fetchall()
    out = []
    prefs = preference_map()
    for r in rows:
        d = recipe_dict(r)
        d["preference"] = prefs.get(r["id"], {})
        out.append(d)
    return out


@app.get('/api/recipes/options')
def recipe_options():
    conn = db()
    try:
        return [dict(r) for r in conn.execute('SELECT id,name,kind FROM recipes ORDER BY name')]
    finally:
        conn.close()


@app.get('/api/recipes/browse')
def browse_recipes(q: str = '', source: str = '', tag: str = '', category: str = '', sort: str = 'name', offset: int = 0, limit: int = 24):
    limit, offset = max(1, min(60, limit)), max(0, offset)
    clauses, params = [], []
    for expression, value in [('name', q), ("json_extract(metadata, '$.source_name')", source), ('tags', tag), ("json_extract(metadata, '$.classifications.recipeCategory')", category)]:
        if value:
            clauses.append(expression + ' LIKE ?')
            params.append('%' + value + '%')
    where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
    order = "(json_extract(metadata,'$.rating.value') - COALESCE(json_extract(metadata,'$.rating.worst'),1)) / NULLIF(COALESCE(json_extract(metadata,'$.rating.best'),5) - COALESCE(json_extract(metadata,'$.rating.worst'),1),0) DESC, name" if sort == 'rating' else 'name'
    conn = db()
    try:
        total = conn.execute('SELECT COUNT(*) FROM recipes' + where, params).fetchone()[0]
        rows = conn.execute('SELECT * FROM recipes' + where + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?', params + [limit, offset]).fetchall()
        items = []
        prefs = preference_map()
        for row in rows:
            r = recipe_dict(row)
            r['metadata'] = {k: v for k, v in r['metadata'].items() if k in ('source_name','authors','images','rating','description')}
            r.pop('ingredients', None); r.pop('steps', None)
            r['preference'] = prefs.get(r['id'], {})
            items.append(r)
        return {'items': items, 'total': total, 'offset': offset, 'limit': limit}
    finally:
        conn.close()


@app.get('/api/recipes/facets')
def recipe_facets(field: str = 'tag', q: str = '', limit: int = 15):
    """Autocomplete values for the browse filters, most-used first."""
    limit = max(1, min(50, limit))
    if field not in ('source', 'tag', 'category', 'name'):
        raise HTTPException(422, "field must be one of: source, tag, category, name")
    like, needle = '%' + q + '%', q.lower()
    conn = db()
    try:
        if field == 'tag':
            counts: dict[str, int] = {}
            for (raw,) in conn.execute('SELECT tags FROM recipes WHERE tags LIKE ?', (like,)):
                for tag in (raw or '').split(','):
                    tag = tag.strip()
                    if tag and needle in tag.lower():
                        counts[tag] = counts.get(tag, 0) + 1
            items = [{'value': v, 'count': c} for v, c in sorted(counts.items(), key=lambda x: (-x[1], x[0]))[:limit]]
        else:
            expr = {'source': "json_extract(metadata, '$.source_name')",
                    'category': "json_extract(metadata, '$.classifications.recipeCategory')",
                    'name': 'name'}[field]
            if field == 'category':
                sql = ("SELECT je.value AS v, COUNT(*) AS c FROM recipes, "
                       "json_each(" + expr + ") je WHERE je.value LIKE ? "
                       "GROUP BY je.value ORDER BY c DESC, je.value LIMIT ?")
            else:
                sql = 'SELECT ' + expr + ' AS v, COUNT(*) AS c FROM recipes WHERE ' + expr + " IS NOT NULL AND " + expr + " LIKE ? GROUP BY v ORDER BY c DESC, v LIMIT ?"
            items = [{'value': r['v'], 'count': r['c']} for r in conn.execute(sql, (like, limit))]
        return {'items': items}
    finally:
        conn.close()


@app.get('/api/recipes/{recipe_id}')
def get_recipe(recipe_id: int):
    conn = db()
    try:
        row = conn.execute('SELECT * FROM recipes WHERE id=?', (recipe_id,)).fetchone()
        if not row:
            raise HTTPException(404, 'recipe not found')
        result = recipe_dict(row)
        result['preference'] = preference_map().get(recipe_id, {})
        return result
    finally:
        conn.close()


class RecipeIn(BaseModel):
    name: str
    kind: Kind = "weeknight"
    minutes: int = 30
    servings: int = 4
    protein_per_serving: float = 0
    ingredients: list[dict] = []
    steps: str = ""
    tags: list[str] = []
    metadata: dict = {}
    source_url: str = ""


class ImportIn(BaseModel):
    url: str = ""
    content: str | dict | list | None = None
    preview: bool = True


@app.post("/api/recipes/import")
def import_recipe(payload: ImportIn):
    from recipe_import import fetch_url, extract_recipe, normalize, upsert
    try:
        content, url = (payload.content, payload.url) if payload.content is not None else fetch_url(payload.url)
        recipe = normalize(extract_recipe(content), url)
        if payload.preview:
            return {"preview": True, "recipe": recipe}
        conn = db()
        try:
            result = upsert(conn, recipe)
            conn.commit()
            return {**result, "recipe": recipe}
        finally:
            conn.close()
    except (ValueError, OSError, http.client.HTTPException, RecursionError) as exc:
        raise HTTPException(400, str(exc) or 'Invalid or blocked recipe source') from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, 'Concurrent source import conflict; retry') from exc


@app.post("/api/recipes")
def add_recipe(r: RecipeIn):
    from recipe_import import ingredient, canonical_url
    try:
        for ing in r.ingredients:
            ingredient(ing.get('raw') or ing.get('name', ''))
        source_url = canonical_url(r.source_url)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    conn = db()
    try:
        cur = conn.execute(
            "INSERT INTO recipes(name,kind,minutes,servings,protein_per_serving,ingredients,steps,tags,source_url,metadata) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (r.name, r.kind, r.minutes, r.servings, r.protein_per_serving,
             json.dumps(r.ingredients), r.steps, ",".join(r.tags), source_url, json.dumps(r.metadata)))
        conn.commit()
        return {"added": cur.lastrowid, "name": r.name}
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, 'Recipe name or source already exists') from exc
    finally:
        conn.close()


class RecipePatch(BaseModel):
    name: str | None = None
    kind: Kind | None = None
    minutes: int | None = None
    servings: int | None = None
    protein_per_serving: float | None = None
    ingredients: list[dict] | None = None
    steps: str | None = None
    tags: list[str] | None = None
    metadata: dict | None = None
    source_url: str | None = None


def merge_metadata(old, new):
    result = dict(old)
    for key, value in new.items():
        result[key] = merge_metadata(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else value
    return result


@app.patch("/api/recipes/{recipe_id}")
def update_recipe(recipe_id: int, r: RecipePatch):
    from recipe_import import ingredient, canonical_url
    conn = db()
    try:
        row = conn.execute("SELECT * FROM recipes WHERE id=?", (recipe_id,)).fetchone()
        if not row:
            raise HTTPException(404, "recipe not found")
        updates = r.model_dump(exclude_unset=True)
        if any(v is None for v in updates.values()):
            raise HTTPException(422, 'Recipe fields may not be null')
        for ing in updates.get('ingredients', []):
            ingredient(ing.get('raw') or ing.get('name', ''))
        if 'source_url' in updates:
            updates['source_url'] = canonical_url(updates['source_url'])
        if 'metadata' in updates:
            updates['metadata'] = json.dumps(merge_metadata(json.loads(row['metadata'] or '{}'), updates['metadata']))
        if 'ingredients' in updates:
            updates['ingredients'] = json.dumps(updates['ingredients'])
        if 'tags' in updates:
            updates['tags'] = ','.join(updates['tags'])
        if updates:
            conn.execute('UPDATE recipes SET ' + ','.join(k+'=?' for k in updates) + ' WHERE id=?', list(updates.values()) + [recipe_id])
            conn.commit()
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, 'Recipe name/source collision or invalid kind') from exc
    finally:
        conn.close()


@app.delete("/api/recipes/{recipe_id}")
def delete_recipe(recipe_id: int):
    with db() as conn:
        if conn.execute("SELECT 1 FROM plan WHERE recipe_id=? LIMIT 1", (recipe_id,)).fetchone():
            raise HTTPException(409, "recipe appears in a meal plan (past or current); remove those plan days first")
        conn.execute("DELETE FROM feedback WHERE recipe_id=?", (recipe_id,))
        conn.execute("DELETE FROM recipes WHERE id=?", (recipe_id,))
    return {"ok": True}


# ---------------- feedback ----------------

class FeedbackIn(BaseModel):
    recipe_id: int
    thumbs: int  # +1 or -1
    note: str = ""


@app.post("/api/feedback")
def add_feedback(f: FeedbackIn):
    if f.thumbs not in (1, -1):
        raise HTTPException(400, "thumbs must be 1 or -1")
    with db() as conn:
        require_recipe(conn, f.recipe_id)
        conn.execute("INSERT INTO feedback(recipe_id,thumbs,note) VALUES(?,?,?)",
                     (f.recipe_id, f.thumbs, f.note))
    return {"ok": True}


def preference_map() -> dict:
    out = {}
    with db() as conn:
        for r in conn.execute(
                "SELECT recipe_id, SUM(CASE WHEN thumbs=1 THEN 1 ELSE 0 END) ups, "
                "SUM(CASE WHEN thumbs=-1 THEN 1 ELSE 0 END) downs, COUNT(*) n "
                "FROM feedback GROUP BY recipe_id"):
            out[r["recipe_id"]] = {"ups": r["ups"], "downs": r["downs"], "n": r["n"],
                                   "score": r["ups"] - r["downs"]}
    return out


@app.get("/api/preferences")
def preferences():
    return preference_map()


# ---------------- meal plan ----------------

class PlanIn(BaseModel):
    date: date  # YYYY-MM-DD
    recipe_id: int


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


@app.get("/api/plan")
def get_plan(week_start: str | None = None):
    start = week_param(week_start)
    end = start + timedelta(days=6)
    with db() as conn:
        rows = conn.execute(
            "SELECT p.id AS plan_id, p.date, p.status, p.cooked_at, r.* "
            "FROM plan p JOIN recipes r ON r.id = p.recipe_id "
            "WHERE p.date BETWEEN ? AND ? ORDER BY p.date", (start.isoformat(), end.isoformat())).fetchall()
    meals = []
    prefs = preference_map()
    for r in rows:
        rec = recipe_dict(r)
        for key in ("plan_id", "date", "status", "cooked_at"):
            rec.pop(key, None)
        rec["preference"] = prefs.get(rec["id"], {})
        meals.append({"plan_id": r["plan_id"], "date": r["date"], "status": r["status"],
                      "cooked_at": r["cooked_at"], "recipe": rec})
    return {"start": start.isoformat(), "end": end.isoformat(), "meals": meals}


@app.post("/api/plan")
def add_plan(p: PlanIn):
    day = p.date.isoformat()
    with db() as conn:
        require_recipe(conn, p.recipe_id)
        existing = conn.execute(
            "SELECT id, recipe_id FROM plan WHERE date=? AND slot='dinner'", (day,)).fetchone()
        if existing:
            if existing["recipe_id"] == p.recipe_id:
                return {"added": existing["id"], "existing": True}
            raise HTTPException(409, "a dinner is already planned for this date")
        cur = conn.execute("INSERT INTO plan(date,recipe_id) VALUES(?,?)", (day, p.recipe_id))
        return {"added": cur.lastrowid}


@app.delete("/api/plan/{plan_id}")
def delete_plan(plan_id: int):
    with db() as conn:
        conn.execute("DELETE FROM plan WHERE id=?", (plan_id,))
    return {"ok": True}


def source_rating_prior(rec) -> float:
    """Weak prior from the source's published star rating. Only nudges recipes
    the family has no thumbs history for; family feedback (x3) dominates."""
    meta = rec.get("metadata") or {}
    r = meta.get("rating") or {}
    val, best, worst = r.get("value"), r.get("best"), r.get("worst")
    if val is None:
        return 0.0
    best = best if best is not None else 5
    worst = worst if worst is not None else 1
    if best <= worst:
        return 0.0
    norm = (val - worst) / (best - worst)
    norm = max(0.0, min(1.0, norm))
    confidence = min(1.0, (r.get("count") or r.get("review_count") or 0) / 50)
    return (norm - 0.6) * 1.2 * confidence


class InventoryIndex:
    """Precomputed normalized inventory for fast coverage matching (same semantics as similar())."""
    def __init__(self, names):
        self.entries = [t for t in (name_tokens(n) for n in names) if t]

    def hit(self, name):
        toks = name_tokens(name)
        return bool(toks) and any(tokens_match(toks, e) for e in self.entries)


def recent_recipe_ids(conn, start: date) -> set:
    """Recipes cooked or planned in the 30 days before the week being planned."""
    cutoff, s = (start - timedelta(days=30)).isoformat(), start.isoformat()
    return {r["recipe_id"] for r in conn.execute(
        "SELECT recipe_id FROM consumption WHERE date >= ? AND date < ? UNION "
        "SELECT recipe_id FROM plan WHERE date >= ? AND date < ?", (cutoff, s, cutoff, s))}


def load_candidates(conn) -> list[dict]:
    """Slim recipe projection (never parses the raw JSON-LD blob) with pantry
    coverage, missing ingredients and protein buckets computed once per recipe."""
    inv_index = InventoryIndex([r["name"] for r in conn.execute("SELECT name FROM inventory WHERE qty > 0")])
    recipes = []
    for row in conn.execute(
            "SELECT id,name,kind,minutes,servings,protein_per_serving,ingredients,tags,"
            " json_extract(metadata,'$.rating') AS rating_json FROM recipes"):
        rec = dict(row)
        rec["ingredients"] = json.loads(rec["ingredients"] or "[]")
        rec["tags"] = [t for t in (rec["tags"] or "").split(",") if t]
        rec["metadata"] = {"rating": json.loads(rec.pop("rating_json") or "{}")}
        ings = [i for i in rec["ingredients"] if i.get("name") and not is_ing_header(i["name"])]
        rec["missing"] = [i["name"] for i in ings if not inv_index.hit(i["name"])]
        rec["cov"] = (len(ings) - len(rec["missing"])) / max(1, len(ings))
        rec["buckets"] = protein_buckets(rec)
        recipes.append(rec)
    return recipes


def is_dinner(rec) -> bool:
    return not any(t.lower() in NON_DINNER_TAGS for t in rec["tags"])


def fits_night(rec, kind: str) -> bool:
    """Mon-Thu: weeknight recipes with 30g+ protein. Fri-Sun: anything with 20g+
    (keeps flan/pastry-class dishes out of the unbounded weekend pool)."""
    if kind == "weeknight":
        return rec["kind"] == "weeknight" and rec["protein_per_serving"] >= MIN_WEEKNIGHT_PROTEIN
    return rec["protein_per_serving"] >= MIN_WEEKEND_PROTEIN


def base_score(rec, kind: str, prefs: dict, recent_ids: set) -> float:
    score = prefs.get(rec["id"], {}).get("score", 0) * 3.0
    if kind == "weekend" and rec["kind"] == "weekend":
        score += 2.0  # prefer involved builds on Fri-Sun
    score += rec["cov"] * 2.0
    score += source_rating_prior(rec)  # published stars as a weak prior
    if rec["id"] in recent_ids:
        score -= 4.0
    return score


@app.post("/api/plan/generate")
def generate_week(week_start: str | None = None):
    """Fill missing dinners for the week: Mon-Thu easy 30g+ protein, Fri-Sun involved.
    Scores by thumbs feedback, pantry coverage, and variety. Idempotent: only fills gaps."""
    start = week_param(week_start)
    with db() as conn:
        return _generate_week(conn, start)


def _generate_week(conn, start: date) -> dict:
    prefs = preference_map()
    planned = {r["date"] for r in conn.execute(
        "SELECT date FROM plan WHERE date BETWEEN ? AND ?", (start.isoformat(), (start + timedelta(days=6)).isoformat()))}
    recent_ids = recent_recipe_ids(conn, start)
    recipes = [r for r in load_candidates(conn) if is_dinner(r)]
    added = []
    used_this_week = set()
    buckets_used = set()
    for offset in range(7):
        day = start + timedelta(days=offset)
        if day.isoformat() in planned:
            continue
        kind = "weeknight" if day.weekday() <= 3 else "weekend"
        candidates = []
        for rec in recipes:
            if rec["id"] in used_this_week or not fits_night(rec, kind):
                continue
            score = base_score(rec, kind, prefs, recent_ids)
            if rec["buckets"] & buckets_used:
                score -= 3.0  # protein variety within the week
            score += random.uniform(0, 0.3)
            candidates.append((score, rec["cov"], rec))
        if not candidates:
            continue
        best_score, best_cov, best = max(candidates, key=lambda x: x[0])
        cur = conn.execute("INSERT INTO plan(date,recipe_id) VALUES(?,?)", (day.isoformat(), best["id"]))
        added.append({"plan_id": cur.lastrowid, "date": day.isoformat(), "recipe": best["name"],
                      "score": round(best_score, 2),
                      "pantry_coverage": round(best_cov, 2)})
        used_this_week.add(best["id"])
        buckets_used |= best["buckets"]
    return {"week_start": start.isoformat(), "filled": added}


def planning_candidates(week_start: str | None = None, limit: int = 60) -> list[dict]:
    """Compact, ranked dinner candidates for an agent planning a week: the same
    eligibility and scoring as /api/plan/generate, without the random jitter."""
    start = week_param(week_start)
    prefs = preference_map()
    with db() as conn:
        recent_ids = recent_recipe_ids(conn, start)
        recipes = load_candidates(conn)
    out = []
    for rec in recipes:
        nights = [k for k in ("weeknight", "weekend") if fits_night(rec, k)]
        if not nights or not is_dinner(rec):
            continue
        rating = rec["metadata"]["rating"]
        out.append({
            "id": rec["id"], "name": rec["name"], "kind": rec["kind"], "fits": nights,
            "minutes": rec["minutes"], "servings": rec["servings"],
            "protein_per_serving": rec["protein_per_serving"], "tags": rec["tags"][:8],
            "proteins": sorted(rec["buckets"]),
            "preference": prefs.get(rec["id"], {}),
            "source_rating": {k: rating.get(k) for k in ("value", "count")} if rating.get("value") is not None else None,
            "pantry_coverage": round(rec["cov"], 2), "missing": rec["missing"][:8],
            "recently_cooked": rec["id"] in recent_ids,
            "score": round(max(base_score(rec, k, prefs, recent_ids) for k in nights), 2),
        })
    out.sort(key=lambda r: (-r["score"], r["name"]))
    return out[:max(1, min(200, limit))]


@app.post("/api/plan/{plan_id}/cook")
def mark_cooked(plan_id: int):
    """Mark planned meal as cooked/eaten: deduct ingredients from inventory."""
    with db() as conn:
        return _mark_cooked(conn, plan_id)


def _mark_cooked(conn, plan_id: int) -> dict:
    row = conn.execute("SELECT p.*, r.ingredients, r.name FROM plan p JOIN recipes r ON r.id=p.recipe_id "
                       "WHERE p.id=?", (plan_id,)).fetchone()
    if not row:
        raise HTTPException(404, "plan entry not found")
    if row["status"] == "cooked":
        raise HTTPException(400, "already cooked")
    shortages = []
    deducted = []
    for ing in json.loads(row["ingredients"]):
        need = float(ing.get("qty", 0) or 0)
        name, unit = ing.get("name", ""), ing.get("unit", "")
        if not name or is_ing_header(name):
            continue
        matches = [r for r in conn.execute("SELECT * FROM inventory WHERE qty > 0").fetchall()
                   if similar(name, r["name"])]
        if need <= 0:  # "to taste": can't deduct, but flag if not in stock at all
            if not matches:
                shortages.append({"item": name, "still_needed": "some", "unit": unit})
            continue
        comparable = [m for m in matches if compatible(unit, m["unit"])]
        comparable.sort(key=lambda m: -convert(m["qty"], m["unit"], unit))
        for m in comparable:
            if need <= 1e-9:
                break
            take = min(convert(need, unit, m["unit"]), m["qty"])  # in the stock row's unit
            conn.execute("UPDATE inventory SET qty = MAX(0, qty - ?), updated_at=datetime('now') WHERE id=?",
                         (take, m["id"]))
            need -= convert(take, m["unit"], unit)
            deducted.append({"used": m["name"], "qty": round(take, 3), "unit": m["unit"]})
        if need <= 1e-9:
            continue
        other = [m for m in matches if not compatible(unit, m["unit"])]
        if other:
            # Stocked in a unit we can't compare (a bottle vs 3 tbsp): assume it
            # covers the recipe and leave the count for a human to adjust.
            deducted.append({"used": other[0]["name"], "qty": None, "unit": other[0]["unit"],
                             "note": f"recipe needs {round(need, 2)} {unit}; stock is in "
                                     f"{other[0]['unit'] or 'count'}, not deducted"})
        else:
            shortages.append({"item": name, "still_needed": round(need, 2), "unit": unit})
    conn.execute("UPDATE plan SET status='cooked', cooked_at=datetime('now') WHERE id=?", (plan_id,))
    conn.execute("INSERT INTO consumption(plan_id,recipe_id,date) VALUES(?,?,?)",
                 (plan_id, row["recipe_id"], row["date"]))
    return {"ok": True, "recipe": row["name"], "deducted": deducted, "shortages": shortages}


def compute_gaps(conn, start: date):
    """Net ingredients needed for the week's planned (not yet cooked) meals, minus stock.
    Quantities are summed per name *and* compatible unit (2 tbsp + 1/4 cup = 6 tbsp;
    cloves and heads stay separate). Stock in an incomparable unit counts as covering
    the need. Returns (meal_count, [{item, need_total, have, buy, unit, hint}])."""
    end = start + timedelta(days=6)
    meals = conn.execute(
        "SELECT p.status, r.ingredients FROM plan p JOIN recipes r ON r.id=p.recipe_id "
        "WHERE p.date BETWEEN ? AND ? AND p.status='planned'", (start.isoformat(), end.isoformat())).fetchall()
    inv = conn.execute("SELECT name, qty, unit FROM inventory WHERE qty > 0").fetchall()
    need = []  # [name, qty, unit, hint]
    for m in meals:
        for ing in json.loads(m["ingredients"]):
            name, qty, unit = ing.get("name", ""), float(ing.get("qty", 0) or 0), ing.get("unit", "")
            if not name or is_ing_header(name):
                continue
            for slot in need:
                if compatible(slot[2], unit) and similar(slot[0], name):
                    slot[1] += convert(qty, unit, slot[2])
                    if not slot[3] and ing.get("hint"):
                        slot[3] = ing["hint"]
                    break
            else:
                need.append([name, qty, unit, ing.get("hint", "")])
    out = []
    for name, qty, unit, hint in need:
        stock = [r for r in inv if similar(name, r["name"])]
        if qty <= 0:  # "to taste" / unspecified quantity
            if not stock:
                out.append({"item": name, "need_total": 0, "have": 0, "buy": "some", "unit": unit, "hint": hint})
            continue
        have = sum(convert(r["qty"], r["unit"], unit) for r in stock if compatible(unit, r["unit"]))
        if qty - have > 1e-9 and not any(not compatible(unit, r["unit"]) for r in stock):
            out.append({"item": name, "need_total": round(qty, 2), "have": round(have, 2),
                        "buy": round(qty - have, 2), "unit": unit, "hint": hint})
    out.sort(key=lambda x: x["item"].lower())
    return len(meals), out


@app.get("/api/shoppinglist")
def shopping_list(week_start: str | None = None):
    """Computed view: what the current plan still needs (no persistence)."""
    start = week_param(week_start)
    with db() as conn:
        meals, gaps = compute_gaps(conn, start)
    return {"week_start": start.isoformat(), "meals": meals,
            "items": [{k: g[k] for k in ("item", "need_total", "have", "buy", "unit")} for g in gaps]}


# ---------------- interactive shopping list ----------------

AISLE_RULES = [
    # false-positive guards first: "chicken broth" and "egg noodles" are pantry, not meat/dairy
    (r"broth|stock|\bnoodles?\b|\bpasta\b|spaghetti|pappardelle|macaroni|\brice\b|quinoa|polenta|"
     r"oats?|\bflour\b|cornstarch|\bbeans\b|lentils|\bgnocchi\b|\byeast\b|cereal|\bcocoa\b", "Pantry"),
    (r"\btortillas?\b|bread|buns?\b|pita|pretzel buns", "Bakery"),
    (r"chicken|beef|pork|lamb|turkey|sausage|kielbasa|brisket|steak|\bribs?\b|thighs?\b|wings?\b|"
     r"\bbreasts?\b|ground |shrimp|salmon|\bfish\b|tuna|\bcod\b|bacon|pancetta|meatballs?", "Meat & Seafood"),
    (r"\boil\b|vinegar|soy sauce|\bsalsa\b|spice|cumin|paprika|chili (powder|flakes)|oregano|honey|"
     r"mustard|mayo|ketchup|seasoning|pepper flakes|bay leaf|cinnamon|cornstarch", "Spices & Condiments"),
    (r"peppers?|onion|garlic|lemon|lime|cucumber|tomato|carrot|potato|lettuce|romaine|ginger|thyme|"
     r"celery|mushroom|banana|apple|cabbage|scallion|cilantro|parsley|basil|broccoli|cauliflower|"
     r"spinach|\bpeas\b|asparagus|avocado|zucchini", "Produce"),
    (r"cheese|yogurt|butter|\bmilk\b|\bcream\b|feta|parmesan|\begg\b|\beggs\b", "Dairy & Eggs"),
]


def aisle_of(name: str, hint: str = "") -> str:
    """Store-aisle guess for grouping the shopping list."""
    n = norm(name)
    if hint == "freezer" or "frozen" in n:
        return "Frozen"
    for rx, aisle in AISLE_RULES:
        if re.search(rx, n):
            return aisle
    return "Dairy & Eggs" if hint == "fridge" else "Pantry"


class ShoppingIn(BaseModel):
    name: str
    qty: float = 1
    unit: str = ""
    hint: str = ""            # expected storage: pantry | fridge | freezer
    note: str = ""
    week_start: str | None = None


class ShoppingPatch(BaseModel):
    checked: bool


def _shop_week(week_start: str | None) -> date:
    return week_param(week_start)


@app.get("/api/shopping")
def shopping_get(week_start: str | None = None):
    start = _shop_week(week_start)
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM shopping_items WHERE week_start=? ORDER BY checked, name",
            (start.isoformat(),)).fetchall()
    items = [{**dict(r), "aisle": aisle_of(r["name"], r["hint"])} for r in rows]
    return {"week_start": start.isoformat(), "items": items}


@app.post("/api/shopping/generate")
def shopping_generate(week_start: str | None = None):
    """Rebuild auto gap rows from the current plan; manual rows and checked-off rows persist."""
    start = _shop_week(week_start)
    week = start.isoformat()
    with db() as conn:
        _, gaps = compute_gaps(conn, start)
        conn.execute("DELETE FROM shopping_items WHERE week_start=? AND source='gap' AND checked=0", (week,))
        # A checked-off row means "already in the cart": don't re-add the same item unchecked.
        in_cart = [r["name"] for r in conn.execute(
            "SELECT name FROM shopping_items WHERE week_start=? AND checked=1", (week,))]
        for g in gaps:
            if any(similar(g["item"], name) for name in in_cart):
                continue
            conn.execute(
                "INSERT INTO shopping_items(week_start,name,qty,unit,hint,note,source) VALUES(?,?,?,?,?,?, 'gap')",
                (week, g["item"],
                 1 if g["buy"] == "some" else g["buy"], g["unit"], g["hint"],
                 "to taste" if g["buy"] == "some" else ""))
        n = conn.execute("SELECT COUNT(*) FROM shopping_items WHERE week_start=? AND source='gap'",
                         (week,)).fetchone()[0]
        manual = conn.execute("SELECT COUNT(*) FROM shopping_items WHERE week_start=? AND source='manual'",
                              (week,)).fetchone()[0]
    return {"week_start": week, "generated": n, "manual_kept": manual}


@app.post("/api/shopping")
def shopping_add(item: ShoppingIn, week_start: str | None = None):
    # The UI sends the week as ?week_start=; the body field is also accepted.
    start = _shop_week(item.week_start or week_start)
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO shopping_items(week_start,name,qty,unit,hint,note,source) VALUES(?,?,?,?,?,?, 'manual')",
            (start.isoformat(), item.name.strip(), item.qty, item.unit, item.hint, item.note))
    return {"added": cur.lastrowid}


@app.patch("/api/shopping/{item_id}")
def shopping_patch(item_id: int, patch: ShoppingPatch):
    with db() as conn:
        if not conn.execute("UPDATE shopping_items SET checked=? WHERE id=?",
                            (1 if patch.checked else 0, item_id)).rowcount:
            raise HTTPException(404, "not found")
    return {"ok": True}


@app.delete("/api/shopping/{item_id}")
def shopping_delete(item_id: int):
    with db() as conn:
        conn.execute("DELETE FROM shopping_items WHERE id=?", (item_id,))
    return {"ok": True}


@app.post("/api/shopping/purchase")
def shopping_purchase(week_start: str | None = None):
    """Checked-off rows become inventory (the loop closes after the store trip).
    One transaction: a failure part-way leaves both the list and inventory untouched."""
    start = _shop_week(week_start)
    added = []
    with db() as conn:
        rows = conn.execute("SELECT * FROM shopping_items WHERE week_start=? AND checked=1",
                            (start.isoformat(),)).fetchall()
        for r in rows:
            explicit = r["hint"] if r["hint"] in ("pantry", "freezer", "fridge") else None
            location = explicit or \
                {"Frozen": "freezer", "Dairy & Eggs": "fridge", "Produce": "fridge",
                 "Meat & Seafood": "fridge"}.get(aisle_of(r["name"], r["hint"]), "pantry")
            # Exact-name merge only: fuzzy similar() could absorb "sour cream" into
            # "sour cream & onion kettle chips" — purchases are explicit, keep them distinct.
            # Units must be comparable too; the existing row keeps its unit and location.
            nn = norm(r["name"])
            exact = next((row for row in conn.execute("SELECT id, name, qty, unit, location FROM inventory")
                          if norm(row["name"]) == nn and compatible(row["unit"], r["unit"])), None)
            if exact:
                location = explicit or exact["location"]
                conn.execute("UPDATE inventory SET qty = qty + ?, location = ?, updated_at = datetime('now') WHERE id = ?",
                             (convert(r["qty"], r["unit"], exact["unit"]), location, exact["id"]))
                res = {"merged": exact["id"], "name": exact["name"]}
            else:
                cur = conn.execute(
                    "INSERT INTO inventory(name,location,qty,unit,source) VALUES(?,?,?,?,?)",
                    (r["name"], location, r["qty"], r["unit"], "shopping list"))
                res = {"added": cur.lastrowid, "name": r["name"]}
            conn.execute("DELETE FROM shopping_items WHERE id=?", (r["id"],))
            added.append({**res, "qty": r["qty"], "unit": r["unit"], "location": location})
    return {"week_start": start.isoformat(), "added": added}


@app.get("/api/summary")
def summary():
    with db() as conn:
        n_inv = conn.execute("SELECT COUNT(*) c FROM inventory WHERE qty > 0").fetchone()["c"]
        n_low = conn.execute("SELECT COUNT(*) c FROM inventory WHERE qty <= 0").fetchone()["c"]
    return {"inventory_items": n_inv, "depleted_items": n_low,
            "server_time": datetime.now(LOCAL_TZ).isoformat()}


# ---------------- static UI ----------------

app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.middleware("http")
async def no_cache_ui(request, call_next):
    """UI files change with every deploy; force browsers to revalidate (etag-matched,
    cheap on LAN) so a stale cached recipes.js can never mismatch a new index.html."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


# MCP tools reuse the existing API's business logic and SQLite database.
# Keep the initial tool surface read-only for safe scheduled planning.
from mcp_server import make_mcp_server

pantry_mcp = make_mcp_server(
    list_inventory=list_inventory,
    list_recipes=list_recipes,
    planning_candidates=planning_candidates,
    get_recipe=get_recipe,
    get_plan=get_plan,
    preferences=preferences,
    shopping_list=shopping_list,
)
# The canonical MCP URL is /mcp/ (including the trailing slash).
app.mount("/mcp", pantry_mcp.streamable_http_app())
