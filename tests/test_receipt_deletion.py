"""SQLite regression tests for atomic receipt/order deletion."""
import ast
import re
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"
FIXED_NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


def load_delete_helper(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef)
        and item.name == "delete_archived_order_and_receipt"
    )

    def parse_date(value):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    def now():
        return FIXED_NOW

    def stamp(value=None):
        return (value or FIXED_NOW).isoformat()

    namespace = {"db": db, "re": re, "parse_date": parse_date, "now": now, "stamp": stamp}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["delete_archived_order_and_receipt"]


class ReceiptDeletionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                status TEXT NOT NULL,
                created TEXT NOT NULL
            );
            CREATE TABLE payment_receipts (
                order_id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL,
                product_id INTEGER,
                status TEXT NOT NULL,
                created TEXT NOT NULL
            );
            CREATE TABLE vip_subscription_periods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                quota_total INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL,
                order_id INTEGER
            );
            CREATE TABLE vip_period_selections (period_id INTEGER, user_id INTEGER, series_id INTEGER, selected_at TEXT);
            CREATE TABLE vip_series_selections (period_id INTEGER, user_id INTEGER, series_id INTEGER, selected_at TEXT);
            CREATE TABLE vip_series_period_progress (period_id INTEGER, user_id INTEGER, series_id INTEGER);
            CREATE TABLE vip_series_progress (user_id INTEGER, series_id INTEGER);
            CREATE TABLE vip_deliveries (user_id INTEGER, product_id INTEGER);
            CREATE TABLE vip_episode_deliveries (user_id INTEGER, episode_id INTEGER);
            CREATE TABLE subscriptions (
                user_id INTEGER PRIMARY KEY,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE admin_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                details TEXT NOT NULL,
                created TEXT NOT NULL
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
        """)
        self.delete = load_delete_helper(self.db)

    def tearDown(self):
        self.db.close()

    def add_vip_order(self, order_id, start, end, amount):
        self.db.execute(
            "INSERT INTO orders VALUES(?,7, -1, ?, 'approved', ?)",
            (order_id, amount, start))
        self.db.execute(
            "INSERT INTO payment_receipts VALUES(?,7,?,-1,'approved',?)",
            (order_id, amount, start))
        period_id = self.db.execute(
            "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at,source,order_id) "
            "VALUES(7,?,?,3,?,'purchase',?)",
            (start, end, start, order_id)
        ).lastrowid
        return period_id

    def test_deleting_one_vip_order_preserves_other_period_and_deducts_once(self):
        first_id = self.add_vip_order(
            501, "2026-01-01T00:00:00+00:00", "2026-02-01T00:00:00+00:00", 1500)
        second_start = "2026-11-26T00:00:00+00:00"
        second_end = "2026-12-26T00:00:00+00:00"
        second_id = self.add_vip_order(502, second_start, second_end, 2500)
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,'2026-01-01T00:00:00+00:00',?,'active')",
            (second_end,))
        self.db.execute("INSERT INTO vip_period_selections VALUES(?,?,?,?)", (first_id,7,11,"2026-01-03"))
        self.db.execute("INSERT INTO vip_period_selections VALUES(?,?,?,?)", (second_id,7,22,"2026-11-27"))
        self.db.execute("INSERT INTO vip_series_period_progress VALUES(?,?,?)", (first_id,7,11))
        self.db.execute("INSERT INTO vip_series_period_progress VALUES(?,?,?)", (second_id,7,22))
        # The uploaded receipt amount may differ from the approved order amount;
        # audit must preserve both while sales deduction follows the order.
        self.db.execute("UPDATE payment_receipts SET amount=1400 WHERE order_id=501")
        self.db.commit()

        result = self.delete(501, 9286109408)
        self.assertEqual(result["sales_deduction"], 1500)
        self.assertEqual(
            self.db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0],
            2500)
        self.assertIsNone(self.db.execute("SELECT 1 FROM orders WHERE id=501").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM payment_receipts WHERE order_id=501").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM orders WHERE id=502").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM payment_receipts WHERE order_id=502").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM vip_subscription_periods WHERE id=?", (first_id,)).fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM vip_subscription_periods WHERE id=?", (second_id,)).fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM vip_series_period_progress WHERE period_id=?", (first_id,)).fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM vip_series_period_progress WHERE period_id=?", (second_id,)).fetchone())
        sub = self.db.execute("SELECT start_date,end_date,status FROM subscriptions WHERE user_id=7").fetchone()
        self.assertEqual((sub["start_date"], sub["end_date"], sub["status"]),
                         (second_start, second_end, "active"))
        audit = self.db.execute("SELECT details FROM admin_logs WHERE action='delete_order_and_receipt'").fetchone()
        self.assertIn("receipt_amount=1400", audit["details"])
        self.assertIn("order_amount=1500", audit["details"])
        self.assertIn("sales_deducted=1500", audit["details"])

        self.assertIsNone(self.delete(501, 9286109408))
        self.assertEqual(
            self.db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0],
            2500)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM admin_logs WHERE action='delete_order_and_receipt'").fetchone()[0],
            1)

    def test_pending_or_rejected_receipt_does_not_change_sales_or_subscription(self):
        self.db.execute(
            "INSERT INTO orders VALUES(701,7,-1,4000,'pending','2026-12-01T00:00:00+00:00')")
        self.db.execute(
            "INSERT INTO payment_receipts VALUES(701,7,4000,-1,'pending','2026-12-01T00:00:00+00:00')")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,'2026-11-26T00:00:00+00:00','2026-12-26T00:00:00+00:00','active')")
        self.db.commit()

        result = self.delete(701, 9286109408)
        self.assertEqual(result["sales_deduction"], 0)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM subscriptions WHERE user_id=7").fetchone())
        self.assertEqual(
            self.db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0],
            0)

    def test_orphan_archived_receipt_can_be_deleted_without_sales_deduction(self):
        self.db.execute(
            "INSERT INTO payment_receipts VALUES(801,8,9000,123,'rejected','2026-11-01T00:00:00+00:00')")
        self.db.commit()

        result = self.delete(801, 9286109408)
        self.assertEqual(result["sales_deduction"], 0)
        self.assertIsNone(self.db.execute("SELECT 1 FROM payment_receipts WHERE order_id=801").fetchone())
        self.assertEqual(
            self.db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0],
            0)
        audit = self.db.execute(
            "SELECT details FROM admin_logs WHERE action='delete_order_and_receipt'").fetchone()
        self.assertIn("order_amount=0", audit["details"])
        self.assertIn("sales_deducted=0", audit["details"])

    def test_approved_single_purchase_deletion_does_not_touch_vip_subscription(self):
        self.db.execute(
            "INSERT INTO orders VALUES(901,7,123,7000,'approved','2026-12-01T00:00:00+00:00')")
        self.db.execute(
            "INSERT INTO payment_receipts VALUES(901,7,7000,123,'approved','2026-12-01T00:00:00+00:00')")
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,'2026-11-26T00:00:00+00:00','2026-12-26T00:00:00+00:00','active')")
        self.db.commit()

        result = self.delete(901, 9286109408)
        self.assertEqual(result["sales_deduction"], 7000)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM subscriptions WHERE user_id=7").fetchone())
        self.assertEqual(
            self.db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0],
            0)

    def test_orphan_approved_vip_receipt_removes_its_linked_period(self):
        start = "2026-11-26T00:00:00+00:00"
        end = "2026-12-26T00:00:00+00:00"
        self.db.execute(
            "INSERT INTO payment_receipts VALUES(802,7,9000,NULL,'approved',?)", (start,))
        period_id = self.db.execute(
            "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at,source,order_id) "
            "VALUES(7,?,?,3,?,'purchase',802)", (start, end, start)
        ).lastrowid
        self.db.execute("INSERT INTO subscriptions VALUES(7,?,?, 'active')", (start, end))
        self.db.execute("INSERT INTO vip_series_period_progress VALUES(?,?,?)", (period_id,7,88))
        self.db.commit()

        result = self.delete(802, 9286109408)
        self.assertEqual(result["sales_deduction"], 0)
        self.assertIsNone(self.db.execute("SELECT 1 FROM payment_receipts WHERE order_id=802").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM vip_subscription_periods WHERE id=?", (period_id,)).fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM vip_series_period_progress WHERE period_id=?", (period_id,)).fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM subscriptions WHERE user_id=7").fetchone())

    def test_remaining_legacy_vip_order_without_period_is_blocked_for_review(self):
        start = "2026-11-26T00:00:00+00:00"
        end = "2026-12-26T00:00:00+00:00"
        self.add_vip_order(1001, start, end, 3000)
        # A second approved legacy order exists but has no corresponding period row.
        self.db.execute(
            "INSERT INTO orders VALUES(1002,7,-2,6000,'approved',?)", (start,))
        self.db.execute(
            "INSERT INTO payment_receipts VALUES(1002,7,6000,-2,'approved',?)", (start,))
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,?,?, 'active')", (start, end))
        self.db.commit()

        result = self.delete(1001, 9286109408)
        self.assertEqual(result["sales_deduction"], 3000)
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM orders WHERE id=1002").fetchone())
        subscription = self.db.execute(
            "SELECT status FROM subscriptions WHERE user_id=7").fetchone()
        self.assertEqual(subscription["status"], "expired")
        review = self.db.execute(
            "SELECT reason,blocks_access,resolved_at FROM vip_migration_review WHERE user_id=7"
        ).fetchone()
        self.assertEqual(review["reason"], "missing_vip_period_after_receipt_deletion")
        self.assertEqual(review["blocks_access"], 1)
        self.assertIsNone(review["resolved_at"])

    def test_failed_audit_insert_rolls_back_financial_and_vip_changes(self):
        period_id = self.add_vip_order(
            601, "2026-11-26T00:00:00+00:00", "2026-12-26T00:00:00+00:00", 3000)
        self.db.execute(
            "INSERT INTO subscriptions VALUES(7,'2026-11-26T00:00:00+00:00','2026-12-26T00:00:00+00:00','active')")
        self.db.execute(
            "CREATE TRIGGER reject_audit BEFORE INSERT ON admin_logs "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END")
        self.db.commit()

        with self.assertRaises(sqlite3.IntegrityError):
            self.delete(601, 9286109408)

        self.assertIsNotNone(self.db.execute("SELECT 1 FROM orders WHERE id=601").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM payment_receipts WHERE order_id=601").fetchone())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM vip_subscription_periods WHERE id=?", (period_id,)).fetchone())
        self.assertEqual(
            self.db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0],
            3000)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM admin_logs").fetchone()[0], 0)


    def test_all_receipt_kinds_and_unrecognized_statuses_remain_deletable(self):
        # Archived receipts are keyed by order_id; their media kind must not
        # restrict deletion. Unknown/legacy statuses must also remain removable.
        self.db.execute("ALTER TABLE payment_receipts ADD COLUMN receipt_type TEXT")
        cases = [
            (1101, "approved", "photo", 1100),
            (1102, "pending", "document", 1200),
            (1103, "rejected", "other", 1300),
            (1104, "fake", "fake", 1400),
            (1105, "other", "legacy", 1500),
        ]
        for order_id, status, receipt_type, amount in cases:
            self.db.execute(
                "INSERT INTO orders VALUES(?,7,123,?,?,?)",
                (order_id, amount, status, "2026-12-01T00:00:00+00:00")
            )
            self.db.execute(
                "INSERT INTO payment_receipts(order_id,user_id,amount,product_id,status,created,receipt_type) "
                "VALUES(?,7,?,123,?,?,?)",
                (order_id, amount, status, "2026-12-01T00:00:00+00:00", receipt_type)
            )
        self.db.commit()

        for order_id, status, receipt_type, amount in cases:
            result = self.delete(order_id, 9286109408)
            self.assertIsNotNone(result, (status, receipt_type))
            self.assertEqual(
                result["sales_deduction"],
                amount if status == "approved" else 0,
                (status, receipt_type)
            )
            self.assertIsNone(
                self.db.execute("SELECT 1 FROM orders WHERE id=?", (order_id,)).fetchone()
            )
            self.assertIsNone(
                self.db.execute("SELECT 1 FROM payment_receipts WHERE order_id=?", (order_id,)).fetchone()
            )

        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM admin_logs WHERE action='delete_order_and_receipt'").fetchone()[0],
            len(cases)
        )


if __name__ == "__main__":
    unittest.main()
