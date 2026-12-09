"""Regression coverage for the 020 shared episode delivery ledger and admin UX."""
import ast
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_functions(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {
        "claim_episode_delivery",
        "finish_episode_delivery",
        "delivery_error_is_ambiguous",
        "get_series_delivery_summary",
        "mark_stale_episode_deliveries_unknown",
    }
    nodes = {
        node.name: node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted
    }
    if set(nodes) != wanted:
        raise AssertionError(f"Missing delivery helpers: {wanted - set(nodes)}")
    fixed_now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

    def stamp(value=None):
        value = value or fixed_now
        return value.isoformat()

    namespace = {
        "db": db,
        "stamp": stamp,
        "now": lambda: fixed_now,
        "timedelta": timedelta,
    }
    exec(compile(ast.Module(body=list(nodes.values()), type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class SharedEpisodeDeliveryLedgerTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE vip_episode_deliveries (
                user_id INTEGER NOT NULL,
                episode_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                sent_at TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                last_attempt_at TEXT,
                PRIMARY KEY(user_id,episode_id)
            );
            CREATE TABLE delivery_attempts (
                id INTEGER PRIMARY KEY,
                user_id INTEGER,
                product_id INTEGER,
                status TEXT,
                access_type TEXT,
                event_type TEXT,
                attempted_at TEXT
            );
            CREATE TABLE content_delivery_messages (
                id INTEGER PRIMARY KEY,
                user_id INTEGER,
                product_id INTEGER,
                deleted_at TEXT
            );
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER,
                category TEXT,
                active INTEGER,
                deleted_at TEXT,
                file_id TEXT
            );
        """)
        self.helpers = load_functions(self.db)

    def tearDown(self):
        self.db.close()

    def test_claim_is_single_winner_and_unknown_is_not_auto_retried(self):
        claim = self.helpers["claim_episode_delivery"]
        finish = self.helpers["finish_episode_delivery"]

        self.assertTrue(claim(7, 501))
        self.assertFalse(claim(7, 501))
        finish(7, 501, "unknown", "timeout")
        self.assertFalse(claim(7, 501))

        self.db.execute(
            "UPDATE vip_episode_deliveries SET status='failed' WHERE user_id=7 AND episode_id=501"
        )
        self.db.commit()
        self.assertTrue(claim(7, 501))
        finish(7, 501, "sent")
        self.assertFalse(claim(7, 501))

    def test_historical_success_is_reconciled_even_after_message_deletion(self):
        claim = self.helpers["claim_episode_delivery"]
        self.db.execute(
            "INSERT INTO content_delivery_messages(user_id,product_id,deleted_at) VALUES(7,502,'2026-12-09')"
        )
        self.db.commit()
        self.assertFalse(claim(7, 502))
        status = self.db.execute(
            "SELECT status FROM vip_episode_deliveries WHERE user_id=7 AND episode_id=502"
        ).fetchone()["status"]
        self.assertEqual(status, "sent")

    def test_stale_sends_with_success_evidence_become_sent_otherwise_unknown(self):
        stamp = self.helpers["stamp"]
        old = stamp(datetime(2026, 12, 9, 11, 0, tzinfo=timezone.utc))
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at,last_attempt_at) "
            "VALUES(7,503,'sending',?,?)", (old, old)
        )
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at,last_attempt_at) "
            "VALUES(7,504,'sending',?,?)", (old, old)
        )
        self.db.execute(
            "INSERT INTO delivery_attempts(user_id,product_id,status) VALUES(7,503,'sent')"
        )
        self.db.commit()

        changed = self.helpers["mark_stale_episode_deliveries_unknown"]()
        statuses = {
            row["episode_id"]: row["status"]
            for row in self.db.execute(
                "SELECT episode_id,status FROM vip_episode_deliveries WHERE user_id=7"
            ).fetchall()
        }
        self.assertEqual(changed, 1)
        self.assertEqual(statuses, {503: "sent", 504: "unknown"})

    def test_delivery_summary_counts_unique_episode_outcomes(self):
        for episode_id in (601, 602, 603):
            self.db.execute(
                "INSERT INTO products(id,parent_id,category,active,file_id) VALUES(?,60,'episode',1,?)",
                (episode_id, f"file-{episode_id}")
            )
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at) VALUES(7,601,'sent','x')"
        )
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at) VALUES(7,602,'failed','x')"
        )
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at) VALUES(7,603,'unknown','x')"
        )
        self.db.commit()
        result = self.helpers["get_series_delivery_summary"](7, 60)
        self.assertEqual(result, {
            "total": 3, "sent": 1, "failed": 1, "pending": 0,
            "unknown": 1, "remaining": 2, "unattempted": 0
        })

    def test_transport_timeout_is_ambiguous_but_definite_error_is_not(self):
        classify = self.helpers["delivery_error_is_ambiguous"]
        self.assertTrue(classify(TimeoutError("network timeout")))
        self.assertTrue(classify(RuntimeError("connection reset by peer")))
        self.assertFalse(classify(RuntimeError("Telegram rejected the request")))


class AdminCorrectionWiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")

    def test_admin_customer_and_buyer_destinations_are_unified_and_roles_hidden(self):
        self.assertIn('"🛒 ۲. خریداران": "admin_sec_customers"', self.source)
        self.assertNotIn("🔐 ۷. مدیران و سطح دسترسی", self.source)
        self.assertIn('if action.startswith(("admin_role_", "admin_roles_info")):', self.source)

    def test_admin_section_pages_are_limited_to_two_operational_actions(self):
        self.assertIn("page_size = 2", self.source)
        self.assertIn("admin_section_page_", self.source)

    def test_sales_and_delivery_reports_are_separated(self):
        self.assertIn('"📨 گزارش تحویل خرید تکی", "delivery_report_purchase"', self.source)
        self.assertIn('"💎 گزارش تحویل VIP", "delivery_report_vip"', self.source)
        self.assertIn("product_id>0", self.source)
        self.assertIn("product_id<0", self.source)

    def test_customer_history_is_paginated_across_ledgers(self):
        self.assertIn("async def render_customer_history", self.source)
        self.assertIn("LIMIT ? OFFSET ?", self.source)
        self.assertIn("history_page_", self.source)
        self.assertIn("vip_history_page_", self.source)
        for table in ("orders", "payment_receipts", "vip_subscription_periods",
                      "vip_period_selections", "delivery_attempts", "vip_episode_deliveries",
                      "vip_deliveries", "delivery_acknowledgements"):
            self.assertIn(table, self.source)

    def test_vip_catalog_includes_completed_and_unfinished_series(self):
        start = self.source.index("async def show_vip_series_choices")
        end = self.source.index("\nasync def ", start + 1)
        catalog = self.source[start:end]
        self.assertIn("st.status IN ('ongoing','completed')", catalog)
        self.assertIn("sc.series_id IS NOT NULL", catalog)
        self.assertIn("سریال انتخاب‌شده از قسمت اول تا آخرین قسمت", catalog)

        delivery_start = self.source.index("async def deliver_catalog_to_vip")
        delivery_end = self.source.index("\nasync def ", delivery_start + 1)
        delivery = self.source[delivery_start:delivery_end]
        self.assertIn("st.status IN ('ongoing','completed')", delivery)
        self.assertIn("c.series_id IS NOT NULL", delivery)

        process_start = self.source.index("async def process_vip_delivery")
        process_end = self.source.index("\nasync def ", process_start + 1)
        process = self.source[process_start:process_end]
        self.assertIn("existing_episodes", process)
        self.assertIn("_episode_sort_key", process)

    def test_configured_owner_bypasses_all_callback_restrictions(self):
        tree = ast.parse(self.source)
        wanted = {"admin_role_for", "admin_can_callback"}
        nodes = [
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in wanted
        ]
        self.assertEqual({node.name for node in nodes}, wanted)
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE admin_users (
            user_id INTEGER PRIMARY KEY, role TEXT, is_active INTEGER
        )""")
        db.execute("INSERT INTO admin_users(user_id,role,is_active) VALUES(123,'support',1)")
        namespace = {"db": db, "ADMIN_ID": 999}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
        allowed = namespace["admin_can_callback"]
        self.assertTrue(allowed(999, "admin_roles_info"))
        self.assertTrue(allowed(999, "admin_sec_roles"))
        self.assertTrue(allowed(999, "delete_receipt_123"))
        self.assertFalse(allowed(123, "admin_roles_info"))
        self.assertFalse(allowed(123, "admin_sec_roles"))
        db.close()

    def test_pending_order_cleanup_is_atomic_and_receipt_aware(self):
        self.assertIn('SAVEPOINT purge_pending_order', self.source)
        self.assertIn("DELETE FROM payment_receipts WHERE order_id=?", self.source)
        self.assertIn("NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.order_id=orders.id)", self.source)

    def test_payment_approval_is_not_reverted_by_delivery_failure(self):
        self.assertIn("Payment approval is a financial decision", self.source)
        self.assertNotIn('UPDATE orders SET status=\'pending\' WHERE id=?', self.source)


if __name__ == "__main__":
    unittest.main()
