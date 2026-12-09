"""Static regression checks for the archived-receipt delete callback UI."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class ReceiptDeleteCallbackUiTests(unittest.TestCase):
    def test_delete_confirmation_uses_inline_keyboard_and_fallback(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        callbacks = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        target = next(
            node for node in ast.walk(callbacks)
            if isinstance(node, ast.If)
            and "action.startswith('receipt_delete_')" in ast.unparse(node.test)
            and "receipt_delete_confirm_" in ast.unparse(node.test)
        )
        block = ast.get_source_segment(source, target)
        self.assertIn("TelegramInlineKeyboardMarkup", block)
        self.assertIn("raw_q.message.edit_text", block)
        self.assertIn("raw_q.message.reply_text", block)
        self.assertIn("except Exception", block)

    def test_delete_confirmation_never_uses_reply_keyboard_helper(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        callbacks = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        target = next(
            node for node in ast.walk(callbacks)
            if isinstance(node, ast.If)
            and "action.startswith('receipt_delete_')" in ast.unparse(node.test)
            and "receipt_delete_confirm_" in ast.unparse(node.test)
        )
        block = ast.get_source_segment(source, target)
        self.assertNotIn("reply_markup=InlineKeyboardMarkup(", block)


if __name__ == "__main__":
    unittest.main()
