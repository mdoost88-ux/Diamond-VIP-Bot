"""Focused regression tests for the 020 delivery, navigation, and receipt safeguards."""
import ast
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def load_functions(db, *names, extra=None):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    nodes = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in names
    ]
    found = {node.name for node in nodes}
    if found != set(names):
        raise AssertionError(f"Missing functions: {set(names) - found}")
    namespace = {
        "db": db,
        "now": lambda: NOW,
        "stamp": lambda value=None: (value or NOW).isoformat(),
        "timedelta": timedelta,
        "ContextTypes": type("ContextTypes", (), {"DEFAULT_TYPE": object}),
        "log": type("TestLogger", (), {"info": staticmethod(lambda *args, **kwargs: None)})(),
    }
    namespace.update(extra or {})
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class DeliveryLedger020Tests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE vip_episode_deliveries (
                user_id INTEGER NOT NULL, episode_id INTEGER NOT NULL,
                status TEXT NOT NULL, sent_at TEXT, error TEXT,
                created_at TEXT NOT NULL, last_attempt_at TEXT,
                PRIMARY KEY(user_id, episode_id)
            );
            CREATE TABLE delivery_attempts (
                id INTEGER PRIMARY KEY, user_id INTEGER, product_id INTEGER,
                status TEXT, access_type TEXT, attempted_at TEXT
            );
            CREATE TABLE content_delivery_messages (
                id INTEGER PRIMARY KEY, user_id INTEGER, product_id INTEGER,
                message_id INTEGER, deleted_at TEXT
            );
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, parent_id INTEGER, category TEXT,
                active INTEGER, deleted_at TEXT, file_id TEXT, name TEXT
            );
        """)

    def tearDown(self):
        self.db.close()

    def test_claim_is_atomic_and_blocks_second_route_while_sending(self):
        claim = load_functions(self.db, "claim_episode_delivery")["claim_episode_delivery"]
        self.assertTrue(claim(7, 101))
        self.assertFalse(claim(7, 101))
        status = self.db.execute(
            "SELECT status FROM vip_episode_deliveries WHERE user_id=7 AND episode_id=101"
        ).fetchone()["status"]
        self.assertEqual(status, "sending")

    def test_claim_reconciles_historical_success_instead_of_resending(self):
        claim = load_functions(self.db, "claim_episode_delivery")["claim_episode_delivery"]
        self.db.execute(
            "INSERT INTO delivery_attempts(user_id,product_id,status) VALUES(7,101,'sent')"
        )
        self.db.commit()
        self.assertFalse(claim(7, 101))
        status = self.db.execute(
            "SELECT status FROM vip_episode_deliveries WHERE user_id=7 AND episode_id=101"
        ).fetchone()["status"]
        self.assertEqual(status, "sent")

    def test_claim_treats_unknown_as_manual_review_not_automatic_retry(self):
        claim = load_functions(self.db, "claim_episode_delivery")["claim_episode_delivery"]
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at) "
            "VALUES(7,101,'unknown',?)", (NOW.isoformat(),)
        )
        self.db.commit()
        self.assertFalse(claim(7, 101))

    def test_stale_sending_is_unknown_unless_a_success_record_proves_delivery(self):
        mark = load_functions(self.db, "mark_stale_episode_deliveries_unknown")[
            "mark_stale_episode_deliveries_unknown"
        ]
        stale = (NOW - timedelta(minutes=30)).isoformat()
        recent = (NOW - timedelta(minutes=2)).isoformat()
        self.db.executemany(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at,last_attempt_at) "
            "VALUES(?,?,'sending',?,?)",
            [(7, 101, stale, stale), (7, 102, stale, stale), (7, 103, recent, recent)]
        )
        self.db.execute(
            "INSERT INTO delivery_attempts(user_id,product_id,status) VALUES(7,101,'sent')"
        )
        self.db.commit()

        changed = mark()
        self.assertEqual(changed, 1)
        statuses = {
            row["episode_id"]: row["status"]
            for row in self.db.execute(
                "SELECT episode_id,status FROM vip_episode_deliveries"
            ).fetchall()
        }
        self.assertEqual(statuses, {101: "sent", 102: "unknown", 103: "sending"})

    def test_summary_counts_episode_outcomes_without_double_counting(self):
        self.db.execute(
            "INSERT INTO products VALUES(10,1,'episode',1,NULL,'file-a','قسمت ۱')"
        )
        self.db.execute(
            "INSERT INTO products VALUES(11,1,'episode',1,NULL,'file-b','قسمت ۲')"
        )
        self.db.execute(
            "INSERT INTO products VALUES(12,1,'episode',1,NULL,'file-c','قسمت ۳')"
        )
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at) "
            "VALUES(7,10,'sent',?)", (NOW.isoformat(),)
        )
        self.db.execute(
            "INSERT INTO vip_episode_deliveries(user_id,episode_id,status,created_at) "
            "VALUES(7,11,'unknown',?)", (NOW.isoformat(),)
        )
        self.db.commit()
        summary = load_functions(
            self.db, "get_series_delivery_summary"
        )["get_series_delivery_summary"](7, 1)
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["unknown"], 1)
        self.assertEqual(summary["remaining"], 2)
        self.assertEqual(summary["unattempted"], 1)


class AdminAndReceipt020Tests(unittest.TestCase):
    def test_role_management_is_hidden_but_owner_keeps_full_access(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(
            item for item in tree.body
            if isinstance(item, ast.FunctionDef) and item.name == "admin_can_callback"
        )
        for role in ("owner", "full", "support", "finance", "content", "viewer"):
            ns = {"admin_role_for": lambda _uid, role=role: role}
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), ns)
            expected = role == "owner"
            self.assertEqual(ns["admin_can_callback"](1, "admin_sec_roles"), expected, role)
            self.assertEqual(ns["admin_can_callback"](1, "admin_roles_info"), expected, role)
            self.assertEqual(ns["admin_can_callback"](1, "admin_role_grant_99"), expected, role)

    def test_admin_sections_are_paginated_two_actions_at_a_time_and_merged_customers(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("page_size = 2", source)
        self.assertIn('"customers": ("👥 مدیریت مشتریان"', source)
        self.assertNotIn('"buyers": ("🛒', source)
        self.assertNotIn("🔐 مدیران و سطح دسترسی", source)
        self.assertIn('callback_data=f"admin_section_page_{section}_{section_page+1}"', source)

    def test_admin_root_does_not_offer_a_redundant_admin_panel_button(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = source.index("def persistent_admin_keyboard(")
        end = source.index("\ndef ", start + 5)
        body = source[start:end]
        self.assertNotIn('[KeyboardButton("⚙️ پنل مدیریت")]', body.split("else:", 1)[1])
        self.assertIn('[KeyboardButton("⚙️ پنل مدیریت")]', body.split('if section == "content":', 1)[1].split("else:", 1)[0])

    def test_pending_order_expiry_preserves_every_order_with_a_receipt(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        try:
            db.executescript("""
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY, status TEXT, receipt_file_id TEXT,
                    receipt_type TEXT, created TEXT
                );
                CREATE TABLE payment_receipts (order_id INTEGER PRIMARY KEY);
            """)
            old = (NOW - timedelta(days=2)).isoformat()
            db.execute("INSERT INTO orders VALUES(1,'pending',NULL,NULL,?)", (old,))
            db.execute("INSERT INTO orders VALUES(2,'pending',NULL,NULL,?)", (old,))
            db.execute("INSERT INTO payment_receipts VALUES(2)")
            db.commit()
            ns = load_functions(db, "expire_unpaid_pending_orders")
            import asyncio
            asyncio.run(ns["expire_unpaid_pending_orders"](object()))
            remaining = [
                row[0] for row in db.execute("SELECT id FROM orders ORDER BY id").fetchall()
            ]
            self.assertEqual(remaining, [2])
        finally:
            db.close()

    def test_pending_order_page_labels_order_type_and_receipt_status(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = source.index("async def render_pending_orders(")
        end = source.index("\n\n", source.index("if edit:", start))
        body = source[start:end]
        self.assertIn("خرید تکی سریال", body)
        self.assertIn("اشتراک VIP", body)
        self.assertIn("رسید دریافت شده", body)
        self.assertIn("COALESCE(o.receipt_file_id,r.receipt_file_id)", body)

    def test_sales_and_delivery_reports_are_split_by_purchase_type(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("month_single", source)
        self.assertIn("month_vip", source)
        self.assertIn('action in ("delivery_report_purchase", "delivery_report_vip")', source)
        self.assertIn('access_type = "purchase" if action == "delivery_report_purchase" else "vip"', source)

    def test_restart_recovery_keeps_ambiguous_episode_sends_out_of_auto_retry_queue(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertIn("UPDATE vip_episode_deliveries SET status='sent',sent_at=COALESCE(sent_at,?)", source)
        self.assertIn("UPDATE vip_episode_deliveries SET status='unknown'", source)
        self.assertNotIn("UPDATE vip_episode_deliveries SET status='failed',error=COALESCE(error,'ارسال در زمان توقف ربات ناتمام ماند')", source)
        start = source.index("async def retry_all_failed(")
        end = source.index("\n\ndef _jalali_to_gregorian", start)
        retry_body = source[start:end]
        self.assertIn("WHERE status IN ('pending','failed')", retry_body)
        self.assertNotIn("status IN ('pending','failed','unknown')", retry_body)



class AdminDeliveryUiRegressionTests(unittest.TestCase):
    def test_admin_section_edit_uses_inline_keyboard(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = source.index('if action.startswith("admin_section_page_"):')
        end = source.index('if action.startswith(("admin_role_"', start)
        body = source[start:end]
        self.assertIn("reply_markup=TelegramInlineKeyboardMarkup(rows)", body)
        self.assertNotIn("reply_markup=InlineKeyboardMarkup(rows)", body)

    def test_delivery_review_queue_includes_unknown_episode_sends_and_manual_retry(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = source.index("async def show_failed_deliveries(")
        end = source.index("\\n\\nasync def retry_all_failed(", start)
        body = source[start:end]
        self.assertIn("d.status IN ('failed','pending','unknown')", body)
        self.assertIn('status in ("unknown", "failed")', body)
        self.assertIn('callback_data=f"retry_unknown_episode_', body)


if __name__ == "__main__":
    unittest.main()
