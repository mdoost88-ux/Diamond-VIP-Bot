"""Regression checks for redundant admin navigation and receipt notices."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class QuietAdminNavigationAndReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.callbacks = next(
            node for node in cls.tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )

    def test_admin_route_does_not_send_a_separate_navigation_menu_message(self):
        target = next(
            node for node in ast.walk(self.callbacks)
            if isinstance(node, ast.If)
            and "target_menu == 'admin' or target_menu == 'content'" in ast.unparse(node.test).replace('"', "'")
        )
        block = ast.get_source_segment(self.source, target)
        self.assertNotIn("منوی مدیریت و راهبری", block)
        self.assertNotIn("persistent_admin_keyboard(", block)

    def test_receipt_view_sends_receipt_without_followup_notice(self):
        target = next(
            node for node in ast.walk(self.callbacks)
            if isinstance(node, ast.If)
            and "action.startswith('receipt_view_')" in ast.unparse(node.test)
        )
        block = ast.get_source_segment(self.source, target)
        self.assertIn("send_document", block)
        self.assertIn("send_photo", block)
        self.assertNotIn("رسید دوباره برای مدیر ارسال شد", block)
        self.assertNotIn("reply_text", block)


if __name__ == "__main__":
    unittest.main()
