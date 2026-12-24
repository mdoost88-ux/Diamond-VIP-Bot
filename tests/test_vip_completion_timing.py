"""Regression tests for VIP auto-entitlement and post-expiry series grace."""
import ast
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"
PERIOD_START = "2026-12-08T10:00:00+00:00"
TEST_NOW = "2026-12-08T12:00:00+00:00"


def load_helper(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "vip_series_auto_eligible"
    )
    namespace = {
        "db": db,
        "now": lambda: datetime.fromisoformat(TEST_NOW),
        "stamp": lambda value: value.isoformat(),
        "current_vip_period": lambda user_id, at_time=None: {
            "start_date": PERIOD_START
        },
        "subscription_is_valid": lambda user_id, at_time=None: True,
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["vip_series_auto_eligible"]


class VipNewSeriesEntitlementTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            "CREATE TABLE products (id INTEGER PRIMARY KEY, category TEXT, active INTEGER, "
            "deleted_at TEXT, published_at TEXT)"
        )

    def tearDown(self):
        self.db.close()

    def publish(self, published_at):
        self.db.execute("DELETE FROM products")
        self.db.execute(
            "INSERT INTO products(id,category,active,deleted_at,published_at) "
            "VALUES(7,'series',1,NULL,?)",
            (published_at,),
        )
        self.db.commit()
        return load_helper(self.db)(42, 7)

    def test_series_published_before_subscription_start_is_not_auto_entitled(self):
        self.assertFalse(self.publish("2026-12-08T09:59:59+00:00"))

    def test_series_published_at_subscription_start_is_auto_entitled(self):
        self.assertTrue(self.publish(PERIOD_START))

    def test_series_published_during_subscription_is_auto_entitled(self):
        self.assertTrue(self.publish("2026-12-08T10:00:01+00:00"))

    def test_series_published_after_evaluation_time_is_not_auto_entitled(self):
        self.assertFalse(self.publish("2026-12-08T12:00:01+00:00"))

    def test_new_episode_does_not_auto_entitle_an_older_series(self):
        self.assertFalse(self.publish("2026-12-08T09:00:00+00:00"))

    def test_inactive_or_deleted_series_is_not_auto_entitled(self):
        self.db.execute(
            "INSERT INTO products(id,category,active,deleted_at,published_at) "
            "VALUES(8,'series',0,NULL,?)",
            ("2026-12-08T11:00:00+00:00",),
        )
        self.db.commit()
        self.assertFalse(load_helper(self.db)(42, 8))
        self.db.execute("UPDATE products SET active=1,deleted_at='2026-12-08T11:30:00+00:00' WHERE id=8")
        self.db.commit()
        self.assertFalse(load_helper(self.db)(42, 8))


class VipSeriesGraceTests(unittest.TestCase):
    def test_period_progress_preserves_auto_earned_series_without_manual_selection(self):
        db = sqlite3.connect(":memory:")
        try:
            db.execute(
                "CREATE TABLE vip_series_period_progress "
                "(user_id INTEGER, series_id INTEGER, period_id INTEGER)"
            )
            db.execute(
                "INSERT INTO vip_series_period_progress VALUES(42,7,3)"
            )
            tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
            node = next(
                item for item in tree.body
                if isinstance(item, ast.FunctionDef) and item.name == "has_vip_series_grace"
            )
            namespace = {"db": db}
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
            self.assertTrue(namespace["has_vip_series_grace"](42, 7))
            self.assertFalse(namespace["has_vip_series_grace"](42, 8))
        finally:
            db.close()



