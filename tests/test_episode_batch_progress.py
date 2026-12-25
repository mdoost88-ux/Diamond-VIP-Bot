"""Isolated regression tests for episode batch upload progress."""
import ast
import asyncio
import logging
import sqlite3
import time as _db_time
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
        "_episode_missing_slots",
        "_save_episode_batch_status_reference",
        "_edit_episode_batch_status",
        "_queue_episode_batch_status",
        "_episode_batch_status_worker",
        "_drain_episode_batch_status",
        "_episode_batch_status_queue_active",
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
        "_EPISODE_BATCH_STATUS_QUEUES": {},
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
                status_received_count INTEGER NOT NULL DEFAULT -1,
                updated_at TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                category TEXT,
                active INTEGER,
                deleted_at TEXT,
                planned_episode_count INTEGER DEFAULT 0,
                parent_id INTEGER,
                episode_number INTEGER,
                file_id TEXT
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

    def test_missing_slots_include_unuploaded_planned_numbers_only(self):
        self.db.execute(
            "INSERT INTO products(id,category,active,planned_episode_count) VALUES(10,'series',1,5)"
        )
        self.db.executemany(
            "INSERT INTO products(id,category,active,parent_id,episode_number,file_id) "
            "VALUES(?,?,?,?,?,?)",
            [
                (11, "episode", 1, 10, 1, "file-1"),
                (12, "episode", 1, 10, 3, "file-3"),
                (13, "episode", 0, 10, 4, "pending-4"),
                (14, "episode", 1, 10, 8, "outside-plan"),
            ],
        )
        self.assertEqual(self.helpers["_episode_missing_slots"](10, 5), [2, 4, 5])

    def test_missing_slots_are_all_planned_when_no_episode_has_a_file(self):
        self.db.execute(
            "INSERT INTO products(id,category,active,planned_episode_count) VALUES(30,'series',1,4)"
        )
        self.assertEqual(self.helpers["_episode_missing_slots"](30, 4), [1, 2, 3, 4])

    def test_missing_slots_do_not_guess_trailing_episodes_without_plan(self):
        self.db.execute(
            "INSERT INTO products(id,category,active,planned_episode_count) VALUES(20,'series',1,0)"
        )
        self.db.execute(
            "INSERT INTO products(id,category,active,parent_id,episode_number,file_id) "
            "VALUES(21,'episode',1,20,2,'file-2')"
        )
        self.assertEqual(self.helpers["_episode_missing_slots"](20, 0), [1])

    def test_queue_view_shows_received_and_remaining_counts_for_variable_batch_sizes(self):
        for expected in (2, 5, 10, 20):
            with self.subTest(expected=expected):
                received = expected - 1
                text, markup = self.helpers["_episode_batch_queue_view"]({
                    "session_id": 1,
                    "expected_count": expected,
                    "items": [
                        {"file_name": f"episode_{index:02d}.mp4"}
                        for index in range(1, received + 1)
                    ],
                })

                self.assertEqual(text.splitlines(), [
                    f"تعداد کل فایل‌ها: {expected}",
                    f"دریافتی: {received}",
                    "باقی‌مانده: 1",
                ])
                self.assertNotIn("episode_01.mp4", text)
                self.assertIsInstance(markup, FakeMarkup)

    def test_queue_view_handles_empty_batch(self):
        text, _ = self.helpers["_episode_batch_queue_view"]({
            "session_id": 1,
            "expected_count": 3,
            "items": [],
        })

        self.assertEqual(text.splitlines(), [
            "تعداد کل فایل‌ها: 3",
            "دریافتی: 0",
            "باقی‌مانده: 3",
        ])


    def test_queued_progress_snapshots_render_in_order_on_same_message(self):
        bot = FakeBot(edit_result="edited")
        base = {
            "session_id": 1,
            "status_chat_id": 100,
            "status_message_id": 200,
            "expected_count": 3,
            "items": [],
        }

        async def run():
            for received in (1, 2):
                snapshot = dict(base)
                snapshot["items"] = [{"file_name": f"episode_{received:02d}.mp4"}]
                await self.helpers["_queue_episode_batch_status"](
                    bot, snapshot, 100,
                    f"تعداد کل فایل‌ها: 3\nدریافتی: {received}\nباقی‌مانده: {3-received}",
                    None,
                )
            await self.helpers["_drain_episode_batch_status"](1)

        asyncio.run(run())
        self.assertEqual(
            [edit["text"].splitlines()[1] for edit in bot.edits],
            ["دریافتی: 1", "دریافتی: 2"],
        )
        self.assertEqual([edit["message_id"] for edit in bot.edits], [200, 200])
        self.assertEqual([edit["chat_id"] for edit in bot.edits], [100, 100])
        self.assertEqual(bot.sends, [])

    def test_drain_waits_for_queued_progress_before_returning(self):
        bot = FakeBot(edit_result="edited")
        collecting = {
            "session_id": 1, "status_chat_id": 100, "status_message_id": 200,
            "expected_count": 3, "items": [{"file_name": "episode_01.mp4"}],
        }

        async def run():
            await self.helpers["_queue_episode_batch_status"](
                bot, collecting, 100, "progress 1", None
            )
            second = dict(collecting)
            second["items"] = collecting["items"] + [{"file_name": "episode_02.mp4"}]
            await self.helpers["_queue_episode_batch_status"](
                bot, second, 100, "progress 2", None
            )
            self.assertEqual(bot.edits, [])
            await self.helpers["_drain_episode_batch_status"](1)
            return len(bot.edits)

        self.assertEqual(asyncio.run(run()), 2)
        self.assertEqual([edit["text"] for edit in bot.edits], ["progress 1", "progress 2"])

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

        self.assertEqual(result, "updated")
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

        self.assertEqual(result, "unchanged")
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

        self.assertEqual(result, "failed")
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

        self.assertEqual(result, "failed")
        self.assertEqual(bot.edits, [])
        self.assertEqual(bot.sends, [])


    def test_admin_media_persists_then_reloads_and_renders_one_preview_per_file(self):
        """Guard durable insert -> reload -> single preview render wiring."""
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
        self.assertIsNotNone(upload_branch)

        calls = [
            (node.lineno, node.func.id if isinstance(node.func, ast.Name)
             else node.func.attr if isinstance(node.func, ast.Attribute) else "")
            for node in ast.walk(upload_branch) if isinstance(node, ast.Call)
        ]
        line_for = {}
        for line, name in sorted(calls):
            if name in {"commit", "_load_episode_batch_collecting", "_finish_episode_batch_job"}:
                line_for.setdefault(name, line)
        self.assertEqual(
            set(line_for),
            {"commit", "_load_episode_batch_collecting", "_finish_episode_batch_job"},
        )
        insert_line = min(
            node.lineno for node in ast.walk(upload_branch)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "execute"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and "INSERT OR IGNORE INTO episode_batch_items" in str(node.args[0].value)
        )
        ordered = [insert_line, line_for["commit"],
                   line_for["_load_episode_batch_collecting"],
                   line_for["_finish_episode_batch_job"]]
        self.assertEqual(ordered, sorted(ordered))
        names = [name for _, name in calls]
        self.assertIn("_queue_episode_batch_status", names)
        self.assertIn("_episode_batch_queue_view", names)





