"""Regression test for the real legacy VIP-period migration block."""
import ast
import calendar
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

    def add_calendar_months(value, months):
        month_index = value.month - 1 + months
        year = value.year + month_index // 12
        month = month_index % 12 + 1
        day = min(value.day, calendar.monthrange(year, month)[1])
        return value.replace(year=year, month=month, day=day)

    class TestLog:
        @staticmethod
        def warning(*_args, **_kwargs):
            pass

    namespace = {
        "db": db,
        "parse_date": parse_date,
        "stamp": stamp,
        "now": lambda: datetime.now(timezone.utc),
        "add_calendar_months": add_calendar_months,
        "log": TestLog(),
    }
    exec(compile(ast.Module(body=tree.body[start:end + 1], type_ignores=[]),
                 str(SOURCE), "exec"), namespace)


class LegacyMigrationTests(unittest.TestCase):
    def test_ambiguous_aggregate_subscription_is_quarantined_not_fabricated(self):
        db = self._legacy_db()
        try:
            now = datetime.now(timezone.utc)
            start = (now - timedelta(days=120)).isoformat()
            end = (now + timedelta(days=60)).isoformat()
            db.execute("INSERT INTO subscriptions VALUES(8,?,?, 'active')", (start, end))
            db.execute("INSERT INTO orders VALUES(1,8,-2,'approved',?)", (start,))
            db.execute("INSERT INTO orders VALUES(2,8,-4,'approved',?)", ((now - timedelta(days=20)).isoformat(),))
            db.commit()

            run_actual_migration(db)

            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM vip_subscription_periods WHERE user_id=8"
            ).fetchone()[0], 0)
            review = db.execute(
                "SELECT reason,blocks_access FROM vip_migration_review WHERE user_id=8"
            ).fetchone()
            self.assertIsNotNone(review)
            self.assertEqual(review["reason"], "ambiguous_legacy_subscription_history")
            self.assertEqual(review["blocks_access"], 1)
        finally:
            db.close()

    def test_single_matching_approved_order_reconstructs_one_period(self):
        db = self._legacy_db()
        try:
            start_dt = datetime(2026, 1, 15, tzinfo=timezone.utc)
            end_dt = datetime(2026, 3, 15, tzinfo=timezone.utc)
            db.execute("INSERT INTO subscriptions VALUES(9,?,?, 'active')",
                       (start_dt.isoformat(), end_dt.isoformat()))
            db.execute("INSERT INTO orders VALUES(3,9,-2,'approved',?)", (start_dt.isoformat(),))
            db.commit()

            run_actual_migration(db)

            period = db.execute(
                "SELECT start_date,end_date,quota_total,order_id FROM vip_subscription_periods WHERE user_id=9"
            ).fetchone()
            self.assertIsNotNone(period)
            self.assertEqual(period["quota_total"], 6)
            self.assertEqual(period["order_id"], 3)
            self.assertIsNone(db.execute(
                "SELECT 1 FROM vip_migration_review WHERE user_id=9"
            ).fetchone())
        finally:
            db.close()

    @staticmethod
    def _legacy_db():
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE subscriptions(user_id INTEGER PRIMARY KEY,start_date TEXT NOT NULL,end_date TEXT NOT NULL,status TEXT NOT NULL);
            CREATE TABLE orders(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL,product_id INTEGER NOT NULL,status TEXT NOT NULL,created TEXT NOT NULL);
            CREATE TABLE admin_logs(id INTEGER PRIMARY KEY,action TEXT NOT NULL,details TEXT);
            CREATE TABLE vip_subscription_periods(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,start_date TEXT NOT NULL,end_date TEXT NOT NULL,quota_total INTEGER NOT NULL,created_at TEXT NOT NULL,source TEXT NOT NULL DEFAULT 'migration',order_id INTEGER);
            CREATE TABLE vip_series_selections(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,series_id INTEGER NOT NULL,period_id INTEGER NOT NULL DEFAULT 0,selected_at TEXT NOT NULL,subscription_end TEXT NOT NULL);
            CREATE TABLE vip_period_selections(id INTEGER PRIMARY KEY AUTOINCREMENT,period_id INTEGER NOT NULL,user_id INTEGER NOT NULL,series_id INTEGER NOT NULL,selected_at TEXT NOT NULL,UNIQUE(period_id,series_id));
            CREATE TABLE vip_series_progress(user_id INTEGER NOT NULL,series_id INTEGER NOT NULL,started_at TEXT NOT NULL,last_episode_id INTEGER,PRIMARY KEY(user_id,series_id));
            CREATE TABLE vip_series_period_progress(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER NOT NULL,series_id INTEGER NOT NULL,period_id INTEGER NOT NULL,started_at TEXT NOT NULL,last_episode_id INTEGER,UNIQUE(user_id,series_id,period_id));
            CREATE TABLE vip_migration_review(user_id INTEGER PRIMARY KEY,reason TEXT NOT NULL,detected_at TEXT NOT NULL,blocks_access INTEGER NOT NULL DEFAULT 1,resolved_at TEXT,resolved_by INTEGER,resolution_note TEXT);
        """)
        return db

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
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                created TEXT NOT NULL
            );
            CREATE TABLE admin_logs (
                id INTEGER PRIMARY KEY,
                action TEXT NOT NULL,
                details TEXT
            );
            CREATE TABLE vip_migration_review (
                user_id INTEGER PRIMARY KEY,
                reason TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                blocks_access INTEGER NOT NULL DEFAULT 1,
                resolved_at TEXT,
                resolved_by INTEGER,
                resolution_note TEXT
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
            CREATE TABLE vip_series_progress (
                user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                last_episode_id INTEGER,
                PRIMARY KEY(user_id,series_id)
            );
            CREATE TABLE vip_series_period_progress (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                period_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                last_episode_id INTEGER,
                UNIQUE(user_id,series_id,period_id)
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
            # A second unscoped legacy choice is identified by its own recorded
            # subscription_end and must map to the historical period, not the newest.
            db.execute(
                "INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) "
                "VALUES(7,103,0,?,?)", (old_start, old_end))
            # An unmatched legacy selection must never be assigned to the newest period.
            db.execute(
                "INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) "
                "VALUES(7,104,0,?,?)", ((now - timedelta(days=250)).isoformat(), "1900-01-01T00:00:00+00:00"))
            legacy_started = (now - timedelta(days=90)).isoformat()
            outside_started = (now - timedelta(days=200)).isoformat()
            db.execute(
                "INSERT INTO vip_series_progress VALUES(7,301,?,901)", (legacy_started,))
            db.execute(
                "INSERT INTO vip_series_progress VALUES(7,302,?,902)", (outside_started,))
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
            unscoped_historical_selection = db.execute(
                "SELECT period_id FROM vip_period_selections WHERE user_id=7 AND series_id=103"
            ).fetchone()
            migrated_progress = db.execute(
                "SELECT period_id,last_episode_id FROM vip_series_period_progress WHERE user_id=7 AND series_id=301"
            ).fetchone()
            unmatched_legacy = db.execute(
                "SELECT 1 FROM vip_series_progress WHERE user_id=7 AND series_id=302"
            ).fetchone()
            orphan_selection = db.execute(
                "SELECT period_id FROM vip_series_selections WHERE user_id=7 AND series_id=104"
            ).fetchone()
            nonblocking_review = db.execute(
                "SELECT blocks_access FROM vip_migration_review WHERE user_id=7"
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
            self.assertIsNotNone(unscoped_historical_selection)
            self.assertEqual(unscoped_historical_selection["period_id"], old_id)
            self.assertIsNotNone(migrated_progress)
            self.assertEqual(migrated_progress["period_id"], old_id)
            self.assertEqual(migrated_progress["last_episode_id"], 901)
            self.assertIsNotNone(unmatched_legacy)
            self.assertIsNotNone(orphan_selection)
            self.assertEqual(orphan_selection["period_id"], 0)
            self.assertIsNotNone(nonblocking_review)
            self.assertEqual(nonblocking_review["blocks_access"], 0)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM vip_series_period_progress WHERE user_id=7 AND series_id=301").fetchone()[0],
                1)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
