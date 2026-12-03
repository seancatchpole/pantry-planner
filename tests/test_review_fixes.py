"""Regressions for the code-review bug fixes (matching, buckets, shopping, validation)."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_BOOT = tempfile.TemporaryDirectory()
os.environ['PANTRY_DB'] = str(Path(_BOOT.name) / 'boot.db')
import app as pantry
from fastapi.testclient import TestClient

WEEK = '2026-11-02'


class MatchingTests(unittest.TestCase):
    def test_no_substring_or_compound_false_positives(self):
        for a, b in [('egg', 'eggplant'), ('chicken', 'chicken broth'), ('lemon', 'lemon juice'),
                     ('cream', 'cream cheese'), ('pepper', 'red pepper flakes'),
                     ('olive', 'olive oil'), ('rice', 'rice vinegar'), ('oil', 'foil')]:
            self.assertFalse(pantry.similar(a, b), (a, b))

    def test_still_matches_real_variants(self):
        for a, b in [('eggs', 'egg'), ('chicken thighs', 'boneless skinless chicken thighs'),
                     ('boneless chicken thighs', 'boneless skinless chicken thighs'),
                     ('kosher salt', 'salt'), ('tomatoes', 'tomato'), ('onion', 'yellow onions'),
                     ('green onions', 'scallions, green parts only'), ('chicken', 'chicken thighs')]:
            self.assertTrue(pantry.similar(a, b), (a, b))

    def test_inventory_index_agrees_with_similar(self):
        stock = ['eggs', 'chicken', 'lemons', 'green onions']
        idx = pantry.InventoryIndex(stock)
        for name in ['egg', 'eggplant', 'chicken broth', 'lemon juice', 'scallions', 'chicken thighs']:
            self.assertEqual(idx.hit(name), any(pantry.similar(name, s) for s in stock), name)


class ProteinBucketTests(unittest.TestCase):
    def test_flavorings_do_not_add_buckets(self):
        rec = {'name': 'Chicken Tacos',
               'ingredients': [{'name': 'chili powder'}, {'name': 'fish sauce'}, {'name': 'beef broth'}]}
        self.assertEqual(pantry.protein_buckets(rec), {'chicken'})

    def test_dish_names_and_real_ingredients_still_count(self):
        self.assertEqual(pantry.protein_buckets({'name': 'Weeknight Chili', 'ingredients': []}), {'beef'})
        rec = {'name': 'Sheet-Pan Dinner', 'ingredients': [{'name': 'Italian sausages'}, {'name': 'shrimp'}]}
        self.assertEqual(pantry.protein_buckets(rec), {'pork', 'shellfish'})


class ApiFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = patch.object(pantry, 'DB_PATH', Path(self.tmp.name) / 'test.db')
        self.patcher.start(); pantry.init_db()
        self.client = TestClient(pantry.app, base_url='http://localhost:8080')
        self.rid = self.client.get('/api/recipes/options').json()[0]['id']

    def tearDown(self):
        # Fails on Windows if any endpoint leaked a connection to test.db.
        self.client.close(); self.patcher.stop(); self.tmp.cleanup()

    def test_preference_includes_count(self):
        self.client.post('/api/feedback', json={'recipe_id': self.rid, 'thumbs': 1})
        self.client.post('/api/feedback', json={'recipe_id': self.rid, 'thumbs': -1})
        pref = self.client.get('/api/preferences').json()[str(self.rid)]
        self.assertEqual((pref['ups'], pref['downs'], pref['n'], pref['score']), (1, 1, 2, 0))

    def test_regenerate_does_not_duplicate_checked_rows(self):
        self.client.post('/api/plan', json={'date': WEEK, 'recipe_id': self.rid})
        self.client.post(f'/api/shopping/generate?week_start={WEEK}')
        first = self.client.get(f'/api/shopping?week_start={WEEK}').json()['items'][0]
        self.client.patch(f"/api/shopping/{first['id']}", json={'checked': True})
        self.client.post(f'/api/shopping/generate?week_start={WEEK}')
        names = [i['name'] for i in self.client.get(f'/api/shopping?week_start={WEEK}').json()['items']]
        self.assertEqual(names.count(first['name']), 1)

    def test_manual_shopping_add_honours_query_week(self):
        self.client.post(f'/api/shopping?week_start={WEEK}', json={'name': 'milk'})
        items = self.client.get(f'/api/shopping?week_start={WEEK}').json()['items']
        self.assertEqual([i['name'] for i in items], ['milk'])

    def test_bad_week_start_is_422(self):
        for path in ['/api/plan', '/api/shoppinglist', '/api/shopping']:
            self.assertEqual(self.client.get(path + '?week_start=nope').status_code, 422, path)
        self.assertEqual(self.client.post('/api/plan/generate?week_start=nope').status_code, 422)

    def test_unknown_recipe_is_404(self):
        self.assertEqual(self.client.post('/api/plan', json={'date': WEEK, 'recipe_id': 999999}).status_code, 404)
        self.assertEqual(self.client.post('/api/feedback', json={'recipe_id': 999999, 'thumbs': 1}).status_code, 404)
        self.assertEqual(self.client.post('/api/plan', json={'date': 'tuesday', 'recipe_id': self.rid}).status_code, 422)

    def test_invalid_kind_and_location(self):
        bad = self.client.post('/api/recipes', json={'name': 'Bad Kind', 'kind': 'brunch'})
        self.assertEqual(bad.status_code, 422)
        self.assertEqual(self.client.patch(f'/api/recipes/{self.rid}', json={'kind': 'x'}).status_code, 422)
        self.assertEqual(self.client.post('/api/inventory', json={'name': 'x', 'location': 'garage'}).status_code, 422)
        self.client.post('/api/inventory', json={'name': 'peas', 'location': 'Freezer'})
        row = next(r for r in self.client.get('/api/inventory').json() if r['name'] == 'peas')
        self.assertEqual(row['location'], 'freezer')

    def test_generate_still_fills_week(self):
        filled = self.client.post(f'/api/plan/generate?week_start={WEEK}').json()['filled']
        self.assertEqual(len(filled), 7)


if __name__ == '__main__':
    unittest.main()