class FakeIncomingMessage:
    def __init__(self, message_id, file_id, file_unique_id, file_name,
                 media_group_id=None):
        self.message_id = message_id
        self.chat_id = 100
        self.media_group_id = media_group_id
        self.document = SimpleNamespace(
            file_id=file_id,
            file_unique_id=file_unique_id,
            file_name=file_name,
        )
        self.video = None
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        return SimpleNamespace(chat_id=self.chat_id, message_id=900 + len(self.replies))


def load_admin_media_upload_branch(db):
    """Compile the real admin_media episode_batch_collect branch with isolated fakes."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    admin_media = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_media"
    )
    branch = next(
        (
            node for node in ast.walk(admin_media)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Call)
            and isinstance(node.test.left.func, ast.Attribute)
            and node.test.left.func.attr == "get"
            and any(
                isinstance(value, ast.Constant)
                and value.value == "episode_batch_collect"
                for value in node.test.comparators
            )
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "_media_identity"
                for child in ast.walk(node)
            )
        ),
        None,
    )
    if branch is None:
        raise AssertionError("Could not locate the real admin_media upload branch")

    namespace = load_helpers(db)
    loader = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_load_episode_batch_collecting"
    )
    exec(compile(ast.Module(body=[loader], type_ignores=[]), str(SOURCE), "exec"), namespace)

    async def finish_job(*args, **kwargs):
        namespace.setdefault("finish_calls", []).append((args, kwargs))

    namespace.update({
        "db": db,
        "_db_time": _db_time,
        "_media_identity": lambda msg: (
            msg.document.file_id,
            "document",
            msg.document.file_unique_id,
            msg.document.file_name,
        ),
        "_episode_filename_number": lambda name: (
            int(__import__("re").search(r"(\\d+)", name).group(1))
            if __import__("re").search(r"(\\d+)", name) else 0
        ),
        "_find_episode_duplicate": lambda *args, **kwargs: None,
        "_normalize_episode_filename": lambda value: str(value or "").strip().lower(),
        "admin_can_text_state": lambda user_id, state: state == "episode_batch_collect",
        "_finish_episode_batch_job": finish_job,
        "_queue_episode_batch_status": namespace["_edit_episode_batch_status"],
    })
    args = ast.arguments(
        posonlyargs=[],
        args=[ast.arg(arg="context"), ast.arg(arg="update"), ast.arg(arg="msg")],
        vararg=None,
        kwonlyargs=[],
        kw_defaults=[],
        kwarg=None,
        defaults=[],
    )
    wrapper = ast.AsyncFunctionDef(
        name="run_upload_branch",
        args=args,
        body=[branch],
        decorator_list=[],
        returns=None,
        type_comment=None,
    )
    module = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace["run_upload_branch"], namespace


class AdminMediaUploadIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT,
                category TEXT,
                active INTEGER,
                deleted_at TEXT,
                planned_episode_count INTEGER DEFAULT 0,
                parent_id INTEGER,
                episode_number INTEGER,
                file_id TEXT
            );
            CREATE TABLE episode_batch_sessions (
                id INTEGER PRIMARY KEY,
                status TEXT,
                status_chat_id INTEGER,
                status_message_id INTEGER,
                status_received_count INTEGER NOT NULL DEFAULT -1,
                updated_at TEXT,
                parent_id INTEGER,
                expected_count INTEGER
            );
            CREATE TABLE episode_batch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id INTEGER,
                file_id TEXT,
                file_type TEXT,
                source_chat_id INTEGER,
                source_message_id INTEGER,
                file_unique_id TEXT,
                file_name TEXT,
                UNIQUE(session_id, source_message_id)
            );
            INSERT INTO products (id,name,category,active,deleted_at,planned_episode_count) VALUES (7, 'آزمایش سریال', 'series', 1, NULL, 3);
            INSERT INTO episode_batch_sessions
                (id,status,status_chat_id,status_message_id,updated_at,parent_id,expected_count)
                VALUES (11,'collecting',100,200,'2026-12-16T12:00:00+00:00',7,3);
        """)
        self.bot = FakeBot()
        self.context = SimpleNamespace(
            user_data={
                "admin_state": "episode_batch_collect",
                "episode_batch_collect": {
                    "session_id": 11,
                    "parent_id": 7,
                    "parent_name": "آزمایش سریال",
                    "expected_count": 3,
                    "items": [],
                    "status_chat_id": 100,
                    "status_message_id": 200,
                },
            },
            bot=self.bot,
        )
        self.update = SimpleNamespace(effective_user=SimpleNamespace(id=1))
        self.run_upload, self.namespace = load_admin_media_upload_branch(self.db)

    def tearDown(self):
        self.db.close()

    def test_real_admin_media_branch_requests_one_preview_after_each_album_file(self):
        # Telegram delivers album members as separate Message updates. Every
        # update must be durably counted and invoke exactly one preview render.
        first = FakeIncomingMessage(501, "file-1", "unique-1", "episode_01.mp4", "album-77")
        second = FakeIncomingMessage(502, "file-2", "unique-2", "episode_02.mp4", "album-77")
        third = FakeIncomingMessage(503, "file-3", "unique-3", "episode_03.mp4", "album-77")

        asyncio.run(self.run_upload(self.context, self.update, first))
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM episode_batch_items WHERE session_id=11"
        ).fetchone()[0], 1)
        self.assertEqual(len(self.bot.edits), 1)
        self.assertEqual(self.bot.edits[-1]["message_id"], 200)
        self.assertEqual(self.bot.edits[-1]["text"].splitlines(), [
            "تعداد کل فایل‌ها: 3", "دریافتی: 1", "باقی‌مانده: 2"
        ])
        self.assertEqual(self.db.execute(
            "SELECT status_received_count FROM episode_batch_sessions WHERE id=11"
        ).fetchone()[0], 1)
        self.assertEqual(self.namespace.get("finish_calls", []), [])

        asyncio.run(self.run_upload(self.context, self.update, second))
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM episode_batch_items WHERE session_id=11"
        ).fetchone()[0], 2)
        self.assertEqual(len(self.bot.edits), 2)
        self.assertEqual(self.bot.edits[-1]["message_id"], 200)
        self.assertEqual(self.bot.edits[-1]["text"].splitlines(), [
            "تعداد کل فایل‌ها: 3", "دریافتی: 2", "باقی‌مانده: 1"
        ])
        self.assertEqual(self.db.execute(
            "SELECT status_received_count FROM episode_batch_sessions WHERE id=11"
        ).fetchone()[0], 2)
        self.assertEqual(self.namespace.get("finish_calls", []), [])

        # Repeated delivery of the same Telegram message is idempotent.
        asyncio.run(self.run_upload(self.context, self.update, second))
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM episode_batch_items WHERE session_id=11"
        ).fetchone()[0], 2)
        self.assertEqual(len(self.bot.edits), 2)

        # Only the final requested file runs the final preview path.
        asyncio.run(self.run_upload(self.context, self.update, third))
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM episode_batch_items WHERE session_id=11"
        ).fetchone()[0], 3)
        calls = self.namespace.get("finish_calls", [])
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[-1][1].get("preview_only"), False)
        self.assertEqual(len(self.bot.edits), 3)




