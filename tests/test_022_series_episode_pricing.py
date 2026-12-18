"""Regression tests for per-episode base pricing and the full series price report."""
import ast
import sqlite3
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class SeriesEpisodeBasePricingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_additive_migration_defaults_existing_series_to_auto(self):
        self.assertIn('ensure_column("products", "price_mode", "TEXT NOT NULL DEFAULT \'auto\'")', self.source)
        self.assertIn("UPDATE products SET price_mode='auto' WHERE category='series'", self.source)
        self.assertIn('("series_episode_base_price", "1500")', self.source)

    def test_episode_count_uses_uploaded_count_then_planned_fallback(self):
        helper = self.source[self.source.index("def series_pricing_rows("):
                              self.source.index("def add_calendar_months(", self.source.index("def series_pricing_rows("))]
        self.assertIn("actual_episode_count", helper)
        self.assertIn("planned_episode_count", helper)
        self.assertIn("return actual if actual > 0 else planned", helper)
        self.assertIn("file_id IS NOT NULL", helper)

    def test_pricing_query_prefers_uploaded_episodes_and_falls_back_to_plan(self):
        names = {"series_pricing_rows", "series_pricing_count"}
        nodes = [node for node in self.tree.body
                 if isinstance(node, ast.FunctionDef) and node.name in names]
        module = ast.Module(body=nodes, type_ignores=[])
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, name TEXT, category TEXT, price INTEGER,
                price_mode TEXT, active INTEGER, deleted_at TEXT, parent_id INTEGER,
                file_id TEXT, planned_episode_count INTEGER
            );
            INSERT INTO products VALUES
                (1,'Uploaded Series','series',15000,'auto',1,NULL,NULL,NULL,10),
                (2,'Planned Series','series',12000,'auto',1,NULL,NULL,NULL,8),
                (3,'Manual Series','series',50000,'manual',1,NULL,NULL,NULL,5),
                (11,'Episode 1','episode',0,'auto',1,NULL,1,'file-1',0),
                (12,'Episode 2','episode',0,'auto',1,NULL,1,'file-2',0),
                (13,'Pending Episode','episode',0,'auto',1,NULL,1,NULL,0),
                (14,'Deleted Episode','episode',0,'auto',1,'deleted',1,'file-4',0);
        """)
        namespace = {"db": connection}
        exec(compile(module, "<pricing-helpers>", "exec"), namespace)
        rows = namespace["series_pricing_rows"](auto_only=True)
        by_id = {int(row["id"]): row for row in rows}
        self.assertEqual(set(by_id), {1, 2})
        self.assertEqual(namespace["series_pricing_count"](by_id[1]), 2)
        self.assertEqual(namespace["series_pricing_count"](by_id[2]), 8)
        connection.close()

    def test_new_auto_series_uses_configured_base_price(self):
        self.assertIn("base_price = get_series_episode_base_price()", self.source)
        self.assertIn("price = count * base_price", self.source)
        self.assertIn("published_at,price_mode) VALUES(?,?,?,?,?,'auto')", self.source)
        self.assertNotIn("price = count * 1500", self.source)

    def test_new_and_existing_manual_price_paths_preserve_manual_mode(self):
        self.assertIn("published_at,price_mode) VALUES(?,?,?,?,?,'manual')", self.source)
        self.assertIn("price_mode='manual' WHERE id=? AND category='series'", self.source)
        self.assertIn("price_mode=CASE WHEN category='series' THEN 'manual' ELSE price_mode END", self.source)
        self.assertIn("series_price_mode=manual", self.source)

    def test_base_price_requires_preview_and_admin_confirmation(self):
        self.assertIn('if state == "series_episode_base_price_value":', self.source)
        self.assertIn('"series_episode_base_price", "failed_deliveries"', self.source)
        self.assertIn('"pending_series_episode_base_price"', self.source)
        self.assertIn("پیش‌نمایش تغییر قیمت پایه هر قسمت", self.source)
        self.assertIn('callback_data="series_episode_base_price_confirm"', self.source)
        self.assertIn('if action == "series_episode_base_price_confirm":', self.source)
        self.assertIn("AND price_mode='auto'", self.source)
        self.assertIn("series_episode_base_price_change", self.source)

    def test_base_price_update_does_not_rewrite_orders_or_receipts(self):
        start = self.source.index('if action == "series_episode_base_price_confirm":')
        end = self.source.index('if action == "series_episode_base_price_cancel":', start)
        handler = self.source[start:end]
        self.assertIn("UPDATE products SET price=?", handler)
        self.assertNotIn("UPDATE orders", handler)
        self.assertNotIn("UPDATE payment_receipts", handler)

    def test_manual_override_can_be_reset_inside_existing_series_price_flow(self):
        self.assertIn('callback_data=f"series_auto_price_{series_id}"', self.source)
        self.assertIn('if action.startswith("series_auto_price_"):', self.source)
        self.assertIn("series_manual_price_reset", self.source)
        self.assertIn("price_mode='auto'", self.source)

    def test_full_catalog_report_marks_manual_prices(self):
        self.assertIn("📚 گزارش کامل سریال‌ها و قیمت‌ها", self.source)
        self.assertIn("☑ قیمت دستی", self.source)
        self.assertIn("planned_episode_count", self.source)

    def test_customer_stats_are_in_reports_not_customer_operations(self):
        start = self.source.index('"customers": ("👥 مشتریان"')
        end = self.source.index('"finance": ("💰 امور مالی', start)
        customer_section = self.source[start:end]
        report_start = self.source.index('"reports": ("📊 گزارش‌ها"')
        report_end = self.source.index('"settings": ("⚙️ تنظیمات', report_start)
        reports_section = self.source[report_start:report_end]
        self.assertNotIn('("👥 آمار مشتریان", "customers")', customer_section)
        self.assertIn('("👥 آمار مشتریان", "customers")', reports_section)
        self.assertIn('context.user_data["current_page"] = "admin_sec_reports"', self.source)


if __name__ == "__main__":
    unittest.main()
