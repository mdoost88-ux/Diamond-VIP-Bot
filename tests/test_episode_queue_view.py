"""Upload-queue status message and the undefined-`uid` regressions (synthetic data only)."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

CHILD = textwrap.dedent(r'''
    import json, sys
    sys.path.insert(0, sys.argv[1])
    import main as m
    def view(c, conf=False):
        sid = int(c["session_id"])
        m.db.execute(
            "INSERT INTO episode_batch_sessions (id,parent_id,expected_count,created_at,updated_at) VALUES (?,?,?,?,?)",
            (sid, 0, int(c["expected_count"]), "test", "test")
        )
        for idx, _item in enumerate(c.get("items", [])):
            m.db.execute(
                "INSERT INTO episode_batch_items (session_id,file_id,file_type,source_chat_id,source_message_id) VALUES (?,?,?,?,?)",
                (sid, f"file-{sid}-{idx}", "document", 1, sid * 1000 + idx + 1)
            )
        m.db.commit()
        text, markup = m._episode_batch_queue_view(c, conf)
        rows = getattr(markup, "inline_keyboard", None) or markup.args[0]
        buttons = [(getattr(b, "text", None) or b.args[0], getattr(b, "callback_data", None) or b.kwargs.get("callback_data"))
                   for row in rows for b in row]
        return m.clean_user_message_text(text), buttons
    it = lambda n, name: {"file_name": name, "episode_number": n}
    out = {
        "empty": view({"session_id": 5, "parent_name": "سریال الف", "expected_count": 10, "items": []}),
        "partial": view({"session_id": 6, "parent_name": "سریال الف", "expected_count": 10,
                         "items": [it(1, "Episode_01.mp4"), it(2, "Episode_02.mp4"), it(2, "copy.mp4"), it(0, "video.mp4")]}),
        "full": view({"session_id": 7, "parent_name": "x", "expected_count": 2,
                      "items": [it(1, "a.mp4"), it(2, "b.mp4"), it(3, "c.mp4")]}),
        "many": view({"session_id": 8, "parent_name": "x", "expected_count": 30,
                      "items": [it(i, f"Episode_{i:02d}.mp4") for i in range(1, 21)]}),
        "confirm": view({"session_id": 9, "parent_name": "x", "expected_count": 3, "items": [it(1, "a.mp4")]}, True),
    }
    print("JSON:" + json.dumps(out, ensure_ascii=False))
''')


class EpisodeQueueViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"),
                       TELEGRAM_BOT_TOKEN="000:TEST", ADMIN_ID="1")
            res = subprocess.run([sys.executable, "-c", CHILD, str(ROOT)], env=env,
                                 capture_output=True, text=True, timeout=120)
        line = next((l for l in res.stdout.splitlines() if l.startswith("JSON:")), None)
        if line is None:
            raise AssertionError(res.stdout + "\n" + res.stderr)
        cls.out = json.loads(line[5:])

    def test_empty_queue_tells_admin_what_to_do(self):
        text, _ = self.out["empty"]
        self.assertEqual(text.splitlines(), [
            "تعداد کل فایل‌ها: 10",
            "دریافتی: 0",
            "باقی‌مانده: 10",
        ])

    def test_partial_queue_reports_persisted_received_file_count(self):
        text, _ = self.out["partial"]
        self.assertEqual(text.splitlines(), [
            "تعداد کل فایل‌ها: 10",
            "دریافتی: 4",
            "باقی‌مانده: 6",
        ])

    def test_full_queue_reports_done_and_extra_files(self):
        text, buttons = self.out["full"]
        self.assertEqual(text.splitlines(), [
            "تعداد کل فایل‌ها: 2",
            "دریافتی: 3",
            "باقی‌مانده: 0",
        ])
        self.assertTrue(buttons)

    def test_long_lists_are_truncated_but_counted(self):
        text, _ = self.out["many"]
        self.assertEqual(text.splitlines(), [
            "تعداد کل فایل‌ها: 30",
            "دریافتی: 20",
            "باقی‌مانده: 10",
        ])
        self.assertLess(len(text), 3500)

    def test_callback_data_is_preserved_without_duplicate_shared_navigation(self):
        _, buttons = self.out["partial"]
        callbacks = {cb for _, cb in buttons}
        self.assertTrue({
            "episode_batch_finish_received",
            "episode_batch_queue_status_6",
            "episode_batch_cancel_waiting",
            "episode_batch_cancel_all_confirm",
        }.issubset(callbacks), f"missing callbacks: {sorted({"episode_batch_finish_received", "episode_batch_queue_status_6", "episode_batch_cancel_waiting", "episode_batch_cancel_all_confirm"} - callbacks)}; actual: {sorted(callbacks)}")
        self.assertTrue(\n            {"home", "back"}.isdisjoint(callbacks),\n            f"shared navigation must stay in the persistent bottom keyboard: {sorted(callbacks)}",\n        )

        _, confirm = self.out["confirm"]
        confirm_callbacks = {cb for _, cb in confirm}
        self.assertTrue({
            "episode_batch_cancel_waiting_yes",
            "episode_batch_queue_status_9",
        }.issubset(confirm_callbacks))
        self.assertTrue(\n            {"home", "back"}.isdisjoint(confirm_callbacks),\n            f"shared navigation must not be duplicated under confirmation messages: {sorted(confirm_callbacks)}",\n        )

    def test_admin_text_and_admin_media_do_not_use_undefined_uid(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name in ("admin_text", "admin_media"):
                bound = {a.arg for a in ast.walk(node) if isinstance(a, ast.arg)}
                bound |= {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                loads = [n.lineno for n in ast.walk(node)
                         if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id == "uid"]
                self.assertTrue(not loads or "uid" in bound, f"{node.name} uses undefined uid at {loads}")


if __name__ == "__main__":
    unittest.main()
