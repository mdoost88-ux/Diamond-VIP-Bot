"""Focused regression tests for pure VIP/date helpers in main.py.

The bot module performs database initialization and Telegram startup at import time,
so these tests compile only the named pure/helper functions from its AST.
"""
import ast
import sqlite3
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "main.py"
FUNCTIONS = {
    "parse_date",
    "now",
    "stamp",
    "record_vip_subscription_period",
    "queue_vip_series_entry",
    "_jalali_to_gregorian",
    "_gregorian_to_jalali",
    "_as_datetime",
    "_persian_digits",
    "_receipt_date_bound",
    "format_jalali_date",
    "format_jalali_datetime",
    "current_vip_period",
    "vip_migration_access_blocked",
    "incomplete_series_uploads",
    "series_ready_to_complete",
    "subscription_is_valid",
    "current_vip_user_ids",
    "vip_selection_quota",
    "vip_selected_series",
    "vip_series_is_selected",
}


def load_helpers():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    selected = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in FUNCTIONS
    ]
    found = {node.name for node in selected}
    missing = FUNCTIONS - found
    if missing:
        raise AssertionError(f"Helper functions missing from main.py: {sorted(missing)}")
    namespace = {
        "datetime": datetime,
        "timezone": timezone,
        "timedelta": timedelta,
        "sqlite3": sqlite3,
    }
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


HELPERS = load_helpers()


class VipPeriodTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE subscriptions (
                user_id INTEGER PRIMARY KEY,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                status TEXT NOT NULL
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
            CREATE TABLE vip_period_selections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                selected_at TEXT NOT NULL,
                UNIQUE(period_id, series_id)
            );
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                parent_id INTEGER,
                planned_episode_count INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                deleted_at TEXT,
                file_id TEXT,
                source_chat_id INTEGER,
                source_message_id INTEGER
            );
            CREATE TABLE series_completion (series_id INTEGER PRIMARY KEY);
            CREATE TABLE episode_batch_sessions (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE episode_batch_items (
                id INTEGER PRIMARY KEY,
                session_id INTEGER NOT NULL,
                source_chat_id INTEGER,
                source_message_id INTEGER
            );
            CREATE TABLE vip_deliveries (
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                sent_at TEXT,
                error TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                retry_at TEXT,
                created_at TEXT,
                PRIMARY KEY(user_id,product_id)
            );
        """)
        # Function objects keep the globals dictionary used at compile time.
        # Rebind its database handle for this isolated in-memory test case.
        HELPERS["db"] = self.db
        self.ns = HELPERS

    def tearDown(self):
        self.db.close()

    def add_period(self, start, end, quota=6):
        cur = self.db.execute(
            "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at) "
            "VALUES(7,?,?,?,?)",
            (start, end, quota, start),
        )
        self.db.commit()
        return cur.lastrowid

    def test_incomplete_series_counts_uploaded_and_queued_episodes(self):
        self.db.execute("INSERT INTO products(id,name,category,planned_episode_count) VALUES(100,'سریال الف','series',55)")
        self.db.executemany(
            "INSERT INTO products(id,name,category,parent_id,file_id,active) VALUES(?,?,?,?,?,1)",
            [(i, f"قسمت {i}", "episode", 100, f"file-{i}") for i in range(1, 36)],
        )
        self.db.commit()
        rows = self.ns["incomplete_series_uploads"]()
        self.assertEqual(rows[0]["received_count"], 35)
        self.assertEqual(rows[0]["planned_count"] - rows[0]["received_count"], 20)
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(1,100,'collecting')")
        self.db.executemany(
            "INSERT INTO episode_batch_items(id,session_id,source_chat_id,source_message_id) VALUES(?,?,?,?)",
            [(i, 1, 500, i) for i in range(36, 41)],
        )
        self.db.commit()
        rows = self.ns["incomplete_series_uploads"]()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["received_count"], 40)
        self.assertEqual(rows[0]["planned_count"], 55)

    def test_fully_uploaded_series_waits_for_completion_declaration(self):
        self.db.execute("INSERT INTO products(id,name,category,planned_episode_count) VALUES(100,'سریال ب','series',3)")
        self.db.executemany(
            "INSERT INTO products(id,name,category,parent_id,file_id,active) VALUES(?,?,?,?,?,1)",
            [(i, f"قسمت {i}", "episode", 100, f"file-{i}") for i in range(1, 4)],
        )
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(2,100,'collecting')")
        self.db.commit()
        rows = self.ns["series_ready_to_complete"]()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["received_count"], 3)
        self.db.execute("INSERT INTO series_completion(series_id) VALUES(100)")
        self.db.commit()
        self.assertEqual(self.ns["series_ready_to_complete"](), [])

    def test_unresolved_legacy_migration_review_blocks_vip_access(self):
        self.add_period("2026-01-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'active')",
            ("2026-01-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
        )
        self.db.execute(
            "INSERT INTO vip_migration_review(user_id,reason,detected_at,blocks_access) VALUES(7,?,?,1)",
            ("ambiguous_legacy_subscription_history", "2026-01-01T00:00:00+00:00"),
        )
        self.db.commit()
        at_time = datetime(2026, 2, 1, tzinfo=timezone.utc)
        self.assertFalse(self.ns["subscription_is_valid"](7, at_time))
        self.assertEqual(self.ns["current_vip_user_ids"](at_time), [])

    def test_gap_between_two_periods_is_not_vip_access(self):
        self.add_period("2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00")
        self.add_period("2026-03-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'active')",
            ("2026-01-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
        )
        self.db.commit()

        self.assertTrue(self.ns["subscription_is_valid"](
            7, datetime(2026, 1, 15, tzinfo=timezone.utc)))
        self.assertFalse(self.ns["subscription_is_valid"](
            7, datetime(2026, 2, 15, tzinfo=timezone.utc)))
        self.assertTrue(self.ns["subscription_is_valid"](
            7, datetime(2026, 3, 15, tzinfo=timezone.utc)))

    def test_early_renewal_does_not_disable_the_current_period(self):
        self.add_period("2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00")
        self.add_period("2026-03-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00")
        # The aggregate row now points at the future renewal period, as the
        # purchase flow does after an early renewal.
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'active')",
            ("2026-03-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
        )
        self.db.commit()

        current = datetime(2026, 1, 15, tzinfo=timezone.utc)
        gap = datetime(2026, 2, 15, tzinfo=timezone.utc)
        self.assertTrue(self.ns["subscription_is_valid"](7, current))
        self.assertEqual(self.ns["current_vip_user_ids"](current), [7])
        self.assertFalse(self.ns["subscription_is_valid"](7, gap))
        self.assertEqual(self.ns["current_vip_user_ids"](gap), [])

    def test_active_vip_user_list_excludes_gaps_between_periods(self):
        self.add_period("2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00")
        self.add_period("2026-03-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'active')",
            ("2026-01-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
        )
        self.db.commit()

        gap = datetime(2026, 2, 15, tzinfo=timezone.utc)
        active = datetime(2026, 3, 15, tzinfo=timezone.utc)
        self.assertEqual(self.ns["current_vip_user_ids"](gap), [])
        self.assertEqual(self.ns["current_vip_user_ids"](active), [7])

    def test_unresolved_legacy_review_blocks_raw_period_lookup(self):
        self.add_period("2026-01-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'active')",
            ("2026-01-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00"),
        )
        self.db.execute(
            "INSERT INTO vip_migration_review(user_id,reason,detected_at,blocks_access) VALUES(7,?,?,1)",
            ("ambiguous_legacy_subscription_history", "2026-01-01T00:00:00+00:00"),
        )
        self.db.commit()
        at_time = datetime(2026, 2, 1, tzinfo=timezone.utc)
        self.assertTrue(self.ns["vip_migration_access_blocked"](7))
        self.assertIsNone(self.ns["current_vip_period"](7, at_time))
        self.assertFalse(self.ns["subscription_is_valid"](7, at_time))

    def test_expired_status_does_not_erase_historical_period_record(self):
        period_id = self.add_period(
            "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'expired')",
            ("2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00"),
        )
        self.db.commit()

        historical = self.ns["current_vip_period"](
            7, datetime(2026, 1, 15, tzinfo=timezone.utc))
        self.assertIsNotNone(historical)
        self.assertEqual(historical["id"], period_id)
        self.assertFalse(self.ns["subscription_is_valid"](
            7, datetime(2026, 1, 15, tzinfo=timezone.utc)))

    def test_quota_and_selected_series_are_isolated_per_period(self):
        first = self.add_period(
            "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00", quota=6)
        self.add_period(
            "2026-03-01T00:00:00+00:00", "2026-04-01T00:00:00+00:00", quota=9)
        self.db.executemany(
            "INSERT INTO vip_period_selections(period_id,user_id,series_id,selected_at) VALUES(?,?,?,?)",
            [(first, 7, 101, "2026-01-05T00:00:00+00:00"),
             (first, 7, 102, "2026-01-06T00:00:00+00:00")],
        )
        self.db.commit()

        at_first = datetime(2026, 1, 15, tzinfo=timezone.utc)
        at_second = datetime(2026, 3, 15, tzinfo=timezone.utc)
        self.assertEqual(self.ns["vip_selection_quota"](7, at_first), 4)
        self.assertEqual(self.ns["vip_selected_series"](7, at_first), {101, 102})
        self.assertEqual(self.ns["vip_selection_quota"](7, at_second), 9)
        self.assertEqual(self.ns["vip_selected_series"](7, at_second), set())
        self.assertTrue(self.ns["vip_series_is_selected"](7, 101, at_first))
        self.assertFalse(self.ns["vip_series_is_selected"](7, 101, at_second))
        self.assertEqual(first, 1)

    def test_new_period_selection_requeues_a_previously_sent_series_link(self):
        self.db.execute(
            "INSERT INTO vip_deliveries(user_id,product_id,status,sent_at,error,retry_count,retry_at,created_at) "
            "VALUES(7,101,'sent','2026-01-10','old failure',4,'2026-01-11','2026-01-01')")
        self.db.commit()

        self.ns["queue_vip_series_entry"](7, 101)
        row = self.db.execute(
            "SELECT status,sent_at,error,retry_count,retry_at FROM vip_deliveries "
            "WHERE user_id=7 AND product_id=101"
        ).fetchone()
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["sent_at"])
        self.assertIsNone(row["error"])
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["retry_at"])
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM vip_deliveries WHERE user_id=7 AND product_id=101").fetchone()[0],
            1)

    def test_subscription_months_create_three_independent_quota_slots_each(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        end = datetime(2027, 1, 1, tzinfo=timezone.utc)
        for user_id, months in [(21, 1), (22, 2), (23, 3), (24, 12)]:
            self.ns["record_vip_subscription_period"](
                user_id, start, end, months, source="test")
        quotas = [
            row["quota_total"] for row in self.db.execute(
                "SELECT quota_total FROM vip_subscription_periods ORDER BY user_id"
            ).fetchall()
        ]
        self.assertEqual(quotas, [3, 6, 9, 36])

    def test_period_boundaries_are_start_inclusive_end_exclusive(self):
        self.add_period("2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00")
        self.assertIsNotNone(self.ns["current_vip_period"](
            7, datetime(2026, 1, 1, tzinfo=timezone.utc)))
        self.assertIsNone(self.ns["current_vip_period"](
            7, datetime(2026, 2, 1, tzinfo=timezone.utc)))


class JalaliDateTests(unittest.TestCase):
    def test_nowruz_conversion_anchors(self):
        convert = HELPERS["_gregorian_to_jalali"]
        self.assertEqual(convert(2024, 3, 20), (1403, 1, 1))
        self.assertEqual(convert(2025, 3, 21), (1404, 1, 1))
        self.assertEqual(convert(2026, 3, 21), (1405, 1, 1))

    def test_jalali_to_gregorian_round_trip_anchors(self):
        convert = HELPERS["_jalali_to_gregorian"]
        self.assertEqual(convert(1403, 1, 1).date().isoformat(), "2024-03-20")
        self.assertEqual(convert(1404, 1, 1).date().isoformat(), "2025-03-21")

    def test_datetime_formatter_preserves_time_and_uses_persian_digits(self):
        formatted = HELPERS["format_jalali_datetime"](
            "2024-03-20T14:05:00+00:00")
        self.assertEqual(formatted, "۱۴۰۳/۰۱/۰۱ ۱۷:۳۵")

    def test_jalali_receipt_filter_converts_start_and_inclusive_end(self):
        start = HELPERS["_receipt_date_bound"]("۱۴۰۳/۰۱/۰۱")
        end = HELPERS["_receipt_date_bound"]("۱۴۰۳/۰۱/۰۱", end=True)
        self.assertEqual(start, "2024-03-20T00:00:00+00:00")
        self.assertEqual(end, "2024-03-20T23:59:59.999999+00:00")

    def test_jalali_leap_year_end_of_esfand(self):
        convert = HELPERS["_gregorian_to_jalali"]
        self.assertEqual(convert(2025, 3, 20), (1403, 12, 30))
        reverse = HELPERS["_jalali_to_gregorian"]
        self.assertEqual(reverse(1403, 12, 30).date().isoformat(), "2025-03-20")


if __name__ == "__main__":
    unittest.main()
