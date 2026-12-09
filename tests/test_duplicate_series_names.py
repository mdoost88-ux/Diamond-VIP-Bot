"""Regression tests for duplicate series-name normalization."""
import ast
import sqlite3
import unicodedata
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_helpers(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {"_normalize_series_name", "_find_duplicate_series"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    if {n.name for n in nodes} != wanted:
        raise AssertionError("Duplicate series-name helpers are missing")
    ns = {"db": db, "unicodedata": unicodedata}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns


class DuplicateSeriesNameTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, name TEXT, category TEXT, deleted_at TEXT
            )
        """)
        self.helpers = load_helpers(self.db)

    def tearDown(self):
        self.db.close()

    def test_normalizes_persian_zwnj_and_spacing(self):
        normalize = self.helpers["_normalize_series_name"]
        self.assertEqual(normalize("شهر زاد"), normalize("شهر‌زاد"))
        self.assertEqual(normalize("  شهرزاد  "), normalize("شهرزاد"))

    def test_normalizes_arabic_persian_letter_variants(self):
        normalize = self.helpers["_normalize_series_name"]
        self.assertEqual(normalize("كريم"), normalize("کریم"))
        self.assertEqual(normalize("علي"), normalize("علی"))

    def test_finds_duplicate_active_series(self):
        self.db.execute(
            "INSERT INTO products(id,name,category,deleted_at) VALUES(1,?,'series',NULL)",
            ("شهر‌زاد",),
        )
        self.db.commit()
        found = self.helpers["_find_duplicate_series"]("شهر زاد")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 1)

    def test_ignores_deleted_series(self):
        self.db.execute(
            "INSERT INTO products(id,name,category,deleted_at) VALUES(1,?,'series','2026-01-01')",
            ("شهرزاد",),
        )
        self.db.commit()
        self.assertIsNone(self.helpers["_find_duplicate_series"]("شهرزاد"))

    def test_does_not_match_episode_with_same_name(self):
        self.db.execute(
            "INSERT INTO products(id,name,category,deleted_at) VALUES(1,?,'episode',NULL)",
            ("شهرزاد",),
        )
        self.db.commit()
        self.assertIsNone(self.helpers["_find_duplicate_series"]("شهرزاد"))


if __name__ == "__main__":
    unittest.main()
