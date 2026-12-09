"""Regression tests for the durable VIP series delivery workflow."""
import ast
import asyncio
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


class FakeCursor:
    def __init__(self, one=None, many=None):
        self.one = one
        self.many = many or []

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many


class FakeDB:
    def __init__(self, series, delivery, episodes):
        self.series = series
        self.delivery = delivery
        self.episodes = episodes
        self.statements = []

    def execute(self, sql, args=()):
        self.statements.append((sql, args))
        if sql.startswith("SELECT * FROM products WHERE id=?"):
            return FakeCursor(one=self.series)
        if sql.startswith("SELECT * FROM vip_deliveries WHERE user_id=?"):
            return FakeCursor(one=self.delivery)
        if sql.startswith("SELECT * FROM products WHERE parent_id=?"):
            return FakeCursor(many=self.episodes)
        return FakeCursor()

    def commit(self):
        pass


def load_process_function(namespace):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_vip_delivery"
    )
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(SOURCE), "exec"), namespace)


class ExplicitSeriesStatusTests(unittest.TestCase):
    def test_legacy_status_is_unknown_until_admin_classifies_it(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "get_series_status")
        class Cursor:
            def __init__(self, row): self.row = row
            def fetchone(self): return self.row
        class DB:
            def __init__(self, row): self.row = row
            def execute(self, sql, args=()): return Cursor(self.row)
        namespace = {"db": DB(None), "series_is_completed": lambda sid: False}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(SOURCE), "exec"), namespace)
        self.assertIsNone(namespace["get_series_status"](42))
        namespace["db"] = DB({"status": "ongoing"})
        self.assertEqual(namespace["get_series_status"](42), "ongoing")

    def test_vip_catalog_backfill_includes_completed_and_ongoing_series(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "deliver_catalog_to_vip")
        sql = " ".join(node.value for node in ast.walk(function) if isinstance(node, ast.Constant) and isinstance(node.value, str) and "series_status" in node.value)
        self.assertIn("st.status IN ('ongoing','completed')", sql)
        self.assertIn("c.series_id IS NOT NULL", sql)
        self.assertIn("LEFT JOIN series_completion", sql)

    def test_new_episode_classifies_unknown_legacy_series_as_ongoing(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "deliver_new_content_to_active_vips"
        )
        source = ast.get_source_segment(SOURCE.read_text(encoding="utf-8"), function)
        self.assertIn('published["category"] == "episode"', source)
        self.assertIn('get_series_status(int(parent_for_status["id"])) is None', source)
        self.assertIn('reopen_series(int(parent_for_status["id"]))', source)
        self.assertIn("Explicitly completed series are never reopened", source)

    def test_legacy_review_queue_excludes_classified_series(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "unknown_series_for_review")
        sql = " ".join(node.value for node in ast.walk(function) if isinstance(node, ast.Constant) and isinstance(node.value, str))
        self.assertIn("NOT EXISTS (SELECT 1 FROM series_status", sql)
        self.assertIn("series_completion", sql)


    def test_vip_selection_accepts_completed_series_shown_in_catalog(self):
        source = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(source)
        callbacks = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "callbacks"
        )
        body = ast.get_source_segment(source, callbacks)
        start = body.index('if action.startswith("vip_toggle_") or action.startswith("vip_pick_"):')
        end = body.index('if action in ("vip_confirm", "vip_cancel"):', start)
        selection = body[start:end]
        self.assertEqual(
            selection.count('get_series_status(series_id) not in ("ongoing", "completed")'),
            2,
        )
        catalog = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "show_vip_series_choices"
        )
        catalog_body = ast.get_source_segment(source, catalog)
        self.assertIn("st.status IN ('ongoing','completed')", catalog_body)

