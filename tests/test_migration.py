"""Regression test for the real legacy VIP-period migration block."""
import ast
import sqlite3
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def run_actual_migration(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    start = next(
        i for i, node in enumerate(tree.body)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "_legacy_subs" for t in node.targets)
    )
    end = next(
        i for i in range(start, len(tree.body))
        if isinstance(tree.body[i], ast.Expr)
        and isinstance(tree.body[i].value, ast.Call)
        and isinstance(tree.body[i].value.func, ast.Attribute)
        and isinstance(tree.body[i].value.func.value, ast.Name)
        and tree.body[i].value.func.value.id == "db"
        and tree.body[i].value.func.attr == "commit"
    )

    def parse_date(value):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def stamp(value=None):
        return (value or datetime.now(timezone.utc)).isoformat()

    namespace = {
        "db": db,
        "parse_date": parse_date,
        "stamp": stamp,
        "now": lambda: datetime.now(timezone.utc),
        # The function must not need this when a user's ledger already exists.
        "add_calendar_months": lambda *_: (_ for _ in ()).throw(
            AssertionError("migration attempted to create an aggregate VIP period")),
    }
    exec(compile(ast.Module(body=tree.body[start:end + 1], type_ignores=[]),
                 str(SOURCE), "exec"), namespace)


class LegacyMigrationTests(unittest.TestCase):
    def test_existing_periods_are_not_replaced_by_aggregate_subscription(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE subscriptions (
                user_id INTEGER PRIMARY KEY,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE vip_subscription_periods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                quota_total INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'purchase',
                order_id INTEGER
            );
            CREATE TABLE vip_series_selections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                period_id INTEGER NOT NULL DEFAULT 0,
                selected_at TEXT NOT NULL,
                subscription_end TEXT NOT NULL
            );
            CREATE TABLE vip_period_selections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                selected_at TEXT NOT NULL,
                UNIQUE(period_id, series_id)
            );
        """)
        try:
            now = datetime.now(timezone.utc)
            old_start = (now - timedelta(days=100)).isoformat()
            old_end = (now - timedelta(days=70)).isoformat()
            active_start = (now - timedelta(days=20)).isoformat()
            active_end = (now + timedelta(days=10)).isoformat()

            old_id = db.execute(
                "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at) "
                "VALUES(7,?,?,3,?)", (old_start, old_end, old_start)).lastrowid
            active_id = db.execute(
                "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at) "
                "VALUES(7,?,?,6,?)", (active_start, active_end, active_start)
            ).lastrowid
            # Legacy aggregate row spans both real periods and the gap between them.
            db.execute(
                "INSERT INTO subscriptions VALUES(7,?,?, 'active')",
                (old_start, active_end))
            db.execute(
                "INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) "
                "VALUES(7,101,0,?,?)", (active_start, active_end))
            # A selection already associated with an older period must stay there.
            db.execute(
                "INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) "
                "VALUES(7,102,?,?,?)", (old_id, old_start, old_end))
            db.commit()

            run_actual_migration(db)
            count_after_first = db.execute(
                "SELECT COUNT(*) FROM vip_subscription_periods WHERE user_id=7").fetchone()[0]
            selection = db.execute(
                "SELECT period_id FROM vip_period_selections WHERE user_id=7 AND series_id=101"
            ).fetchone()
            historical_selection = db.execute(
                "SELECT period_id FROM vip_period_selections WHERE user_id=7 AND series_id=102"
            ).fetchone()

            run_actual_migration(db)
            count_after_second = db.execute(
                "SELECT COUNT(*) FROM vip_subscription_periods WHERE user_id=7").fetchone()[0]

            self.assertEqual(count_after_first, 2)
            self.assertEqual(count_after_second, 2)
            self.assertIsNotNone(selection)
            self.assertEqual(selection["period_id"], active_id)
            self.assertIsNotNone(historical_selection)
            self.assertEqual(historical_selection["period_id"], old_id)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
