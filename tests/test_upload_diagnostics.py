"""Upload queue: counter end-to-end, silent-failure diagnostics and the admin error notice."""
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
    import asyncio, json, sys
    sys.path.insert(0, sys.argv[1])
    import main as m
    d = m.db
    d.execute("INSERT INTO products(id,name,category,price,active) VALUES(10,'سریال الف','series',50000,1)")
    N = 5
    sid = d.execute("INSERT INTO episode_batch_sessions(parent_id,expected_count,status,created_at,updated_at,status_chat_id,status_message_id) VALUES(10,?,'collecting',?,?,1,500)",
                    (N, m.stamp(), m.stamp())).lastrowid
    d.commit()
    log, ids = [], [500]
    class Sent:
        def __init__(s): ids[0] += 1; s.message_id = ids[0]; s.chat_id = 1
    class Bot:
        async def edit_message_text(s, **k): log.append(("EDIT", k["text"]))
        async def delete_message(s, **k): pass
        async def send_message(s, *a, **k): log.append(("SEND", str(k.get("text", "")))); return Sent()
    class Media:
        def __init__(s, fid, name): s.file_id = fid; s.file_unique_id = "u" + fid; s.file_name = name; s.file_size = 10; s.mime_type = "video/mp4"
    class Msg:
        def __init__(s, mid, name, video=True):
            s.message_id = mid; s.chat_id = 1; s.text = None
            s.video = Media(f"f{mid}", name) if video else None
            s.document = None if video else Media(f"f{mid}", name)
        async def reply_text(s, t, **k): log.append(("REPLY", t)); return Sent()
    class App: user_data = {}
    class Upd:
        def __init__(s, msg, uid=1):
            s.message = msg; s.effective_message = msg
            s.effective_user = type("u", (), {"id": uid})(); s.effective_chat = type("c", (), {"id": 1})()
    class Ctx:
        def __init__(s, ud, error=None): s.user_data = ud; s.bot = Bot(); s.args = []; s.application = App(); s.error = error
    def count(): return d.execute("SELECT COUNT(*) FROM episode_batch_items WHERE session_id=?", (sid,)).fetchone()[0]

    async def main():
        out = {}
        # outsider (non-admin) sending a file: ignored, nothing stored
        await m.admin_media(Upd(Msg(1, "x.mp4"), uid=555), Ctx({}))
        out["outsider_count"] = count(); out["outsider_log"] = list(log); log.clear()
        # admin: 5 files (alternating video/document) with an EMPTY user_data cache (as after a restart)
        ctx = Ctx({})
        counts = []
        for i in range(N):
            await m.admin_media(Upd(Msg(600 + i, f"Episode_{i+1:02d}.mp4", video=(i % 2 == 0))), ctx)
            counts.append(count())
        out["counts"] = counts
        out["final_edit"] = next((t for k, t in reversed(log) if k == "EDIT"), "")
        log.clear()
        # error handler: admin gets one notice, repeated error within 30s stays quiet, outsider gets none
        boom = RuntimeError("boom")
        await m.on_error(Upd(Msg(9, "x"), uid=1), Ctx({}, boom)); first = list(log); log.clear()
        await m.on_error(Upd(Msg(9, "x"), uid=1), Ctx({}, boom)); second = list(log); log.clear()
        await m.on_error(Upd(Msg(9, "x"), uid=555), Ctx({}, boom)); third = list(log); log.clear()
        await m.on_error(None, Ctx({}, boom)); fourth = list(log); log.clear()
        out["errors"] = [len(first), len(second), len(third), len(fourth)]
        out["error_text"] = first[0][1] if first else ""
        app = m.build_application()
        print("JSON:" + json.dumps(out, ensure_ascii=False))
    asyncio.run(main())
''')


class UploadDiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"),
                       TELEGRAM_BOT_TOKEN="000:TEST", ADMIN_ID="1")
            res = subprocess.run([sys.executable, "-c", CHILD, str(ROOT)], cwd=tmp, env=env,
                                 capture_output=True, text=True, timeout=120)
        line = next((l for l in res.stdout.splitlines() if l.startswith("JSON:")), None)
        if line is None:
            raise AssertionError(res.stdout + "\n" + res.stderr)
        cls.out = json.loads(line[5:])

    def test_counter_reaches_expected_even_with_an_empty_cache(self):
        self.assertEqual(self.out["counts"], [1, 2, 3, 4, 5])

    def test_final_status_shows_completion(self):
        # after the last file the same status message is switched to the preview
        expected = len(self.out["counts"])
        final_edit = self.out["final_edit"]
        self.assertIn(f"فایل‌های دریافت‌شده: {expected} از {expected}", final_edit)
        self.assertIn("باقی‌مانده: 0", final_edit)
        self.assertIn("تعداد فایل‌های درخواستی کامل دریافت شد.", final_edit)

    def test_non_admin_media_is_ignored_and_not_stored(self):
        self.assertEqual(self.out["outsider_count"], 0)
        self.assertEqual(self.out["outsider_log"], [])

    def test_error_handler_is_registered(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("app.add_error_handler(on_error)", source)

    def test_admin_gets_one_rate_limited_error_notice(self):
        self.assertEqual(self.out["errors"], [1, 0, 0, 0])
        self.assertIn("با خطا روبه‌رو شد", self.out["error_text"])


if __name__ == "__main__":
    unittest.main()