class VipInitialEpisodeDeliveryTests(unittest.TestCase):
    def test_series_entry_sends_already_uploaded_episodes_in_episode_order(self):
        series = {"id": 50, "name": "Test Series", "category": "series"}
        delivery = {"status": "pending", "retry_count": 0}
        episodes = [
            {"id": 503, "episode_number": 3, "name": "Episode 3", "file_id": "f503"},
            {"id": 501, "episode_number": 1, "name": "Episode 1", "file_id": "f501"},
            {"id": 502, "episode_number": 2, "name": "Episode 2", "file_id": "f502"},
        ]
        db = FakeDB(series, delivery, episodes)
        sent_links = []
        delivered_episodes = []
        rounds = []
        round_updates = []

        async def send_link(*args, **kwargs):
            sent_links.append((args, kwargs))

        async def send_media(bot, user_id, episode, caption, reply_markup=None):
            delivered_episodes.append(episode["id"])
            return type("Message", (), {"message_id": 8000 + int(episode["id"])})()

        async def finalize_round(*args, **kwargs):
            return True

        namespace = {
            "db": db,
            "asyncio": asyncio,
            "send_stored_media": send_media,
            "create_delivery_round": lambda user_id, series_id, access_type, episode_ids: (
                rounds.append((user_id, series_id, access_type, list(episode_ids))) or 77
            ),
            "set_delivery_round_episode": lambda round_id, episode_id, status, message_id=None, error=None:
                round_updates.append((round_id, episode_id, status, message_id)),
            "finalize_delivery_round": finalize_round,
            "claim_episode_delivery": lambda user_id, episode_id: True,
            "finish_episode_delivery": lambda *args, **kwargs: None,
            "log_delivery_message": lambda *args, **kwargs: None,
            "record_delivery_attempt": lambda *args, **kwargs: None,
            "log_content_delivery": lambda *args, **kwargs: None,
            "has_purchase_access": lambda user_id, product: False,
            "_episode_display_number": lambda episode: episode["episode_number"],
            "record_vip_series_start": lambda *args, **kwargs: None,
            "now": lambda: "2026-12-01T00:00:00+00:00",
            "is_subscription_suspended": lambda user_id: False,
            "subscription_is_valid": lambda user_id, at_time=None: True,
            "vip_migration_access_blocked": lambda user_id: False,
            "vip_series_is_selected": lambda user_id, series_id, at_time=None: True,
            "has_vip_series_grace": lambda user_id, series_id: False,
            "send_secure_access_link": send_link,
            "record_vip_series_start": lambda *args, **kwargs: True,
            "stamp": lambda *args: "2026-12-01T00:00:00+00:00",
            "_episode_sort_key": lambda episode: (episode["episode_number"], episode["id"]),
            "log": type("Logger", (), {"warning": staticmethod(lambda *a, **k: None),
                                       "exception": staticmethod(lambda *a, **k: None)})(),
        }
        load_process_function(namespace)

        context = type("Context", (), {"bot": object()})()
        result = asyncio.run(namespace["process_vip_delivery"](
            context, 7, 50
        ))

        self.assertEqual(result, "sent")
        self.assertEqual(len(sent_links), 1)
        self.assertEqual(delivered_episodes, [501, 502, 503])
        self.assertEqual(rounds, [(7, 50, "vip", [501, 502, 503])])
        self.assertEqual(
            [(item[1], item[2]) for item in round_updates],
            [(501, "sent"), (502, "sent"), (503, "sent")]
        )


class PermanentPurchaseEpisodeNotificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import sqlite3
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE vip_episode_deliveries (
                user_id INTEGER NOT NULL,
                episode_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                sent_at TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                last_attempt_at TEXT,
                PRIMARY KEY(user_id,episode_id)
            )
        """)
        self.db.execute("""
            CREATE TABLE content_delivery_logs (
                user_id INTEGER, product_id INTEGER, access_type TEXT,
                event_type TEXT, created_at TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE delivery_attempts (
                user_id INTEGER, product_id INTEGER, status TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE content_delivery_messages (
                user_id INTEGER, product_id INTEGER, deleted_at TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE delivery_rounds (
                id INTEGER PRIMARY KEY, user_id INTEGER, series_id INTEGER,
                access_type TEXT, status TEXT, created_at TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE delivery_round_episodes (
                round_id INTEGER, episode_id INTEGER, status TEXT
            )
        """)
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def load_notifier(self, sender):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        node = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef)
            and item.name == "notify_purchased_series_episode"
        )
        async def send_stored_media(bot, user_id, episode, caption, reply_markup=None):
            return await sender(bot, user_id, episode, caption, reply_markup)
        async def async_stub(*args, **kwargs):
            return True
        helper_nodes = {
            item.name: item for item in tree.body
            if isinstance(item, ast.FunctionDef)
        }
        namespace = {
            "db": self.db,
            "stamp": lambda: "2026-12-08T12:00:00+00:00",
            "send_stored_media": send_stored_media,
            "log_delivery_message": lambda user_id, product_id, message: None,
            "record_delivery_attempt": lambda *args, **kwargs: None,
            "create_delivery_round": lambda user_id, series_id, access_type, episode_ids: 17,
            "set_delivery_round_episode": lambda *args, **kwargs: None,
            "finalize_delivery_round": async_stub,
            "refresh_delivery_round_admin_report": async_stub,
            "record_vip_series_start": lambda *args, **kwargs: None,
            "log_content_delivery": lambda user_id, product_id, access_type, event_type: self.db.execute(
                "INSERT INTO content_delivery_logs VALUES(?,?,?,?,?)",
                (user_id, product_id, access_type, event_type, "2026-12-08T12:00:00+00:00")
            ),
            "log": type("Logger", (), {"exception": staticmethod(lambda *a, **k: None)})(),
            "_episode_display_number": lambda episode: episode["episode_number"],
            "InlineKeyboardButton": lambda text, callback_data=None: (text, callback_data),
            "TelegramInlineKeyboardMarkup": lambda rows: rows,
        }
        helpers = [
            helper_nodes["claim_episode_delivery"],
            helper_nodes["delivery_error_is_ambiguous"],
            helper_nodes["finish_episode_delivery"],
            next(item for item in tree.body
                 if isinstance(item, ast.AsyncFunctionDef)
                 and item.name == "send_episode_delivery_round"),
        ]
        exec(compile(ast.Module(body=helpers + [node], type_ignores=[]), str(SOURCE), "exec"), namespace)
        return namespace["notify_purchased_series_episode"]

    async def test_sends_episode_media_as_one_delivery_round_and_deduplicates_success(self):
        sent = []

        async def sender(bot, user_id, episode, caption, reply_markup):
            sent.append((user_id, episode["id"], caption, reply_markup))
            return type("Message", (), {"message_id": 9001})()

        notify = self.load_notifier(sender)
        context = type("Context", (), {"bot": object()})()
        series = {"id": 50, "name": "Test Series"}
        episode = {"id": 501, "episode_number": 7, "name": "Episode 7", "file_id": "file-501"}

        first = await notify(context, 7, series, episode)
        second = await notify(context, 7, series, episode)

        self.assertEqual(first, "sent")
        self.assertEqual(second, "skipped")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0:2], (7, 501))
        self.assertIn("Episode 7", sent[0][2])
        self.assertIsNone(sent[0][3])
        status = self.db.execute(
            "SELECT status FROM vip_episode_deliveries WHERE user_id=7 AND episode_id=501"
        ).fetchone()["status"]
        self.assertEqual(status, "sent")

    async def test_failed_media_delivery_can_be_retried(self):
        attempts = []

        async def sender(bot, user_id, episode, caption, reply_markup):
            attempts.append(episode["id"])
            if len(attempts) == 1:
                raise RuntimeError("temporary Telegram failure")
            return type("Message", (), {"message_id": 9002})()

        notify = self.load_notifier(sender)
        context = type("Context", (), {"bot": object()})()
        series = {"id": 50, "name": "Test Series"}
        episode = {"id": 502, "episode_number": 8, "name": "Episode 8", "file_id": "file-502"}

        first = await notify(context, 7, series, episode)
        failed_status = self.db.execute(
            "SELECT status FROM vip_episode_deliveries WHERE user_id=7 AND episode_id=502"
        ).fetchone()["status"]
        second = await notify(context, 7, series, episode)

        self.assertEqual(first, "failed")
        self.assertEqual(failed_status, "failed")
        self.assertEqual(second, "sent")
        self.assertEqual(attempts, [502, 502])

    async def test_ambiguous_network_result_is_not_retried_automatically(self):
        attempts = []

        async def sender(bot, user_id, episode, caption, reply_markup):
            attempts.append(episode["id"])
            raise TimeoutError("network timeout while sending media")

        notify = self.load_notifier(sender)
        context = type("Context", (), {"bot": object()})()
        series = {"id": 50, "name": "Test Series"}
        episode = {"id": 503, "episode_number": 9, "name": "Episode 9", "file_id": "file-503"}

        first = await notify(context, 7, series, episode)
        second = await notify(context, 7, series, episode)
        status = self.db.execute(
            "SELECT status FROM vip_episode_deliveries WHERE user_id=7 AND episode_id=503"
        ).fetchone()["status"]

        self.assertEqual(first, "unknown")
        self.assertEqual(second, "skipped")
        self.assertEqual(status, "unknown")
        self.assertEqual(attempts, [503])

    def test_delivery_round_acknowledgement_uses_one_button_on_the_final_media(self):
        source = SOURCE.read_text(encoding="utf-8")
        self.assertNotIn('callback_data=f"delivery_ack_', source)
        self.assertIn('callback_data=f"delivery_round_ack_{int(round_id)}"', source)
        self.assertIn("await bot.edit_message_reply_markup(", source)
        self.assertIn("last_customer_message_id", source)
        self.assertIn("await refresh_delivery_round_admin_report", source)


    def test_vip_series_selection_creates_one_round_for_all_available_episodes(self):
        source = SOURCE.read_text(encoding="utf-8")
        start = source.index("async def process_vip_delivery(")
        end = source.index("\n\nasync def deliver_catalog_to_vip(", start)
        body = source[start:end]
        self.assertIn("create_delivery_round(", body)
        self.assertIn('"vip_series_selection"', body)
        self.assertIn("set_delivery_round_episode(", body)
        self.assertIn("await finalize_delivery_round(context.bot, round_id)", body)
        self.assertNotIn('callback_data=f"delivery_ack_', body)



if __name__ == "__main__":
    unittest.main()
