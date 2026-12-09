"""Regression tests for the two-panel root navigation."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class MainPanelNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_root_keyboard_exposes_only_user_panel_and_owner_admin_panel(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "persistent_home_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn("پنل اصلی کاربران", body)
        self.assertIn('if admin:', body)
        self.assertIn("پنل مدیریت", body)
        self.assertNotIn("اشتراک VIP", body)
        self.assertNotIn("گزارش خرید", body)

    def test_user_panel_is_a_separate_callback_destination(self):
        self.assertIn('"👤 پنل اصلی کاربران": "user_panel"', self.source)
        self.assertIn('if action == "user_panel":', self.source)
        self.assertIn("reply_markup=main_keyboard(False)", self.source)

    def test_customer_panel_keeps_single_purchase_and_vip_separate(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, ast.FunctionDef) and n.name == "main_keyboard")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('callback_data="series"', body)
        self.assertIn('callback_data="vip"', body)
        self.assertIn('callback_data="vip_catalog"', body)
        self.assertIn('callback_data="history"', body)
        self.assertIn("خرید تکی سریال", body)
        self.assertIn("خرید اشتراک VIP", body)
        self.assertNotIn("پنل مدیریت", body)

    def test_admin_panel_remains_owner_only(self):
        node = next(n for n in self.tree.body
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "callbacks")
        body = ast.get_source_segment(self.source, node)
        self.assertIn('if action == "admin":', body)
        self.assertIn("if not is_admin(uid):", body)


if __name__ == "__main__":
    unittest.main()
