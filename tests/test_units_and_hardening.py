"""Unit-aware quantities, MCP context size, time zone, merges and import hardening."""
import gzip
import json
import os
import tempfile
import unittest
import zlib
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

_BOOT = tempfile.TemporaryDirectory()
os.environ['PANTRY_DB'] = str(Path(_BOOT.name) / 'boot.db')
import app as pantry
import units
from recipe_import import MAX_BYTES, NON_DINNER_TAGS, bounded_decompress
from fastapi.testclient import TestClient

WEEK = '2026-11-02'


class UnitTests(unittest.TestCase):
    def test_canon(self):
        for raw, want in [('Tablespoons', 'tbsp'), ('lbs.', 'lb'), ('', 'each'), ('cans', 'can'),
                          ('cloves', 'clove'), ('bunches', 'bunch'), ('pkg', 'package'), ('fl oz', 'fl oz')]:
            self.assertEqual(units.canon(raw), want, raw)

    def test_convert(self):
        self.assertAlmostEqual(units.convert(1, 'cup', 'tbsp'), 16, places=2)
        self.assertAlmostEqual(units.convert(3, 'tsp', 'tbsp'), 1, places=3)
        self.assertAlmostEqual(units.convert(16, 'oz', 'lb'), 1, places=3)
        self.assertAlmostEqual(units.convert(1, 'kg', 'g'), 1000)
        self.assertEqual(units.convert(2, 'each', ''), 2)
        for a, b in [('lb', 'cup'), ('oz', 'fl oz'), ('clove', 'head'), ('can', 'each'), ('bottle', 'tbsp')]:
            self.assertIsNone(units.convert(1, a, b), (a, b))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = patch.object(pantry, 'DB_PATH', Path(self.tmp.name) / 'test.db')
        self.patcher.start(); pantry.init_db()
        self.client = TestClient(pantry.app, base_url='http://localhost:8080')

    def tearDown(self):
        self.client.close(); self.patcher.stop(); self.tmp.cleanup()

    def recipe(self, name, ingredients, **kw):
        body = {'name': name, 'kind': 'weeknight', 'minutes': 30, 'servings': 4,
                'protein_per_serving': 35, 'ingredients': ingredients, 'steps': 'cook', **kw}
        return self.client.post('/api/recipes', json=body).json()['added']

    def inventory(self):
        return {r['name']: r for r in self.client.get('/api/inventory').json()}