def load_finish_received_callback():
    """Compile the real finish-received callback branch with isolated fakes."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    callbacks = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
    )
    branch = next(
        (
            node for node in ast.walk(callbacks)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "action"
            and any(
                isinstance(value, ast.Constant)
                and value.value == "episode_batch_finish_received"
                for value in node.test.comparators
            )
        ),
        None,
    )
    if branch is None:
        raise AssertionError("Could not locate episode_batch_finish_received callback")

    namespace = {"is_admin": lambda uid: True}

    async def finish_job(*args):
        namespace.setdefault("finish_calls", []).append(args)

    namespace["_finish_episode_batch_job"] = finish_job
    wrapper = ast.AsyncFunctionDef(
        name="run_finish_received_callback",
        args=ast.arguments(
            posonlyargs=[],
            args=[ast.arg(arg="action"), ast.arg(arg="uid"),
                  ast.arg(arg="q"), ast.arg(arg="context")],
            vararg=None,
            kwonlyargs=[],
            kw_defaults=[],
            kwarg=None,
            defaults=[],
        ),
        body=[branch],
        decorator_list=[],
        returns=None,
        type_comment=None,
    )
    module = ast.fix_missing_locations(ast.Module(body=[wrapper], type_ignores=[]))
    exec(compile(module, str(SOURCE), "exec"), namespace)
    return namespace["run_finish_received_callback"], namespace


class FinishReceivedCallbackTests(unittest.TestCase):
    def setUp(self):
        self.run_callback, self.namespace = load_finish_received_callback()
        self.context = SimpleNamespace(user_data={})
        self.message = FakeIncomingMessage(700, "unused", "unused", "unused")
        self.query = SimpleNamespace(message=self.message)

    def test_finish_received_publishes_received_files(self):
        collecting = {
            "session_id": 11,
            "expected_count": 3,
            "items": [{"file_id": "f1"}, {"file_id": "f2"}],
        }
        self.context.user_data["episode_batch_collect"] = collecting

        asyncio.run(self.run_callback(
            "episode_batch_finish_received", 1, self.query, self.context
        ))

        self.assertIs(
            self.context.user_data["episode_batch_collect"], collecting
        )
        self.assertTrue(collecting["publish_received"])
        self.assertEqual(len(self.namespace.get("finish_calls", [])), 1)
        self.assertEqual(
            self.namespace["finish_calls"][0],
            (self.context, 1, self.message.chat_id),
        )
        self.assertEqual(self.message.replies, [])

    def test_finish_received_with_empty_queue_does_not_finish(self):
        self.context.user_data["episode_batch_collect"] = {
            "session_id": 11,
            "expected_count": 3,
            "items": [],
        }

        asyncio.run(self.run_callback(
            "episode_batch_finish_received", 1, self.query, self.context
        ))

        self.assertEqual(
            self.message.replies, ["هنوز هیچ فایلی دریافت نشده است."]
        )
        self.assertEqual(self.namespace.get("finish_calls", []), [])
        self.assertNotIn(
            "publish_received",
            self.context.user_data["episode_batch_collect"],
        )


class RefreshCallbackAcknowledgementTests(unittest.TestCase):
    def test_manual_refresh_acknowledges_callback_before_database_work(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        callbacks = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        refresh = next(
            node for node in ast.walk(callbacks)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.BoolOp)
            and any(
                isinstance(child, ast.Compare)
                and isinstance(child.left, ast.Name)
                and child.left.id == "action"
                and any(
                    isinstance(value, ast.Constant)
                    and value.value == "episode_batch_queue_status"
                    for value in child.comparators
                )
                for child in node.test.values
            )
        )
        ack_line = next(
            node.lineno for node in ast.walk(refresh)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Name)
            and node.value.func.value.id == "q"
            and node.value.func.attr == "answer"
            and not node.value.args
        )
        db_line = next(
            node.lineno for node in ast.walk(refresh)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_load_episode_batch_collecting"
        )
        self.assertLess(ack_line, db_line)


    def test_invalid_refresh_session_edits_existing_message_without_second_answer(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        callbacks = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        refresh = next(
            node for node in ast.walk(callbacks)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.BoolOp)
            and any(
                isinstance(child, ast.Compare)
                and isinstance(child.left, ast.Name)
                and child.left.id == "action"
                and any(
                    isinstance(value, ast.Constant)
                    and value.value == "episode_batch_queue_status"
                    for value in child.comparators
                )
                for child in node.test.values
            )
        )
        invalid_handler = next(
            node for node in ast.walk(refresh)
            if isinstance(node, ast.ExceptHandler)
            and isinstance(node.type, ast.Tuple)
            and {item.id for item in node.type.elts if isinstance(item, ast.Name)}
                == {"TypeError", "ValueError"}
        )
        awaited_calls = [
            node.value for node in invalid_handler.body
            if isinstance(node, ast.Expr) and isinstance(node.value, ast.Await)
        ]
        self.assertEqual(len(awaited_calls), 1)
        call = awaited_calls[0].value
        self.assertIsInstance(call, ast.Call)
        self.assertIsInstance(call.func, ast.Name)
        self.assertEqual(call.func.id, "_edit_episode_batch_status")
        self.assertFalse(any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "q"
            and node.func.attr == "answer"
            for node in ast.walk(invalid_handler)
        ))



class PendingSingleEpisodeDeleteTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, parent_id INTEGER, category TEXT,
                deleted_at TEXT, active INTEGER, episode_number INTEGER,
                source_chat_id INTEGER, source_message_id INTEGER
            );
        """)
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef)
                        and node.name == "_delete_pending_single_episode")
        namespace = {"db": self.db}
        exec(compile(ast.fix_missing_locations(ast.Module(
            body=[function], type_ignores=[])), str(SOURCE), "exec"), namespace)
        self.delete_pending = namespace["_delete_pending_single_episode"]

    def tearDown(self):
        self.db.close()

    def _add_row(self, product_id, parent_id=7, category="episode",
                 deleted_at=None, active=0, episode_number=-1,
                 source_chat_id=100, source_message_id=500):
        self.db.execute(
            "INSERT INTO products VALUES (?,?,?,?,?,?,?,?)",
            (product_id, parent_id, category, deleted_at, active,
             episode_number, source_chat_id, source_message_id),
        )
        self.db.commit()

    def test_deletes_only_new_inactive_unnumbered_pending_file(self):
        self._add_row(1)
        result = self.delete_pending({
            "can_delete": True, "pending_product_id": 1, "parent_id": 7
        })
        self.assertEqual(result, {
            "product_id": 1, "source_chat_id": 100, "source_message_id": 500
        })
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 0)

    def test_refuses_to_delete_active_or_numbered_archive_episode(self):
        for product_id, active, number in ((1, 1, -1), (2, 0, 8), (3, 1, 8)):
            self._add_row(product_id, active=active, episode_number=number)
            self.assertIsNone(self.delete_pending({
                "can_delete": True, "pending_product_id": product_id, "parent_id": 7
            }))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 3)

    def test_refuses_to_delete_preexisting_duplicate_or_other_parent(self):
        self._add_row(1)
        self.assertIsNone(self.delete_pending({
            "can_delete": False, "pending_product_id": 1, "parent_id": 7
        }))
        self.assertIsNone(self.delete_pending({
            "can_delete": True, "pending_product_id": 1, "parent_id": 8
        }))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)

    def test_non_episode_records_cannot_be_deleted_by_pending_file_action(self):
        self._add_row(1, category="series")
        self.assertIsNone(self.delete_pending({
            "can_delete": True, "pending_product_id": 1, "parent_id": 7
        }))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM products").fetchone()[0], 1)

    def test_archive_duplicate_menu_is_not_rendered(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertNotIn("🧹 بررسی قسمت‌های تکراری", source)
        self.assertIn("episode_single_delete_confirm", source)


if __name__ == "__main__":
    unittest.main()


class FakeRefreshBot:
    def __init__(self, error=None):
        self.error = error
        self.edits = []

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(message_id=kwargs["message_id"])


def load_refresh_job(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {
        "_load_episode_batch_collecting",
        "_episode_missing_slots",
        "_episode_batch_queue_view",
        "_save_episode_batch_status_reference",
        "_edit_episode_batch_status",
        "_episode_batch_status_queue_active",
        "refresh_episode_batch_statuses",
    }
    nodes = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in wanted
    ]
    if {node.name for node in nodes} != wanted:
        raise AssertionError("Missing SQLite-backed episode refresh helper")

    namespace = {
        "db": db,
        "_EPISODE_BATCH_STATUS_QUEUES": {},
        "stamp": lambda: "2026-12-24T12:00:00+00:00",
        "_episode_filename_number": lambda value: 1,
        "InlineKeyboardButton": FakeButton,
        "TelegramInlineKeyboardMarkup": FakeMarkup,
        "clean_user_message_text": lambda value: value,
        "RetryAfter": FakeRetryAfter,
        "ContextTypes": SimpleNamespace(DEFAULT_TYPE=object),
        "asyncio": asyncio,
        "log": logging.getLogger("episode_batch_auto_refresh_test"),
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["refresh_episode_batch_statuses"]


class AutomaticEpisodeBatchRefreshTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, name TEXT, category TEXT,
                active INTEGER, deleted_at TEXT,
                planned_episode_count INTEGER DEFAULT 0,
                parent_id INTEGER,
                episode_number INTEGER,
                file_id TEXT
            );
            CREATE TABLE episode_batch_sessions (
                id INTEGER PRIMARY KEY, parent_id INTEGER, expected_count INTEGER,
                status TEXT, status_chat_id INTEGER, status_message_id INTEGER,
                status_received_count INTEGER NOT NULL DEFAULT -1, updated_at TEXT
            );
            CREATE TABLE episode_batch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INTEGER,
                file_id TEXT, file_type TEXT, source_chat_id INTEGER,
                source_message_id INTEGER, file_unique_id TEXT, file_name TEXT
            );
            INSERT INTO products (id,name,category,active,deleted_at,planned_episode_count) VALUES (7, 'آزمایش سریال', 'series', 1, NULL, 3);
            INSERT INTO episode_batch_sessions
                VALUES (11,7,3,'collecting',100,200,0,'2026-12-24T11:00:00+00:00');
            INSERT INTO episode_batch_items
                (session_id,file_id,file_type,source_chat_id,source_message_id,file_unique_id,file_name)
                VALUES (11,'f1','document',100,501,'u1','episode_01.mp4');
        """)
        self.refresh = load_refresh_job(self.db)

    def tearDown(self):
        self.db.close()

    def test_job_updates_original_status_message_and_marks_rendered_count(self):
        bot = FakeRefreshBot()
        asyncio.run(self.refresh(SimpleNamespace(bot=bot)))
        self.assertEqual(len(bot.edits), 1)
        self.assertEqual(bot.edits[0]["chat_id"], 100)
        self.assertEqual(bot.edits[0]["message_id"], 200)
        self.assertEqual(bot.edits[0]["text"].splitlines(), [
            "تعداد کل فایل‌ها: 3", "دریافتی: 1", "باقی‌مانده: 2"
        ])
        self.assertEqual(
            self.db.execute("SELECT status_received_count FROM episode_batch_sessions WHERE id=11").fetchone()[0],
            1,
        )
        asyncio.run(self.refresh(SimpleNamespace(bot=bot)))
        self.assertEqual(len(bot.edits), 1)

    def test_failed_edit_is_retried_on_next_tick(self):
        failing_bot = FakeRefreshBot(error=RuntimeError("Telegram rejected edit"))
        asyncio.run(self.refresh(SimpleNamespace(bot=failing_bot)))
        self.assertEqual(len(failing_bot.edits), 1)
        self.assertEqual(
            self.db.execute("SELECT status_received_count FROM episode_batch_sessions WHERE id=11").fetchone()[0],
            0,
        )
        working_bot = FakeRefreshBot()
        asyncio.run(self.refresh(SimpleNamespace(bot=working_bot)))
        self.assertEqual(len(working_bot.edits), 1)
        self.assertEqual(
            self.db.execute("SELECT status_received_count FROM episode_batch_sessions WHERE id=11").fetchone()[0],
            1,
        )

    def test_closed_sessions_and_missing_status_messages_are_skipped(self):
        self.db.execute("UPDATE episode_batch_sessions SET status='cancelled' WHERE id=11")
        self.db.execute(
            "INSERT INTO episode_batch_sessions "
            "(id,parent_id,expected_count,status,status_received_count,updated_at) "
            "VALUES (12,7,3,'collecting',-1,'2026-12-24T11:00:00+00:00')"
        )
        self.db.commit()
        bot = FakeRefreshBot()
        asyncio.run(self.refresh(SimpleNamespace(bot=bot)))
        self.assertEqual(bot.edits, [])

    def test_refresh_job_is_registered_on_job_queue(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        build = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "build_application")
        calls = [
            node for node in ast.walk(build)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "run_repeating"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "refresh_episode_batch_statuses"
        ]
        self.assertEqual(len(calls), 1)
        kwargs = {kw.arg: kw.value for kw in calls[0].keywords}
        self.assertEqual(ast.literal_eval(kwargs["interval"]), 15)
        self.assertEqual(ast.literal_eval(kwargs["first"]), 15)

class EpisodeBatchPreviewSafetyTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        preview = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "_episode_batch_preview"
        )
        namespace = {
            "InlineKeyboardButton": FakeButton,
            "TelegramInlineKeyboardMarkup": FakeMarkup,
        }
        exec(compile(ast.fix_missing_locations(ast.Module(
            body=[preview], type_ignores=[]
        )), str(SOURCE), "exec"), namespace)
        self.preview = namespace["_episode_batch_preview"]

    def test_pending_only_preview_has_no_confirm_button(self):
        text, markup = self.preview({
            "parent_id": 7,
            "parent_name": "سریال آزمایشی",
            "combined": [{
                "kind": "pending_saved",
                "batch_index": 0,
                "file_name": "unknown-file.mp4",
                "invalid_reason": "شماره نامشخص",
                "pending_product_id": 42,
                "pending_created": True,
            }],
        })
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertIn("episode_batch_delete_pending_0", callbacks)
        self.assertNotIn("episode_batch_confirm", callbacks)
        self.assertNotIn("گروهی", text)

    def test_preexisting_pending_archive_row_has_no_direct_delete_button(self):
        _text, markup = self.preview({
            "parent_id": 7,
            "parent_name": "سریال آزمایشی",
            "combined": [{
                "kind": "pending_saved",
                "batch_index": 1,
                "file_name": "already-saved.mp4",
                "invalid_reason": "شماره اشغال است",
                "pending_product_id": 42,
                "pending_created": False,
            }],
        })
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertNotIn("episode_batch_delete_pending_1", callbacks)
        self.assertNotIn("episode_batch_confirm", callbacks)

    def test_confirm_button_is_shown_when_there_are_new_files_to_save(self):
        _text, markup = self.preview({
            "parent_id": 7,
            "parent_name": "سریال آزمایشی",
            "combined": [{
                "kind": "new",
                "batch_index": 0,
                "episode_name": "12",
                "new_number": 12,
            }],
        })
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertIn("episode_batch_confirm", callbacks)



class AlbumProgressVisibilityRegressionTests(unittest.TestCase):
    def test_album_member_uses_one_preview_path_without_sleep_or_competing_edits(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        admin_media = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "admin_media"
        )
        upload_branch = next(
            node for node in ast.walk(admin_media)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Call)
            and isinstance(node.test.left.func, ast.Attribute)
            and node.test.left.func.attr == "get"
            and any(
                isinstance(value, ast.Constant)
                and value.value == "episode_batch_collect"
                for value in node.test.comparators
            )
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "_media_identity"
                for child in ast.walk(node)
            )
        )
        calls = [
            node for node in ast.walk(upload_branch)
            if isinstance(node, ast.Call)
        ]
        names = [
            node.func.id if isinstance(node.func, ast.Name)
            else node.func.attr if isinstance(node.func, ast.Attribute) else ""
            for node in calls
        ]
        self.assertEqual(names.count("_finish_episode_batch_job"), 1)
        self.assertIn("_queue_episode_batch_status", names)
        self.assertIn("_episode_batch_queue_view", names)
        self.assertFalse(any(
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "asyncio"
            and node.func.attr == "sleep"
            for node in calls
        ))

    def test_preview_renderer_marks_each_successful_live_preview_as_rendered(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        finish = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_finish_episode_batch_job"
        )
        calls = [
            node for node in ast.walk(finish)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_save_episode_batch_status_reference"
        ]
        self.assertTrue(any(
            any(keyword.arg == "mark_received"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is True
                for keyword in call.keywords)
            for call in calls
        ))


class AutomaticPerFilePreviewTests(unittest.TestCase):
    def _load_preview(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        preview = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and node.name == "_episode_batch_preview"
        )
        namespace = {
            "InlineKeyboardButton": FakeButton,
            "TelegramInlineKeyboardMarkup": FakeMarkup,
        }
        exec(compile(ast.Module(body=[preview], type_ignores=[]), str(SOURCE), "exec"), namespace)
        return namespace["_episode_batch_preview"]

    def test_partial_preview_shows_live_count_and_keeps_queue_open(self):
        preview = self._load_preview()
        text, markup = preview({
            "parent_id": 7,
            "parent_name": "سریال آزمایشی",
            "is_collecting": True,
            "received_count": 2,
            "expected_count": 5,
            "combined": [{
                "kind": "new", "batch_index": 0, "episode_name": "1",
                "new_number": 1,
            }, {
                "kind": "new", "batch_index": 1, "episode_name": "2",
                "new_number": 2,
            }],
        })
        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard for button in row
        ]
        self.assertIn("فایل‌های دریافت‌شده: 2 از 5", text)
        self.assertIn("باقی‌مانده: 3", text)
        self.assertIn("episode_batch_finish_received", callbacks)
        self.assertIn("episode_batch_queue_status", callbacks)
        self.assertNotIn("episode_batch_confirm", callbacks)
        self.assertFalse(any(value.startswith("episode_batch_name_") for value in callbacks))

    def test_complete_preview_exposes_confirmation_not_partial_finish(self):
        preview = self._load_preview()
        _text, markup = preview({
            "parent_id": 7,
            "parent_name": "سریال آزمایشی",
            "received_count": 5,
            "expected_count": 5,
            "combined": [{
                "kind": "new", "batch_index": 0, "episode_name": "1",
                "new_number": 1,
            }],
        })
        callbacks = [
            button.callback_data
            for row in markup.inline_keyboard for button in row
        ]
        self.assertIn("episode_batch_confirm", callbacks)
        self.assertNotIn("episode_batch_finish_received", callbacks)
        self.assertIn("فایل‌های دریافت‌شده: 5 از 5", _text)
        self.assertIn("باقی‌مانده: 0", _text)

    def test_admin_media_requests_preview_only_for_intermediate_files(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        admin_media = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "admin_media"
        )
        calls = [
            node for node in ast.walk(admin_media)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_finish_episode_batch_job"
        ]
        final_calls = [
            node for node in calls
            if any(
                keyword.arg == "preview_only"
                and isinstance(keyword.value, ast.Constant)
                and keyword.value.value is False
                for keyword in node.keywords
            )
        ]
        self.assertEqual(len(final_calls), 1)


