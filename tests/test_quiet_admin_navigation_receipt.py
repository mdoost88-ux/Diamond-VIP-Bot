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

    def test_admin_section_renders_persistent_navigation_in_same_menu(self):
        target = next(
            node for node in ast.walk(self.callbacks)
            if isinstance(node, ast.If)
            and "action.startswith('admin_sec_') or action.startswith('admin_section_page_')"
                in ast.unparse(node.test).replace('"', "'")
        )
        block = ast.get_source_segment(self.source, target)
        self.assertIn("reply_markup=InlineKeyboardMarkup(rows)", block)
        self.assertNotIn("reply_markup=TelegramInlineKeyboardMarkup(rows)", block)

        helper = next(
            node for node in self.tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "InlineKeyboardMarkup"
        )
        helper_source = ast.get_source_segment(self.source, helper)
        self.assertIn("keyboard_rows.append(footer)", helper_source)
        self.assertIn('"⚙️ پنل مدیریت"', helper_source)
        self.assertIn('"🏠 منوی اصلی"', helper_source)
        self.assertIn('"🔙 بازگشت"', helper_source)

    def test_receipt_view_sends_receipt_without_success_followup_notice(self):
        target = next(
            node for node in ast.walk(self.callbacks)
            if isinstance(node, ast.If)
            and "action.startswith('receipt_view_')" in ast.unparse(node.test)
        )
        block = ast.get_source_segment(self.source, target)
        self.assertIn("send_document", block)
        self.assertIn("send_photo", block)

        missing_receipt = next(
            node for node in ast.walk(target)
            if isinstance(node, ast.If) and ast.unparse(node.test) == "not row"
        )
        error_reply_calls = [
            node for node in ast.walk(missing_receipt)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "reply_text"
        ]
        all_reply_calls = [
            node for node in ast.walk(target)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "reply_text"
        ]
        self.assertEqual(len(error_reply_calls), 1)
        self.assertEqual(len(all_reply_calls), 1)
        self.assertLessEqual(missing_receipt.lineno, error_reply_calls[0].lineno)
        self.assertLessEqual(error_reply_calls[0].lineno, missing_receipt.end_lineno)


    def test_receipt_archive_keeps_home_admin_and_back_navigation(self):
        target = next(
            node for node in self.tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "render_receipt_archive"
        )
        block = ast.get_source_segment(self.source, target)
        self.assertIn("AdminInlineKeyboardMarkup(buttons)", block)
        self.assertIn("callback_data='home'", block)
        self.assertIn("callback_data='admin'", block)
        self.assertIn("callback_data='back'", block)
        self.assertIn("receipt_view_", block)
        self.assertIn("receipt_delete_", block)
        self.assertIn("receipt_filter_customer", block)


    def test_other_admin_pages_keep_home_admin_and_back_navigation(self):
        for function_name in (
            "show_failed_deliveries",
            "render_pending_orders",
            "render_customer_history",
        ):
            target = next(
                node for node in self.tree.body
                if isinstance(node, ast.AsyncFunctionDef) and node.name == function_name
            )
            block = ast.get_source_segment(self.source, target)
            self.assertIn("AdminInlineKeyboardMarkup", block, function_name)
            for action in ("home", "back"):
                self.assertIn(f'callback_data="{action}"', block, function_name)

        inactive = next(
            node for node in ast.walk(self.callbacks)
            if isinstance(node, ast.If)
            and ast.unparse(node.test).replace('"', "'") == "action == 'manage_inactive'"
        )
        inactive_block = ast.get_source_segment(self.source, inactive)
        for action in ("home", "back"):
            self.assertIn(f'callback_data="{action}"', inactive_block)

        migration = next(
            node for node in ast.walk(self.callbacks)
            if isinstance(node, ast.If)
            and ast.unparse(node.test).replace('"', "'") == "action == 'vip_migration_review'"
        )
        migration_block = ast.get_source_segment(self.source, migration)
        for action in ("home", "back"):
            self.assertIn(f'callback_data="{action}"', migration_block)


if __name__ == "__main__":
    unittest.main()