class UnitAwareApiTests(Base):
    def test_gaps_sum_compatible_units_and_convert_stock(self):
        a = self.recipe('Unit A', [{'name': 'olive oil', 'qty': 2, 'unit': 'tbsp'},
                                   {'name': 'rice', 'qty': 1, 'unit': 'cup'}])
        b = self.recipe('Unit B', [{'name': 'olive oil', 'qty': 0.25, 'unit': 'cup'},
                                   {'name': 'garlic', 'qty': 2, 'unit': 'cloves'}])
        self.client.post('/api/plan', json={'date': '2026-11-02', 'recipe_id': a})
        self.client.post('/api/plan', json={'date': '2026-11-03', 'recipe_id': b})
        self.client.post('/api/inventory', json={'name': 'olive oil', 'qty': 1, 'unit': 'tbsp'})
        self.client.post('/api/inventory', json={'name': 'rice', 'qty': 2, 'unit': 'lb'})   # weight vs cup
        items = {i['item']: i for i in self.client.get(f'/api/shoppinglist?week_start={WEEK}').json()['items']}
        # 2 tbsp + 1/4 cup = 6 tbsp; 1 tbsp in stock -> buy 5 tbsp (not "2.25 - 1")
        self.assertEqual((items['olive oil']['need_total'], items['olive oil']['have'],
                          items['olive oil']['buy'], items['olive oil']['unit']), (6.0, 1.0, 5.0, 'tbsp'))
        self.assertNotIn('rice', items)          # stocked in an incomparable unit: assumed covered
        self.assertEqual(items['garlic']['buy'], 2)

    def test_cook_converts_and_never_mixes_units(self):
        rid = self.recipe('Cook Units', [{'name': 'chicken thighs', 'qty': 24, 'unit': 'oz'},
                                         {'name': 'soy sauce', 'qty': 3, 'unit': 'tbsp'},
                                         {'name': 'honey', 'qty': 2, 'unit': 'tbsp'}])
        self.client.post('/api/inventory', json={'name': 'chicken thighs', 'qty': 2, 'unit': 'lb'})
        self.client.post('/api/inventory', json={'name': 'soy sauce', 'qty': 1, 'unit': 'bottle'})
        pid = self.client.post('/api/plan', json={'date': WEEK, 'recipe_id': rid}).json()['added']
        res = self.client.post(f'/api/plan/{pid}/cook').json()
        inv = self.inventory()
        self.assertAlmostEqual(inv['chicken thighs']['qty'], 0.5, places=3)   # 2 lb - 24 oz
        self.assertEqual(inv['soy sauce']['qty'], 1)                           # bottle untouched
        self.assertTrue(any(d['used'] == 'soy sauce' and d['qty'] is None for d in res['deducted']))
        self.assertEqual([(s['item'], s['still_needed'], s['unit']) for s in res['shortages']],
                         [('honey', 2.0, 'tbsp')])

    def test_add_item_merges_only_comparable_units(self):
        self.client.post('/api/inventory', json={'name': 'milk', 'qty': 1, 'unit': 'gallon', 'location': 'fridge'})
        self.client.post('/api/inventory', json={'name': 'milk', 'qty': 2, 'unit': 'quart'})
        self.client.post('/api/inventory', json={'name': 'milk', 'qty': 1, 'unit': 'can'})
        rows = [r for r in self.client.get('/api/inventory').json() if r['name'] == 'milk']
        by_unit = {r['unit']: r for r in rows}
        self.assertAlmostEqual(by_unit['gallon']['qty'], 1.5, places=3)
        self.assertEqual(by_unit['gallon']['location'], 'fridge')   # no location given: kept
        self.assertEqual(by_unit['can']['qty'], 1)

    def test_receipt_merge_keeps_location_unless_given(self):
        self.client.post('/api/inventory', json={'name': 'peas', 'qty': 1, 'unit': 'bag', 'location': 'freezer'})
        self.client.post('/api/receipt', json={'items': [{'name': 'peas', 'qty': 1, 'unit': 'bag'}]})
        self.assertEqual(self.inventory()['peas']['location'], 'freezer')
        self.client.post('/api/receipt', json={'items': [{'name': 'peas', 'qty': 1, 'unit': 'bag', 'location': 'pantry'}]})
        self.assertEqual(self.inventory()['peas']['location'], 'pantry')

    def test_purchase_converts_and_keeps_location(self):
        self.client.post('/api/inventory', json={'name': 'ground beef', 'qty': 1, 'unit': 'lb', 'location': 'freezer'})
        sid = self.client.post(f'/api/shopping?week_start={WEEK}',
                               json={'name': 'ground beef', 'qty': 8, 'unit': 'oz'}).json()['added']
        self.client.patch(f'/api/shopping/{sid}', json={'checked': True})
        self.client.post(f'/api/shopping/purchase?week_start={WEEK}')
        beef = self.inventory()['ground beef']
        self.assertAlmostEqual(beef['qty'], 1.5, places=3)
        self.assertEqual((beef['unit'], beef['location']), ('lb', 'freezer'))


