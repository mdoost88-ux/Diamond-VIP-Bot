"""Regression tests for the per-episode series pricing helpers and migration."""
import ast
import sqlite3
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "main.py"
NAMES = {
    "ensure_column",
    "get_series_episode_base_price",
    "series_episode_count_from_counts",
    "calculate_series_total_price",
}


def load_helpers(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    selected = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in NAMES
    ]
    found = {node.name for node in selected}
    if found != NAMES:
        raise AssertionError(f"Missing pricing helpers: {sorted(NAMES - found)}")
    namespace = {"db": db}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class SeriesPricingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
        self.db.execute("CREATE TABLE products(id INTEGER PRIMARY KEY,price INTEGER NOT NULL)")
        self.db.execute("INSERT INTO products(id,price) VALUES(1,22500)")
        self.db.commit()
        self.helpers = load_helpers(self.db)

    def tearDown(self):
        self.db.close()

    def test_existing_products_migrate_to_automatic_without_changing_price(self):
        self.helpers["ensure_column"]("products", "price_mode", "TEXT NOT NULL DEFAULT 'auto'")
        row = self.db.execute("SELECT price,price_mode FROM products WHERE id=1").fetchone()
        self.assertEqual(row["price"], 22500)
        self.assertEqual(row["price_mode"], "auto")

    def test_episode_count_uses_larger_of_plan_and_uploaded_count(self):
        count = self.helpers["series_episode_count_from_counts"]
        self.assertEqual(count(50, 23), 50)
        self.assertEqual(count(0, 23), 23)
        self.assertEqual(count(None, None), 0)

    def test_total_price_is_episode_count_times_base_price(self):
        calculate = self.helpers["calculate_series_total_price"]
        self.assertEqual(calculate(12, 1500), 18000)
        self.assertEqual(calculate(12, 2000), 24000)
        with self.assertRaises(ValueError):
            calculate(12, 0)

    def test_base_price_defaults_to_1500_and_reads_saved_setting(self):
        get_base = self.helpers["get_series_episode_base_price"]
        self.assertEqual(get_base(), 1500)
        self.db.execute("INSERT INTO settings(key,value) VALUES('series_episode_base_price','2000')")
        self.db.commit()
        self.assertEqual(get_base(), 2000)


if __name__ == "__main__":
    unittest.main()
