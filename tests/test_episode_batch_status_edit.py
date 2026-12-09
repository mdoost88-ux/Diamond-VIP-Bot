"""Regression tests for editing the episode-batch status in place."""
import ast
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))


def find_function(name):
    return next(
        node for node in TREE.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    )


class EpisodeBatchStatusEditTests(unittest.TestCase):
    def test_status_helper_never_creates_a_replacement_message(self):
        helper = find_function("_edit_episode_batch_status")
        called_methods = {
            node.func.attr
            for node in ast.walk(helper)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertIn("edit_message_text", called_methods)
        self.assertNotIn("send_message", called_methods)
        self.assertNotIn("reply_text", called_methods)

    def test_status_helper_accepts_the_message_id_from_refresh_callback(self):
        helper = find_function("_edit_episode_batch_status")
        parameters = {arg.arg for arg in helper.args.args}
        self.assertIn("status_message_id", parameters)

        callbacks = find_function("callbacks")
        refresh_call = next(
            node for node in ast.walk(callbacks)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_edit_episode_batch_status"
            and any(keyword.arg == "status_message_id" for keyword in node.keywords)
        )
        keyword = next(k for k in refresh_call.keywords if k.arg == "status_message_id")
        self.assertIsInstance(keyword.value, ast.Attribute)
        self.assertEqual(keyword.value.attr, "message_id")


if __name__ == "__main__":
    unittest.main()
