"""Focused regression tests for the read-only VIP migration review history."""
import ast
import sqlite3
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_history_helper():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef)
        and item.name == "get_vip_migration_history"
    )
    namespace = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace[node.name]


class VipMigrationReviewHistoryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products(id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE vip_period_selections(
                id INTEGER PRIMARY KEY, period_id INTEGER, user_id INTEGER,
                series_id INTEGER, selected_at TEXT
            );
            CREATE TABLE vip_pending_series_selections(
                id INTEGER PRIMARY KEY, period_id INTEGER, user_id INTEGER,
                series_id INTEGER, selected_at TEXT
            );
            CREATE TABLE vip_series_period_progress(
                id INTEGER PRIMARY KEY, user_id INTEGER, series_id INTEGER,
                period_id INTEGER, started_at TEXT, last_episode_id INTEGER
            );
            CREATE TABLE vip_subscription_periods(
                id INTEGER PRIMARY KEY, user_id INTEGER, start_date TEXT, end_date TEXT,
                quota_total INTEGER, source TEXT, order_id INTEGER
            );
        """)
        self.get_history = load_history_helper()

    def tearDown(self):
        self.db.close()

    def test_returns_confirmed_pending_and_delivery_progress_for_target_user(self):
        self.db.executemany(
            "INSERT INTO products(id,name) VALUES(?,?)",
            [(10, "سریال الف"), (20, "سریال ب")],
        )
        self.db.execute(
            "INSERT INTO vip_period_selections VALUES(1,101,7,10,'2026-01-02T10:00:00+00:00')"
        )
        self.db.execute(
            "INSERT INTO vip_pending_series_selections VALUES(2,102,7,20,'2026-02-03T11:00:00+00:00')"
        )
        self.db.execute(
            "INSERT INTO vip_series_period_progress VALUES(3,7,10,101,'2026-01-02T10:05:00+00:00',501)"
        )
        self.db.execute(
            "INSERT INTO vip_subscription_periods VALUES(101,7,'2026-01-01T00:00:00+00:00','2026-02-01T00:00:00+00:00',3,'purchase',55)"
        )
        # A different user's rows must never leak into this customer's report.
        self.db.execute(
            "INSERT INTO vip_period_selections VALUES(4,999,8,10,'2026-03-01T00:00:00+00:00')"
        )

        result = self.get_history(self.db, 7)

        self.assertEqual(len(result["periods"]), 1)
        self.assertEqual(result["periods"][0]["id"], 101)
        self.assertEqual(result["periods"][0]["confirmed_count"], 1)
        self.assertEqual(result["periods"][0]["pending_count"], 0)
        self.assertEqual(result["periods"][0]["progress_count"], 1)
        self.assertEqual(result["periods"][0]["remaining_quota"], 2)
        self.assertEqual(len(result["confirmed"]), 1)
        self.assertEqual(result["confirmed"][0]["period_id"], 101)
        self.assertEqual(result["confirmed"][0]["series_name"], "سریال الف")
        self.assertEqual(len(result["pending"]), 1)
        self.assertEqual(result["pending"][0]["period_id"], 102)
        self.assertEqual(result["pending"][0]["series_name"], "سریال ب")
        self.assertEqual(len(result["progress"]), 1)
        self.assertEqual(result["progress"][0]["last_episode_id"], 501)

    def test_missing_series_name_uses_stable_id_fallback(self):
        self.db.execute(
            "INSERT INTO vip_period_selections VALUES(1,101,7,404,'2026-01-02T10:00:00+00:00')"
        )

        result = self.get_history(self.db, 7)

        self.assertEqual(result["confirmed"][0]["series_name"], "سریال #404")
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["progress"], [])

    def test_empty_history_returns_three_empty_collections(self):
        self.assertEqual(
            self.get_history(self.db, 7),
            {"periods": [], "confirmed": [], "pending": [], "progress": []},
        )


if __name__ == "__main__":
    unittest.main()