class PlanningContextTests(Base):
    def test_mcp_context_is_compact_and_ranked(self):
        tool = pantry.pantry_mcp._tool_manager.get_tool('get_planning_context').fn
        ctx = tool(WEEK, 5)
        self.assertNotIn('recipes', ctx)
        cands = ctx['candidates']
        self.assertEqual(len(cands), 5)
        self.assertEqual([c['score'] for c in cands], sorted((c['score'] for c in cands), reverse=True))
        for c in cands:
            self.assertNotIn('ingredients', c)
            self.assertNotIn('metadata', c)
            self.assertTrue(set(c['fits']) <= {'weeknight', 'weekend'})
        self.assertLess(len(json.dumps(tool(WEEK))), 60_000)

    def test_candidates_exclude_non_dinner_and_flag_recent(self):
        rid = self.recipe('Pancake Stack', [], tags=['breakfast'])
        ids = {c['id'] for c in pantry.planning_candidates(WEEK, 200)}
        self.assertNotIn(rid, ids)
        some = pantry.planning_candidates(WEEK, 1)[0]
        self.client.post('/api/plan', json={'date': '2026-10-20', 'recipe_id': some['id']})
        again = next(c for c in pantry.planning_candidates(WEEK, 200) if c['id'] == some['id'])
        self.assertTrue(again['recently_cooked'])

    def test_recent_window_is_relative_to_planned_week(self):
        rid = self.recipe('Old Favourite', [])
        self.client.post('/api/plan', json={'date': '2026-01-10', 'recipe_id': rid})
        with pantry.db() as conn:
            self.assertIn(rid, pantry.recent_recipe_ids(conn, date(2026, 1, 26)))
            self.assertNotIn(rid, pantry.recent_recipe_ids(conn, date(2026, 11, 2)))
            self.assertNotIn(rid, pantry.recent_recipe_ids(conn, date(2026, 1, 5)))  # after the week: not "recent"

    def test_recipe_details_tool_drops_raw_source(self):
        rid = self.recipe('Detail Me', [{'name': 'tofu', 'qty': 1, 'unit': 'lb'}],
                          metadata={'raw_jsonld': {'x': 1}, 'reviews': ['r'], 'description': 'd'})
        out = pantry.pantry_mcp._tool_manager.get_tool('get_recipe_details').fn(rid)
        self.assertEqual(out['metadata'], {'description': 'd'})
        self.assertEqual(out['ingredients'][0]['name'], 'tofu')


class HardeningTests(Base):
    def test_today_uses_household_time_zone(self):
        late_sunday_utc = datetime(2026, 11, 9, 2, 30, tzinfo=ZoneInfo('UTC'))  # Sun 21:30 in New York
        class FakeDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return late_sunday_utc.astimezone(tz) if tz else late_sunday_utc.replace(tzinfo=None)
        with patch.object(pantry, 'datetime', FakeDatetime), \
                patch.object(pantry, 'LOCAL_TZ', ZoneInfo('America/New_York')):
            self.assertEqual(pantry.week_param(None), date(2026, 11, 2))
        with patch.object(pantry, 'datetime', FakeDatetime), patch.object(pantry, 'LOCAL_TZ', ZoneInfo('UTC')):
            self.assertEqual(pantry.week_param(None), date(2026, 11, 9))

    def test_wal_mode(self):
        with pantry.db() as conn:
            self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')

    def test_bounded_decompress(self):
        page = b'<html>' + b'a' * 1000 + b'</html>'
        self.assertEqual(bounded_decompress(gzip.compress(page)), page)
        self.assertEqual(bounded_decompress(zlib.compress(page)), page)
        bomb = gzip.compress(b'\0' * (MAX_BYTES + 10))
        self.assertLess(len(bomb), 100_000)
        with self.assertRaises(ValueError):
            bounded_decompress(bomb)

    def test_shared_non_dinner_list(self):
        import import_nyt
        self.assertIs(import_nyt.NON_DINNER_CATS, NON_DINNER_TAGS)
        self.assertTrue({'dessert', 'side dish', 'side dishes', 'brunch', 'baking'} <= NON_DINNER_TAGS)


if __name__ == '__main__':
    unittest.main()
