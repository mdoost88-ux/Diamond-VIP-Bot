"""Regression tests for VIP auto-delivery eligibility at subscription/completion boundaries."""
import ast
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_helpers(db, period=None, subscription_valid=True):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [
        next(
            item for item in tree.body
            if isinstance(item, ast.FunctionDef) and item.name == name
        )
        for name in ("vip_series_earned_in_active_period", "vip_series_auto_eligible")
    ]
    def current_period(user_id, at_time=None):
        if period is None:
            return None
        start = datetime.fromisoformat(period["start_date"])
        end = datetime.fromisoformat(period["end_date"])
        value = at_time or datetime.fromisoformat("2026-12-08T10:30:00+00:00")
        return period if start <= value < end else None
    namespace = {
        "db": db,
        "now": lambda: datetime.fromisoformat("2026-12-08T10:30:00+00:00"),
        "current_vip_period": current_period,
        "subscription_is_valid": lambda user_id, at_time=None: subscription_valid,
        "stamp": lambda value=None: (value or datetime.fromisoformat(
            "2026-12-08T10:30:00+00:00"
        )).isoformat(),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["vip_series_auto_eligible"], namespace["vip_series_earned_in_active_period"]


class VipCompletionTimingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, category TEXT, active INTEGER,
                deleted_at TEXT, published_at TEXT, parent_id INTEGER, file_id TEXT
            );
            CREATE TABLE subscriptions (
                user_id INTEGER PRIMARY KEY, start_date TEXT, status TEXT
            );
        """)
        self.db.execute(
            "INSERT INTO subscriptions VALUES(42,'2026-12-08T10:00:00+00:00','active')"
        )
        self.period = {
            "id": 5,
            "user_id": 42,
            "start_date": "2026-12-08T10:00:00+00:00",
            "end_date": "2026-12-08T12:00:00+00:00",
            "source": "purchase",
        }

    def tearDown(self):
        self.db.close()

    def add_series(self, published_at=None):
        self.db.execute(
            "INSERT OR REPLACE INTO products VALUES(7,'series',1,NULL,?,NULL,NULL)",
            (published_at,),
        )
        self.db.commit()

    def add_episode(self, published_at):
        self.db.execute(
            "INSERT OR REPLACE INTO products VALUES(70,'episode',1,NULL,?,7,'telegram-file')",
            (published_at,),
        )
        self.db.commit()

    def eligible(self, source, series_published_at=None, episode_published_at=None,
                 subscription_valid=True):
        self.db.execute("DELETE FROM products")
        self.add_series(series_published_at)
        if episode_published_at:
            self.add_episode(episode_published_at)
        period = dict(self.period, source=source) if source is not None else None
        helper, earned = load_helpers(self.db, period, subscription_valid)
        at_time = datetime.fromisoformat("2026-12-08T10:30:00+00:00")
        return helper(42, 7, at_time), earned(42, 7, at_time)

    def test_new_purchase_period_auto_qualifies_series_published_during_period(self):
        eligible, earned = self.eligible(
            "purchase_v2", series_published_at="2026-12-08T10:10:00+00:00"
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_new_purchase_period_auto_qualifies_old_series_when_episode_is_published(self):
        eligible, earned = self.eligible(
            "purchase_v2",
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_existing_purchase_contract_keeps_old_episode_publication_rule(self):
        eligible, earned = self.eligible(
            "purchase",
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_existing_manual_contract_keeps_old_episode_publication_rule(self):
        eligible, earned = self.eligible(
            "manual",
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_new_manual_contract_auto_qualifies_old_series_when_episode_is_published(self):
        eligible, earned = self.eligible(
            "manual_v2",
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_migrated_previous_contract_keeps_old_episode_publication_rule(self):
        eligible, earned = self.eligible(
            "migration",
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_manually_reviewed_previous_contract_keeps_old_publication_rule(self):
        eligible, earned = self.eligible(
            "manual_migration_review",
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_legacy_contract_without_period_ledger_keeps_previous_rule(self):
        eligible, earned = self.eligible(
            None,
            series_published_at="2026-12-08T09:00:00+00:00",
            episode_published_at="2026-12-08T10:10:00+00:00",
        )
        self.assertTrue(eligible)
        self.assertTrue(earned)

    def test_expired_legacy_contract_cannot_earn_new_automatic_entitlement(self):
        eligible, earned = self.eligible(
            None,
            series_published_at="2026-12-08T10:10:00+00:00",
            subscription_valid=False,
        )
        self.assertFalse(eligible)
        self.assertFalse(earned)


class VipContractPolicyVersionTests(unittest.TestCase):
    def test_future_contract_creation_uses_new_policy_source_tags(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn('source="purchase_v2"', source)
        self.assertIn('months, "purchase_v2", order_id=oid', source)
        self.assertIn('months, "manual_v2")', source)


class VipSeriesGraceLedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript("""
            CREATE TABLE vip_subscription_periods (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL
            );
            CREATE TABLE vip_series_period_progress (
                user_id INTEGER NOT NULL, series_id INTEGER NOT NULL,
                period_id INTEGER NOT NULL
            );
        """)
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(
            item for item in tree.body
            if isinstance(item, ast.FunctionDef) and item.name == "has_vip_series_grace"
        )
        namespace = {"db": self.db}
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
        self.has_grace = namespace["has_vip_series_grace"]

    def tearDown(self):
        self.db.close()

    def test_period_progress_is_sufficient_for_auto_earned_grace_without_quota_selection(self):
        self.db.execute("INSERT INTO vip_subscription_periods VALUES(5,42)")
        self.db.execute("INSERT INTO vip_series_period_progress VALUES(42,7,5)")
        self.assertTrue(self.has_grace(42, 7))

    def test_orphan_or_other_users_period_progress_does_not_grant_grace(self):
        self.db.execute("INSERT INTO vip_subscription_periods VALUES(5,99)")
        self.db.execute("INSERT INTO vip_series_period_progress VALUES(42,7,5)")
        self.assertFalse(self.has_grace(42, 7))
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
            "ContextTypes": type("ContextTypes", (), {"DEFAULT_TYPE": object}),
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



class SkippedVipDeliveryReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_active_eligible_skipped_series_are_requeued_and_earned(self):
        class Cursor:
            def __init__(self, rows=None, rowcount=0):
                self.rows = rows or []
                self.rowcount = rowcount
            def fetchall(self):
                return self.rows

        class FakeDB:
            def __init__(self):
                self.updates = []
            def execute(self, sql, params=()):
                if "FROM vip_deliveries" in sql and "d.status='skipped'" in sql:
                    return Cursor([
                        {"user_id": 42, "product_id": 7},
                        {"user_id": 43, "product_id": 8},
                    ])
                if "FROM vip_deliveries" in sql:
                    return Cursor([])
                if "FROM vip_episode_deliveries" in sql:
                    return Cursor([])
                if "UPDATE vip_deliveries SET status='pending'" in sql:
                    self.updates.append(params)
                    return Cursor(rowcount=1)
                raise AssertionError(f"Unexpected SQL: {sql}")
            def commit(self):
                pass

        db = FakeDB()
        recorded = []
        processed = []

        async def process(_context, user_id, series_id):
            processed.append((user_id, series_id))

        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "retry_vip_deliveries"
        )
        namespace = {
            "db": db,
            "stamp": lambda value=None: "2026-12-08T10:30:00+00:00",
            "now": lambda: datetime.fromisoformat("2026-12-08T10:30:00+00:00"),
            "is_subscription_suspended": lambda user_id: False,
            "vip_migration_access_blocked": lambda user_id: False,
            "subscription_is_valid": lambda user_id, at_time=None: user_id == 42,
            "vip_series_auto_eligible": lambda user_id, series_id, at_time=None: user_id == 42,
            "record_vip_series_start": lambda user_id, series_id, at_time=None: (
                recorded.append((user_id, series_id)) or True
            ),
            "process_vip_delivery": process,
            "deliver_new_content_to_active_vips": process,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
        await namespace["retry_vip_deliveries"](object())

        self.assertEqual(recorded, [(42, 7)])
        self.assertEqual(db.updates, [(42, 7)])
        self.assertEqual(processed, [(42, 7)])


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
