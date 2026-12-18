"""Regression guards for editing the existing Telegram navigation message."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def functions():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    return {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


class MenuMessageReuseTests(unittest.TestCase):
    def test_menu_editor_updates_saved_message_before_sending_fallback(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        node = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "_edit_or_send_menu_message"
        )
        body = ast.get_source_segment(source, node)
        self.assertIn('data.get("menu_message_id")', body)
        self.assertIn("context.bot.edit_message_text", body)
        self.assertIn("fallback_message.reply_text", body)
        self.assertIn('data["menu_message_id"]', body)
        self.assertIn('data["menu_message_chat_id"]', body)

    def test_start_records_the_welcome_menu_message_reference(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = functions()["start"]
        body = ast.get_source_segment(source, start)
        self.assertIn("welcome_message = await update.message.reply_text", body)
        self.assertIn('context.user_data["menu_message_id"] = welcome_message.message_id', body)
        self.assertIn('context.user_data["menu_message_chat_id"] = welcome_message.chat_id', body)

    def test_reply_keyboard_navigation_routes_to_saved_menu_editor(self):
        source = SOURCE.read_text(encoding="utf-8")
        dispatch = ast.get_source_segment(source, functions()["dispatch_bottom_action"])
        self.assertIn("_edit_or_send_menu_message(", dispatch)
        self.assertIn("_from_persistent_menu=True", dispatch)
        self.assertIn("edit_message_text=edit_saved_menu", dispatch)

    def test_home_and_admin_navigation_do_not_send_duplicate_menu_messages(self):
        source = SOURCE.read_text(encoding="utf-8")
        callbacks = ast.get_source_segment(source, functions()["callbacks"])
        self.assertIn('await q.edit_message_text("💎 منوی اصلی:"', callbacks)
        self.assertIn('await q.edit_message_text("⚙️ منوی مدیریت و راهبری:"', callbacks)
        self.assertNotIn('await q.message.reply_text("💎 منوی اصلی:"', callbacks)
        self.assertNotIn('await q.message.reply_text("⚙️ منوی مدیریت و راهبری:"', callbacks)

    def test_reply_keyboard_is_not_passed_to_edit_message_text(self):
        source = SOURCE.read_text(encoding="utf-8")
        callbacks = ast.get_source_segment(source, functions()["callbacks"])
        self.assertIn("not isinstance(markup, _TelegramInlineKeyboardMarkup)", callbacks)
        self.assertIn('kwargs.pop("reply_markup", None)', callbacks)
        self.assertIn("raw_q.edit_message_reply_markup(reply_markup=None)", callbacks)

    def test_home_navigation_preserves_saved_menu_reference_when_resetting_state(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertGreaterEqual(source.count('("menu_message_chat_id", "menu_message_id")'), 3)
        self.assertIn("context.user_data.update({key: value for key, value in menu_ref.items() if value is not None})", source)


if __name__ == "__main__":
    unittest.main()
