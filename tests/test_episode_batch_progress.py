"""Isolated regression tests for episode batch upload progress."""
import ast
import asyncio
import logging
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class FakeButton:
    def __init__(self, text, callback_data=None):
        self.text = text
        self.callback_data = callback_data


class FakeMarkup:
    def __init__(self, keyboard):
        self.inline_keyboard = keyboard


class FakeRetryAfter(Exception):
    pass


def load_helpers(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {
        "_episode_batch_queue_view",
        "_save_episode_batch_status_reference",
        "_edit_episode_batch_status",
    }
    nodes = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in wanted
    ]
    found = {node.name for node in nodes}
    if found != wanted:
        raise AssertionError(f"Missing helpers: {sorted(wanted - found)}")

    namespace = {
        "db": db,
        "stamp": lambda: "2026-12-16T12:00:00+00:00",
        "InlineKeyboardButton": FakeButton,
        "TelegramInlineKeyboardMarkup": FakeMarkup,
        "clean_user_message_text": lambda value: value,
        "RetryAfter": FakeRetryAfter,
        "asyncio": asyncio,
        "log": logging.getLogger("episode_batch_test"),
    }
    exec(
        compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"),
        namespace,
    )
    return namespace


class FakeBot:
    def __init__(self, edit_result=None, edit_error=None):
        self.edit_result = edit_result
        self.edit_error = edit_error
        self.edits = []
        self.sends = []

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        if self.edit_error:
            raise self.edit_error
        return self.edit_result

    async def send_message(self, **kwargs):
        self.sends.append(kwargs)
        return SimpleNamespace(message_id=999, chat_id=kwargs["chat_id"])


class EpisodeBatchProgressTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""
            CREATE TABLE episode_batch_sessions (
                id INTEGER PRIMARY KEY,
                status TEXT,
                status_chat_id INTEGER,
                status_message_id INTEGER,
                updated_at TEXT
            )
        """)
        self.db.execute(
            "INSERT INTO episode_batch_sessions "
            "(id,status,status_chat_id,status_message_id) "
            "VALUES (1,'collecting',100,200)"
        )
        self.db.commit()
        self.helpers = load_helpers(self.db)

    def tearDown(self):
        self.db.close()

    def test_queue_view_shows_received_and_remaining_counts(self):
        text, markup = self.helpers["_episode_batch_queue_view"]({
            "session_id": 1,
            "expected_count": 3,
            "items": [
                {"file_name": "episode_01.mp4"},
                {"file_name": "episode_02.mp4"},
            ],
        })

        self.assertIn("دریافت‌شده: 2 از 3", text)
        self.assertIn("باقی‌مانده برای آپلود: 1 فایل", text)
        self.assertIn("episode_01.mp4", text)
        self.assertIsInstance(markup, FakeMarkup)

    def test_queue_view_handles_empty_batch(self):
        text, _ = self.helpers["_episode_batch_queue_view"]({
            "session_id": 1,
            "expected_count": 3,
            "items": [],
        })

        self.assertIn("دریافت‌شده: 0 از 3", text)
        self.assertIn("باقی‌مانده برای آپلود: 3 فایل", text)
        self.assertIn("هنوز فایلی دریافت نشده است", text)

    def test_status_update_edits_existing_message(self):
        bot = FakeBot(edit_result="edited")
        collecting = {
            "session_id": 1,
            "status_chat_id": 100,
            "status_message_id": 200,
            "expected_count": 3,
            "items": [{"file_name": "episode_01.mp4"}],
        }

        result = asyncio.run(
            self.helpers["_edit_episode_batch_status"](
                bot, collecting, 100, "progress"
            )
        )

        self.assertEqual(result, "edited")
        self.assertEqual(len(bot.edits), 1)
        self.assertEqual(bot.edits[0]["message_id"], 200)
        self.assertEqual(bot.edits[0]["chat_id"], 100)
        self.assertEqual(bot.sends, [])

        row = self.db.execute(
            "SELECT status_chat_id,status_message_id "
            "FROM episode_batch_sessions WHERE id=1"
        ).fetchone()
        self.assertEqual(row, (100, 200))

    def test_unchanged_message_does_not_create_replacement(self):
        bot = FakeBot(edit_error=Exception("Message is not modified"))
        collecting = {
            "session_id": 1,
            "status_chat_id": 100,
            "status_message_id": 200,
            "expected_count": 3,
            "items": [],
        }

        result = asyncio.run(
            self.helpers["_edit_episode_batch_status"](
                bot, collecting, 100, "same progress"
            )
        )

        self.assertIsNone(result)
        self.assertEqual(len(bot.edits), 1)
        self.assertEqual(bot.sends, [])

    def test_failed_edit_does_not_create_replacement_message(self):
        bot = FakeBot(edit_error=Exception("Bad Request: message to edit not found"))
        collecting = {
            "session_id": 1,
            "status_chat_id": 100,
            "status_message_id": 200,
            "expected_count": 3,
            "items": [{"file_name": "episode_01.mp4"}],
        }

        result = asyncio.run(
            self.helpers["_edit_episode_batch_status"](
                bot, collecting, 100, "progress"
            )
        )

        self.assertIsNone(result)
        self.assertEqual(len(bot.edits), 1)
        self.assertEqual(bot.edits[0]["message_id"], 200)
        self.assertEqual(bot.sends, [])

    def test_missing_status_message_id_does_not_send_replacement(self):
        bot = FakeBot()
        collecting = {
            "session_id": 1,
            "status_chat_id": 100,
            "status_message_id": None,
            "expected_count": 3,
            "items": [],
        }

        result = asyncio.run(
            self.helpers["_edit_episode_batch_status"](
                bot, collecting, 100, "progress"
            )
        )

        self.assertIsNone(result)
        self.assertEqual(bot.edits, [])
        self.assertEqual(bot.sends, [])


    def test_admin_media_persists_then_reloads_and_edits_status_per_file(self):
        """Guard the real admin_media upload branch's progress-update sequence."""
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        admin_media = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_media"
        )

        upload_branch = next(
            (
                node for node in ast.walk(admin_media)
                if isinstance(node, ast.If)
                and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Call)
                and isinstance(node.test.left.func, ast.Attribute)
                and node.test.left.func.attr == "get"
                and any(
                    isinstance(comparator, ast.Constant)
                    and comparator.value == "episode_batch_collect"
                    for comparator in node.test.comparators
                )
            ),
            None,
        )
        self.assertIsNotNone(upload_branch, "admin_media must retain the episode batch upload branch")

        calls = sorted(
            (
                (node.lineno, node.func.id if isinstance(node.func, ast.Name)
                 else node.func.attr if isinstance(node.func, ast.Attribute) else "")
                for node in ast.walk(upload_branch)
                if isinstance(node, ast.Call)
            ),
            key=lambda item: item[0],
        )
        names = [name for _, name in calls]

        def position(name):
            matches = [index for index, item in enumerate(names) if item == name]
            self.assertTrue(matches, f"Expected {name} call in episode upload branch")
            return matches[-1]

        insert_index = next(
            (
                index for index, node in enumerate(ast.walk(upload_branch))
                if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "execute"
                and isinstance(node.args[0], ast.Constant)
                and "INSERT OR IGNORE INTO episode_batch_items" in str(node.args[0].value)
            ),
            None,
        )
        self.assertIsNotNone(insert_index, "Each received episode must be persisted to SQLite")

        # Use source line positions for the ordered persistence/reload/render/edit
        # sequence; this verifies the wiring in admin_media, not Telegram itself.
        line_for = {}
        for node in ast.walk(upload_branch):
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else ""
                )
                if name in {"commit", "_load_episode_batch_collecting",
                            "_episode_batch_queue_view", "_edit_episode_batch_status"}:
                    line_for.setdefault(name, node.lineno)

        self.assertIn("commit", line_for)
        self.assertIn("_load_episode_batch_collecting", line_for)
        self.assertIn("_episode_batch_queue_view", line_for)
        self.assertIn("_edit_episode_batch_status", line_for)

        insert_line = min(
            node.lineno for node in ast.walk(upload_branch)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and "INSERT OR IGNORE INTO episode_batch_items" in str(node.args[0].value)
        )
        ordered_lines = [
            insert_line,
            line_for["commit"],
            line_for["_load_episode_batch_collecting"],
            line_for["_episode_batch_queue_view"],
            line_for["_edit_episode_batch_status"],
        ]
        self.assertEqual(
            ordered_lines,
            sorted(ordered_lines),
            "Expected DB insert -> commit -> reload committed queue -> render counts -> edit existing status",
        )


if __name__ == "__main__":
    unittest.main()
