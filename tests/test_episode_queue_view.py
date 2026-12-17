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
        text, markup = m._episode_batch_queue_view(c, conf)
        rows = getattr(markup, "inline_keyboard", None) or markup.args[0]
        buttons = [(getattr(b, "text", None) or b.args[0], getattr(b, "callback_data", None) or b.kwargs.get("callback_data"))
                   for row in rows for b in row]
        return m.clean_user_message_text(text), buttons
    it = lambda n, name: {"file_name": name, "episode_number": n}
    out = {
        "empty": view({"session_id": 5, "parent_name": "سریال الف", "expected_count": 10, "items": []}),
        "partial": view({"session_id": 5, "parent_name": "سریال الف", "expected_count": 10,
                         "items": [it(1, "Episode_01.mp4"), it(2, "Episode_02.mp4"), it(2, "copy.mp4"), it(0, "video.mp4")]}),
        "full": view({"session_id": 5, "parent_name": "x", "expected_count": 2,
                      "items": [it(1, "a.mp4"), it(2, "b.mp4"), it(3, "c.mp4")]}),
        "many": view({"session_id": 5, "parent_name": "x", "expected_count": 30,
                      "items": [it(i, f"Episode_{i:02d}.mp4") for i in range(1, 21)]}),
        "confirm": view({"session_id": 5, "parent_name": "x", "expected_count": 3, "items": [it(1, "a.mp4")]}, True),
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
        self.assertIn("سریال: سریال الف", text)
        self.assertIn("0 از 10", text)
        self.assertIn("باقی‌مانده برای آپلود: 10 فایل", text)
        self.assertIn("هنوز هیچ فایلی دریافت نشده است", text)
        self.assertIn("در همین گفتگو ارسال کنید", text)

    def test_partial_queue_lists_files_with_episode_numbers_and_duplicate_warning(self):
        text, _ = self.out["partial"]
        self.assertIn("Episode_01.mp4 ← قسمت 1", text)
        self.assertIn("video.mp4 ← شماره خودکار", text)
        self.assertIn("شماره قسمت تکراری بین فایل‌ها: 2", text)
        self.assertIn("6 فایل دیگر ارسال کنید", text)

    def test_full_queue_reports_done_and_extra_files(self):
        text, buttons = self.out["full"]
        self.assertIn("همه فایل‌های موردانتظار دریافت شد", text)
        self.assertIn("1 فایل بیش از تعداد برنامه‌ریزی‌شده است", text)
        self.assertTrue(any("2 از 2" in label for label, _ in buttons))

    def test_long_lists_are_truncated_but_counted(self):
        text, _ = self.out["many"]
        self.assertIn("و 5 فایل دیگر هم دریافت شده است", text)
        self.assertLess(len(text), 3500)

    def test_callback_data_unchanged(self):
        _, buttons = self.out["partial"]
        callbacks = {cb for _, cb in buttons}
        self.assertEqual(callbacks, {"episode_batch_finish_received", "episode_batch_queue_status_5",
                                     "episode_batch_cancel_waiting", "episode_batch_cancel_all_confirm"})
        _, confirm = self.out["confirm"]
        self.assertEqual({cb for _, cb in confirm},
                         {"episode_batch_cancel_waiting_yes", "episode_batch_queue_status_5"})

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