class CompletedSeriesBackfillTests(unittest.IsolatedAsyncioTestCase):
    async def test_backfill_includes_historical_periods_but_respects_period_and_review_bounds(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, name TEXT, category TEXT,
                active INTEGER, deleted_at TEXT
            );
            CREATE TABLE series_completion (
                series_id INTEGER PRIMARY KEY, completed_at TEXT
            );
            CREATE TABLE vip_subscription_periods (
                id INTEGER PRIMARY KEY, user_id INTEGER, start_date TEXT,
                end_date TEXT, quota_total INTEGER, created_at TEXT, source TEXT
            );
            CREATE TABLE vip_migration_review (
                user_id INTEGER PRIMARY KEY, blocks_access INTEGER, resolved_at TEXT
            );
            CREATE TABLE subscriptions (
                user_id INTEGER PRIMARY KEY, start_date TEXT, end_date TEXT, status TEXT
            );
            CREATE TABLE vip_deliveries (
                user_id INTEGER, product_id INTEGER, status TEXT, created_at TEXT
            );
        """)
        completion = "2026-12-08T11:00:00+00:00"
        db.execute("INSERT INTO products VALUES(7,'Test series','series',1,NULL)")
        db.execute("INSERT INTO series_completion VALUES(7,?)", (completion,))
        # Historical period covers completion although aggregate subscription is now expired.
        db.execute(
            "INSERT INTO vip_subscription_periods VALUES(1,42,'2026-12-08T10:00:00+00:00',?,3,?,'purchase')",
            ( "2026-12-08T12:00:00+00:00", completion )
        )
        db.execute(
            "INSERT INTO subscriptions VALUES(42,'2026-12-08T10:00:00+00:00','2026-12-08T12:00:00+00:00','expired')"
        )
        # A different period has already ended and must not qualify.
        db.execute(
            "INSERT INTO vip_subscription_periods VALUES(2,43,'2026-12-08T08:00:00+00:00','2026-12-08T10:59:59+00:00',3,?,'purchase')",
            (completion,)
        )
        db.execute(
            "INSERT INTO subscriptions VALUES(43,'2026-12-08T08:00:00+00:00','2026-12-08T10:59:59+00:00','expired')"
        )
        # Legacy account without a period ledger is checked against its active dates.
        db.execute(
            "INSERT INTO subscriptions VALUES(44,'2026-12-08T10:00:00+00:00','2026-12-08T12:00:00+00:00','active')"
        )
        # An unresolved legacy migration review must block the backfill.
        db.execute(
            "INSERT INTO vip_subscription_periods VALUES(3,45,'2026-12-08T10:00:00+00:00','2026-12-08T12:00:00+00:00',3,?,'purchase')",
            (completion,)
        )
        db.execute("INSERT INTO subscriptions VALUES(45,'2026-12-08T10:00:00+00:00','2026-12-08T12:00:00+00:00','active')")
        db.execute("INSERT INTO vip_migration_review VALUES(45,1,NULL)")
        db.commit()

        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "deliver_completed_series_to_active_vips"
        )
        progress = []
        deliveries = []

        async def process(_context, user_id, series_id):
            deliveries.append((user_id, series_id))
            return "sent"

        namespace = {
            "db": db,
            "parse_date": datetime.fromisoformat,
            "stamp": lambda value=None: (value or datetime.fromisoformat(completion)).isoformat(),
            "has_purchase_access": lambda user_id, product: False,
            "is_subscription_suspended": lambda user_id: False,
            "vip_series_auto_eligible": lambda user_id, series_id, at_time: user_id in (42, 44),
            "record_vip_series_start": lambda user_id, series_id, at_time=None: (
                progress.append((user_id, series_id, at_time)) or True
            ),
            "process_vip_delivery": process,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
        try:
            result = await namespace["deliver_completed_series_to_active_vips"](object(), 7)
            self.assertEqual(result, (2, 0))
            self.assertEqual(deliveries, [(42, 7), (44, 7)])
            self.assertEqual([row[0] for row in progress], [42, 44])
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM vip_deliveries").fetchone()[0], 2
            )
        finally:
            db.close()


class VipAccessTimingGateTests(unittest.TestCase):
    def access(self, auto_eligible, migration_blocked=False, grace=False):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(
            item for item in tree.body
            if isinstance(item, ast.FunctionDef) and item.name == "has_vip_access"
        )
        recorded = []
        namespace = {
            "is_admin": lambda user_id: False,
            "is_subscription_suspended": lambda user_id: False,
            "vip_migration_access_blocked": lambda user_id: migration_blocked,
            "now": lambda: datetime.fromisoformat("2026-12-08T12:00:00+00:00"),
            "subscription_is_valid": lambda user_id, at_time=None: True,
            "vip_series_is_selected": lambda user_id, series_id, at_time=None: False,
            "vip_series_earned_in_active_period": lambda user_id, series_id, at_time=None: True,
            "vip_series_auto_eligible": lambda user_id, series_id, at_time=None: auto_eligible,
            "record_vip_series_start": lambda user_id, series_id, at_time=None: recorded.append(series_id),
            "has_vip_series_grace": lambda user_id, series_id: grace,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
        product = {"category": "series", "id": 7, "active": 1, "deleted_at": None}
        result = namespace["has_vip_access"](
            42, product, datetime.fromisoformat("2026-12-08T12:00:00+00:00")
        )
        return result, recorded

    def test_completed_before_start_cannot_bypass_timing_rule_via_access_check(self):
        result, recorded = self.access(auto_eligible=False)
        self.assertFalse(result)
        self.assertEqual(recorded, [])

    def test_eligible_ongoing_or_later_completed_series_can_be_earned(self):
        result, recorded = self.access(auto_eligible=True)
        self.assertTrue(result)
        self.assertEqual(recorded, [7])

    def test_unresolved_legacy_review_blocks_even_previously_earned_grace(self):
        result, recorded = self.access(
            auto_eligible=False, migration_blocked=True, grace=True
        )
        self.assertFalse(result)
        self.assertEqual(recorded, [])



class PostExpiryPurchaseUiTests(unittest.TestCase):
    def test_grace_access_is_explained_and_permanent_purchase_remains_available(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn(
            'if has_vip_access(uid, p) and subscription_is_valid(uid, now()):',
            source
        )
        self.assertIn(
            'حق دسترسی این سریال در زمان اشتراک VIP برای شما ثبت شده است.',
            source
        )
        self.assertIn(
            'InlineKeyboardButton("💳 خرید دائمی سریال", callback_data=f"buy_{pid}")',
            source
        )
        self.assertIn(
            'InlineKeyboardButton("📥 ادامه دریافت قسمت‌ها", callback_data=f"download_all_{pid}")',
            source
        )



class EpisodeBatchArchiveRegressionTests(unittest.TestCase):
    def test_archive_lists_temporary_received_files_as_pending_episode_slots(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("FROM episode_batch_sessions s", source)
        self.assertIn("JOIN episode_batch_items i ON i.session_id=s.id", source)
        self.assertIn("s.parent_id=? AND s.status='collecting'", source)
        self.assertIn("pending_by_number.setdefault(suggested, []).append(pending)", source)
        self.assertIn("if not suggested or suggested < 1 or suggested in occupied_for_pending", source)
        self.assertIn("دریافت‌شده، در انتظار تأیید نهایی", source)
        # Already-persisted pending products are not duplicated as temporary rows.
        self.assertIn("avoid showing the same upload twice", source)



    def test_archive_query_excludes_batch_items_already_saved_as_pending_products(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn(
            "AND NOT EXISTS (",
            source
        )
        self.assertIn(
            "p.source_chat_id=i.source_chat_id",
            source
        )
        self.assertIn(
            "p.source_message_id=i.source_message_id",
            source
        )

    def test_batch_summary_counts_retained_pending_files(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn(
            '+ int(state.get("pending_saved_count", 0))',
            source
        )
        self.assertIn(
            'فایل‌های تکراری یا دارای شماره نامعتبر/اشغال‌شده',
            source
        )

    def test_cancelling_empty_waiting_slots_marks_session_cancelled(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn(
            "UPDATE episode_batch_sessions SET status='cancelled',updated_at=? WHERE id=? AND status='collecting'",
            source
        )
        self.assertIn("صف خالی لغو شد", source)


if __name__ == "__main__":
    unittest.main()
