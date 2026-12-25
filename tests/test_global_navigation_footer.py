"""Repository-wide regression checks for shared navigation on inline menus."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class GlobalNavigationFooterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.functions = {
            node.name: node for node in cls.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def test_inline_keyboard_wrapper_keeps_navigation_out_of_message_buttons(self):
        node = self.functions["TelegramInlineKeyboardMarkup"]
        body = ast.get_source_segment(self.source, node)
        self.assertIn('kwargs.pop("navigation", True)', body)
        self.assertIn("_SHARED_BOTTOM_NAV_LABELS", body)
        self.assertIn("cleaned_rows.append(cleaned)", body)
        self.assertIn("_TelegramInlineKeyboardMarkup(cleaned_rows", body)
        self.assertNotIn('callback_data="home"', body)
        self.assertNotIn('callback_data="admin"', body)
        self.assertNotIn('callback_data="back"', body)
        self.assertNotIn("cleaned_rows.append(footer)", body)

    def test_inline_keyboard_wrapper_removes_legacy_navigation_duplicates(self):
        node = self.functions["TelegramInlineKeyboardMarkup"]
        body = ast.get_source_segment(self.source, node)
        self.assertIn("_SHARED_BOTTOM_NAV_LABELS", body)
        self.assertIn("cleaned_rows.append(cleaned)", body)

    def test_url_keyboard_fallback_preserves_navigation_choice(self):
        node = self.functions["InlineKeyboardMarkup"]
        body = ast.get_source_segment(self.source, node)
        self.assertIn(
            "TelegramInlineKeyboardMarkup(rows, navigation=navigation)",
            body,
        )

    def test_admin_text_and_media_handlers_set_owner_navigation_context(self):
        for name in ("admin_text", "admin_media"):
            body = ast.get_source_segment(self.source, self.functions[name])
            self.assertIn("_BOTTOM_NAV_ADMIN.set(is_admin(", body)

    def test_receipt_review_keyboard_is_rendered_for_admin_not_customer(self):
        body = ast.get_source_segment(self.source, self.functions["receipt"])
        self.assertIn("_BOTTOM_NAV_ADMIN.set(True)", body)
        self.assertIn("reply_markup=InlineKeyboardMarkup(buttons)", body)

    def test_vip_subscription_report_activates_persistent_admin_navigation(self):
        node = next(
            item for item in self.tree.body
            if isinstance(item, ast.AsyncFunctionDef) and item.name == "callbacks"
        )
        body = ast.get_source_segment(self.source, node)
        report_start = body.index('if action == "manage_subscriptions":')
        report_end = body.index('if action == "receipt_archive":', report_start)
        report = body[report_start:report_end]
        self.assertIn("reply_markup=persistent_back_only_keyboard(admin=True)", report)
        self.assertNotIn("reply_markup=persistent_admin_keyboard()", report)
        self.assertIn("q.message.reply_text(", report)
        self.assertIn("await q.edit_message_text(text=report_chunks[-1]", report)

    def test_raw_telegram_inline_constructor_is_only_used_by_shared_wrapper(self):
        direct = []
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id == "_TelegramInlineKeyboardMarkup":
                    direct.append(node)
        self.assertEqual(len(direct), 1)
        self.assertIs(direct[0].func, self.functions["TelegramInlineKeyboardMarkup"].body[-1].value.func)


if __name__ == "__main__":
    unittest.main()
