"""Regression tests for navigation on admin text-input prompts."""
import ast
import unittest
import textwrap
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class AdminInputNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = SOURCE.read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)
        cls.functions = {
            node.name: node for node in cls.tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def test_customer_lookup_entry_prompt_has_inline_navigation(self):
        body = ast.get_source_segment(
            self.source, self.functions["callbacks"]
        )
        start = body.index('if action == "customer_lookup":')
        end = body.index('if action == "vip_migration_review":', start)
        prompt = body[start:end]
        self.assertIn("reply_markup=AdminInlineKeyboardMarkup([])", prompt)

    def test_single_episode_upload_keeps_actions_and_adds_navigation(self):
        body = ast.get_source_segment(
            self.source, self.functions["admin_media"]
        )
        self.assertEqual(body.count("delete_markup = AdminInlineKeyboardMarkup(["), 2)
        self.assertIn("confirm_markup = AdminInlineKeyboardMarkup([", body)
        for action in (
            "episode_single_delete_confirm",
            "episode_single_confirm",
            "episode_single_edit_number",
            "episode_single_cancel",
        ):
            self.assertIn(f'callback_data="{action}"', body)

    def test_single_episode_number_errors_keep_bottom_navigation(self):
        body = ast.get_source_segment(
            self.source, self.functions["admin_text"]
        )
        start = body.index('if state == "episode_single_number":')
        end = body.index('\n    if state == ', start + 1)
        number_flow = textwrap.dedent(body[start:end])
        expected_messages = (
            "شماره باید عددی بین ۱ تا ۹۹۹۹ باشد",
            "قبلاً در آرشیو وجود دارد",
            "رکورد فایل محفوظ‌شده پیدا نشد",
            "فایل همچنان محفوظ است",
        )
        for message in expected_messages:
            self.assertIn(message, number_flow)
        tree = ast.parse(number_flow)
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "reply_text"
        ]
        for message in expected_messages:
            matching = [
                call for call in calls
                if message in ast.get_source_segment(number_flow, call)
            ]
            self.assertTrue(matching, message)
            for call in matching:
                markup = next(
                    (kw.value for kw in call.keywords if kw.arg == "reply_markup"),
                    None,
                )
                self.assertIsNotNone(markup, message)
                self.assertIsInstance(markup, ast.Call, message)
                self.assertIsInstance(markup.func, ast.Name, message)
                self.assertEqual(markup.func.id, "persistent_back_only_keyboard", message)


if __name__ == "__main__":
    unittest.main()
