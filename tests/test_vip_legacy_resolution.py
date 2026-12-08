"""Regression tests for transactional VIP legacy migration resolution."""
import ast
import calendar
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_preview():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef)
        and item.name == "preview_vip_migration_review"
    )

    def parse_date(value):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def add_calendar_months(value, months):
        month_index = value.month - 1 + months
        year = value.year + month_index // 12
        month = month_index % 12 + 1
        day = min(value.day, calendar.monthrange(year, month)[1])
        return value.replace(year=year, month=month, day=day)

    namespace = {
        "parse_date": parse_date,
        "add_calendar_months": add_calendar_months,
        "now": lambda: datetime(2026, 12, 8, tzinfo=timezone.utc),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace[node.name]


def load_resolver():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef)
        and item.name == "resolve_vip_migration_review"
    )

    def parse_date(value):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def add_calendar_months(value, months):
        month_index = value.month - 1 + months
        year = value.year + month_index // 12
        month = month_index % 12 + 1
        day = min(value.day, calendar.monthrange(year, month)[1])
        return value.replace(year=year, month=month, day=day)

    def stamp(value=None):
        return (value or datetime(2026, 12, 8, tzinfo=timezone.utc)).isoformat()

    namespace = {
        "parse_date": parse_date,
        "add_calendar_months": add_calendar_months,
        "stamp": stamp,
        "now": lambda: datetime(2026, 12, 8, tzinfo=timezone.utc),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace[node.name]


class VipLegacyResolutionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE vip_migration_review(
                user_id INTEGER PRIMARY KEY, reason TEXT NOT NULL, detected_at TEXT NOT NULL,
                blocks_access INTEGER NOT NULL DEFAULT 1, resolved_at TEXT,
                resolved_by INTEGER, resolution_note TEXT
            );
            CREATE TABLE vip_subscription_periods(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL, quota_total INTEGER NOT NULL,
                created_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'migration', order_id INTEGER
            );
            CREATE TABLE vip_series_selections(
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL, period_id INTEGER NOT NULL,
                selected_at TEXT NOT NULL, subscription_end TEXT NOT NULL,
                UNIQUE(period_id,series_id)
            );
            CREATE TABLE vip_period_selections(
                id INTEGER PRIMARY KEY AUTOINCREMENT, period_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, series_id INTEGER NOT NULL, selected_at TEXT NOT NULL,
                UNIQUE(period_id,series_id)
            );
            CREATE TABLE admin_logs(
                id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL,
                action TEXT NOT NULL, details TEXT, created TEXT NOT NULL
            );
            CREATE TABLE subscriptions(
                user_id INTEGER PRIMARY KEY, status TEXT NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL
            );
        """)
        self.db.execute(
            "INSERT INTO vip_migration_review(user_id,reason,detected_at,blocks_access) VALUES(7,'ambiguous_legacy_subscription_history','2026-01-01',1)"
        )
        self.db.execute(
            "INSERT INTO subscriptions(user_id,status,start_date,end_date) VALUES(7,'active','2026-12-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"
        )
        self.db.commit()
        self.resolver = load_resolver()
        self.preview = load_preview()

    def tearDown(self):
        self.db.close()

    def add_selection(self, series_id, selected_at):
        self.db.execute(
            "INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) VALUES(7,?,0,?,'2027-01-01T00:00:00+00:00')",
            (series_id, selected_at),
        )
        self.db.commit()

    def resolve(self, months=1, end="2027-01-01T00:00:00+00:00"):
        return self.resolver(
            self.db, 7, 99, "2026-12-01T00:00:00+00:00", end, months, "مدارک سفارش بررسی شد"
        )

    def test_maps_only_selections_inside_explicit_period_and_preserves_delivery_history(self):
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        self.add_selection(20, "2027-01-01T00:00:00+00:00")
        result = self.resolve()

        self.assertEqual(result["status"], "resolved")
        self.assertEqual(result["mapped"], 1)
        self.assertEqual(self.db.execute("SELECT period_id FROM vip_series_selections WHERE series_id=10").fetchone()[0], result["period_id"])
        self.assertEqual(self.db.execute("SELECT period_id FROM vip_series_selections WHERE series_id=20").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_period_selections").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM admin_logs WHERE action='vip_legacy_migration_resolved'").fetchone()[0], 1)

    def test_excess_selection_quota_rolls_back_everything(self):
        for series_id in (10, 20, 30, 40):
            self.add_selection(series_id, "2026-12-05T10:00:00+00:00")
        with self.assertRaises(ValueError):
            self.resolve(months=1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_period_selections").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_overlapping_existing_period_aborts(self):
        self.db.execute(
            "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at) VALUES(7,'2026-12-15','2027-01-15',3,'2026-12-15')"
        )
        self.db.commit()
        with self.assertRaises(ValueError):
            self.resolve()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_second_resolution_is_idempotent(self):
        first = self.resolve()
        second = self.resolve()
        self.assertEqual(first["status"], "resolved")
        self.assertEqual(second["status"], "already_resolved")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM admin_logs").fetchone()[0], 1)

    def test_preview_reports_exact_quota_and_eligible_legacy_selections(self):
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        self.add_selection(20, "2027-01-01T00:00:00+00:00")
        result = self.preview(
            self.db, 7, "2026-12-01T00:00:00+00:00",
            "2027-01-01T00:00:00+00:00", 1
        )
        self.assertEqual(result["mapped"], 1)
        self.assertEqual(result["quota"], 3)
        self.assertEqual(result["remaining"], 2)
        self.assertEqual(result["series_ids"], [10])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)

    def test_preview_rejects_inactive_subscription(self):
        self.db.execute("UPDATE subscriptions SET status='suspended' WHERE user_id=7")
        self.db.commit()
        with self.assertRaises(ValueError):
            self.preview(
                self.db, 7, "2026-12-01T00:00:00+00:00",
                "2027-01-01T00:00:00+00:00", 1
            )

    def test_preview_rejects_period_outside_subscription_dates(self):
        with self.assertRaises(ValueError):
            self.preview(
                self.db, 7, "2026-11-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00", 1
            )

    def test_resolver_rejects_inactive_subscription_without_changes(self):
        self.db.execute("UPDATE subscriptions SET status='suspended' WHERE user_id=7")
        self.db.commit()
        with self.assertRaises(ValueError):
            self.resolve()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_resolver_rejects_period_outside_active_subscription(self):
        with self.assertRaises(ValueError):
            self.resolver(
                self.db, 7, 99, "2026-11-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00", 1, "مدارک بررسی شد"
            )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_changed_selection_set_since_preview_aborts_atomically(self):
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        with self.assertRaisesRegex(ValueError, "پس از پیش‌نمایش تغییر کرده"):
            self.resolver(
                self.db, 7, 99, "2026-12-01T00:00:00+00:00",
                "2027-01-01T00:00:00+00:00", 1, "مدارک بررسی شد",
                expected_selection_ids=[]
            )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT period_id FROM vip_series_selections WHERE series_id=10").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_preview_tracks_selection_record_ids_not_only_series_ids(self):
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        preview = self.preview(
            self.db, 7, "2026-12-01T00:00:00+00:00",
            "2027-01-01T00:00:00+00:00", 1
        )
        self.assertEqual(preview["series_ids"], [10])
        self.assertEqual(len(preview["selection_ids"]), 1)
        original_id = preview["selection_ids"][0]

        self.db.execute("DELETE FROM vip_series_selections WHERE id=?", (original_id,))
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        replacement_id = self.db.execute(
            "SELECT id FROM vip_series_selections WHERE series_id=10"
        ).fetchone()[0]
        self.assertNotEqual(original_id, replacement_id)

        with self.assertRaisesRegex(ValueError, "پس از پیش‌نمایش تغییر کرده"):
            self.resolver(
                self.db, 7, 99, "2026-12-01T00:00:00+00:00",
                "2027-01-01T00:00:00+00:00", 1, "مدارک بررسی شد",
                expected_selection_ids=preview["selection_ids"]
            )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT period_id FROM vip_series_selections WHERE series_id=10").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_in_place_selection_edit_after_preview_aborts_atomically(self):
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        preview = self.preview(
            self.db, 7, "2026-12-01T00:00:00+00:00",
            "2027-01-01T00:00:00+00:00", 1
        )
        self.db.execute(
            "UPDATE vip_series_selections SET series_id=99 WHERE id=?",
            (preview["selection_ids"][0],)
        )
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "جزئیات انتخاب سریال پس از پیش‌نمایش تغییر کرده"):
            self.resolver(
                self.db, 7, 99, "2026-12-01T00:00:00+00:00",
                "2027-01-01T00:00:00+00:00", 1, "مدارک بررسی شد",
                expected_selection_ids=preview["selection_ids"],
                expected_selection_snapshot=preview["selection_snapshot"]
            )
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT period_id FROM vip_series_selections WHERE series_id=99").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)

    def test_selection_mapping_that_updates_zero_rows_rolls_back_everything(self):
        self.add_selection(10, "2026-12-05T10:00:00+00:00")
        self.db.execute("""
            CREATE TRIGGER ignore_legacy_selection_mapping
            BEFORE UPDATE OF period_id ON vip_series_selections
            BEGIN
                SELECT RAISE(IGNORE);
            END
        """)
        self.db.commit()
        with self.assertRaisesRegex(RuntimeError, "یکی از انتخاب‌های قدیمی"):
            self.resolve()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_period_selections").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT period_id FROM vip_series_selections WHERE series_id=10").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT blocks_access FROM vip_migration_review WHERE user_id=7").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM admin_logs").fetchone()[0], 0)

    def test_requires_audit_note(self):
        with self.assertRaises(ValueError):
            self.resolver(self.db, 7, 99, "2026-12-01T00:00:00+00:00",
                          "2027-01-01T00:00:00+00:00", 1, "")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vip_subscription_periods").fetchone()[0], 0)


def load_subscription_is_valid(db, fixed_now):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "subscription_is_valid"
    )

    def parse_date(value):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def current_vip_period(user_id, at_time):
        row = db.execute(
            "SELECT 1 FROM vip_subscription_periods WHERE user_id=? "
            "AND start_date<=? AND end_date>?",
            (int(user_id), at_time.isoformat(), at_time.isoformat()),
        ).fetchone()
        return row

    namespace = {
        "db": db,
        "now": lambda: fixed_now,
        "parse_date": parse_date,
        "current_vip_period": current_vip_period,
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace[node.name]


class VipLegacyEntitlementGateTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE vip_migration_review(
                user_id INTEGER PRIMARY KEY, blocks_access INTEGER NOT NULL,
                resolved_at TEXT
            );
            CREATE TABLE subscriptions(
                user_id INTEGER PRIMARY KEY, status TEXT NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL
            );
            CREATE TABLE vip_subscription_periods(
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
                start_date TEXT NOT NULL, end_date TEXT NOT NULL
            );
        """)
        self.now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        self.valid = load_subscription_is_valid(self.db, self.now)
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,'active','2026-12-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"
        )
        self.db.execute(
            "INSERT INTO vip_subscription_periods VALUES(1,7,'2026-12-01T00:00:00+00:00','2027-01-01T00:00:00+00:00')"
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_resolved_review_does_not_grant_access_to_suspended_subscription(self):
        self.db.execute("INSERT INTO vip_migration_review VALUES(7,0,'2026-12-08T00:00:00+00:00')")
        self.db.execute("UPDATE subscriptions SET status='suspended' WHERE user_id=7")
        self.db.commit()
        self.assertFalse(self.valid(7))

    def test_resolved_review_does_not_grant_access_after_period_expiry(self):
        self.db.execute("INSERT INTO vip_migration_review VALUES(7,0,'2026-12-08T00:00:00+00:00')")
        self.db.commit()
        after_expiry = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.assertFalse(self.valid(7, after_expiry))

    def test_unresolved_blocking_review_still_blocks_current_active_period(self):
        self.db.execute("INSERT INTO vip_migration_review VALUES(7,1,NULL)")
        self.db.commit()
        self.assertFalse(self.valid(7))

    def test_resolved_review_allows_only_current_active_period(self):
        self.db.execute("INSERT INTO vip_migration_review VALUES(7,0,'2026-12-08T00:00:00+00:00')")
        self.db.commit()
        self.assertTrue(self.valid(7))


class VipLegacyHandlerWiringTests(unittest.TestCase):
    """Static wiring regressions for the Telegram admin flow.

    These checks complement helper-level SQLite tests: they ensure the real
    callback/text handlers keep their authorization and fail-closed guards.
    """
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        cls.callbacks = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        cls.admin_text = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_text"
        )

    @staticmethod
    def source(node):
        return ast.unparse(node)

    def callback_branch(self, prefix):
        for node in ast.walk(self.callbacks):
            if not isinstance(node, ast.If):
                continue
            test = self.source(node.test)
            if f"startswith({prefix!r})" in test or f"== {prefix!r}" in test:
                return node
        self.fail(f"callback branch not found: {prefix}")

    def test_review_and_start_callbacks_require_admin(self):
        for prefix in ("vip_migration_review_user_", "vip_migration_resolve_"):
            branch = self.callback_branch(prefix)
            self.assertTrue(
                any(isinstance(child, ast.If) and "is_admin(uid)" in self.source(child.test)
                    and self.source(child.test).startswith("not ")
                    for child in branch.body[:3]),
                f"{prefix} must reject non-admin callers before reading or changing case data",
            )

    def test_confirm_callback_rechecks_preview_and_real_selection_ids(self):
        branch = self.callback_branch("vip_migration_confirm_")
        code = self.source(branch)
        self.assertIn("if not is_admin(uid)", code)
        self.assertIn("preview_vip_migration_review", code)
        self.assertIn("preview['selection_ids']", code)
        self.assertIn("preview['selection_snapshot']", code)
        self.assertIn("expected_selection_ids=form['preview_selection_ids']", code)
        self.assertIn("expected_selection_snapshot=form['preview_selection_snapshot']", code)
        self.assertIn("resolve_vip_migration_review", code)

    def test_cancel_callback_clears_form_and_admin_state_without_resolving(self):
        branch = self.callback_branch("vip_migration_cancel")
        code = self.source(branch)
        self.assertIn("context.user_data.pop('vip_migration_form', None)", code)
        self.assertIn("context.user_data.pop('admin_state', None)", code)
        self.assertNotIn("resolve_vip_migration_review", code)

    def test_text_handler_routes_all_four_migration_input_states(self):
        code = self.source(self.admin_text)
        for state in (
            "vip_migration_start", "vip_migration_months",
            "vip_migration_end", "vip_migration_note",
        ):
            self.assertIn(state, code)
        self.assertIn("preview_vip_migration_review", code)
        self.assertIn("preview_selection_ids", code)


if __name__ == "__main__":
    unittest.main()
