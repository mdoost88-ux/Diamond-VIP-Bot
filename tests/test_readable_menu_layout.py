"""Regression tests for readable, balanced persistent menu button rows."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class ReadableMenuLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def _function_source(self, name):
        node = next(
            item for item in self.tree.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == name
        )
        return ast.get_source_segment(self.source, node)

    def test_admin_menu_navigation_uses_two_readable_buttons_per_row(self):
        body = self._function_source("persistent_admin_keyboard")
        self.assertIn('KeyboardButton("🏠 منوی اصلی"),', body)
        self.assertIn('KeyboardButton("⚙️ پنل مدیریت"),', body)
        self.assertIn('KeyboardButton("🔙 بازگشت"),', body)
        self.assertNotIn('[KeyboardButton("🔙 بازگشت"), KeyboardButton("⚙️ پنل مدیریت"), KeyboardButton("🏠 منوی اصلی")]', body)

    def test_admin_menu_keeps_primary_sections_in_two_column_rows(self):
        body = self._function_source("persistent_admin_keyboard")
        self.assertIn('[KeyboardButton("👥 مشتریان"), KeyboardButton("💰 امور مالی")]', body)
        self.assertIn('[KeyboardButton("🎬 آرشیو سریال‌ها"), KeyboardButton("📨 کنترل ارسال")]', body)

    def test_reply_keyboards_remain_resizable_and_persistent(self):
        body = self._function_source("persistent_admin_keyboard")
        self.assertIn("resize_keyboard=True", body)
        self.assertIn("is_persistent=True", body)


if __name__ == "__main__":
    unittest.main()
