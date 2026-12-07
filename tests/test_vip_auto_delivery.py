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

    def test_vip_catalog_backfill_requires_explicit_ongoing_status(self):
        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        function = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "deliver_catalog_to_vip")
        sql = " ".join(node.value for node in ast.walk(function) if isinstance(node, ast.Constant) and isinstance(node.value, str) and "series_status" in node.value)
        self.assertIn("st.status='ongoing'", sql)
        self.assertIn("JOIN series_status", sql)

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

class VipInitialEpisodeDeliveryTests(unittest.TestCase):
    def test_series_entry_sends_already_uploaded_episodes_in_episode_order(self):
        series = {"id": 50, "name": "Test Series", "category": "series"}
        delivery = {"status": "pending", "retry_count": 0}
        episodes = [
            {"id": 503, "episode_number": 3},
            {"id": 501, "episode_number": 1},
            {"id": 502, "episode_number": 2},
        ]
        db = FakeDB(series, delivery, episodes)
        sent_links = []
        delivered_episodes = []

        async def send_link(*args, **kwargs):
            sent_links.append((args, kwargs))

        async def deliver_episode(context, episode_id, **kwargs):
            delivered_episodes.append((episode_id, kwargs))
            return {"sent": 1, "failed": 0}

        namespace = {
            "db": db,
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
            "deliver_new_content_to_active_vips": deliver_episode,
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
        self.assertEqual(
            [episode_id for episode_id, _ in delivered_episodes],
            [501, 502, 503]
        )
        self.assertTrue(all(kwargs["target_user_id"] == 7 for _, kwargs in delivered_episodes))
        self.assertTrue(all(kwargs["notify_admin"] is False for _, kwargs in delivered_episodes))


if __name__ == "__main__":
    unittest.main()
