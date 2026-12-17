"""Presentation-only message cards: bold titles, escaping of dynamic text, HTML parse mode."""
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
    d.execute("INSERT INTO users(id,username,created,first_name,last_name) VALUES(100,'ali','2026-01-01 10:00:00','علی','رضایی')")
    d.execute("INSERT INTO products(id,name,category,price,active) VALUES(10,'سریال <b>&amp; تست','series',50000,1)")
    d.execute("INSERT INTO orders(user_id,product_id,amount,status,created) VALUES(100,10,50000,'approved','2026-03-05 09:00:00')")
    d.execute("INSERT INTO subscriptions(user_id,start_date,end_date,status) VALUES(100,'2026-12-01 00:00:00','2099-03-01 00:00:00','active')")
    d.execute("INSERT INTO vip_subscription_periods(id,user_id,start_date,end_date,quota_total,created_at,source) VALUES(1,100,'2026-12-01 00:00:00','2099-03-01 00:00:00',3,'2026-12-01 00:00:00','purchase')")
    d.commit()

    sent = []
    class Msg:
        def __init__(s, text=""): s.text = text; s.reply_markup = None; s.chat_id = 100; s.message_id = 1
        async def reply_text(s, t, **k): sent.append((t, k.get("parse_mode")))
        async def edit_text(s, t, **k): sent.append((t, k.get("parse_mode")))
    class Query:
        def __init__(s, data):
            s.data = data; s.from_user = type("u", (), {"id": 100, "username": "ali"})(); s.message = Msg()
        async def answer(s, *a, **k): pass
        async def edit_message_text(s, text=None, **k): sent.append((text, k.get("parse_mode")))
        async def edit_message_reply_markup(s, **k): pass
    class Upd:
        def __init__(s, data=None):
            s.callback_query = Query(data) if data else None
            s.effective_user = type("u", (), {"id": 100, "username": "ali", "first_name": "علی", "last_name": "رضایی"})()
            s.message = Msg("/start") if not data else None
            s.effective_chat = type("c", (), {"id": 100})()
    class Ctx:
        def __init__(s): s.user_data = {}; s.args = []; s.bot = None
    out = {}
    out["escape"] = m.card_message("<x>", [("a&b", "<i>")], note="n<o>")
    asyncio.run(m.start(Upd(), Ctx())); out["start"] = list(sent); sent.clear()
    asyncio.run(m.callbacks(Upd("my_subscription"), Ctx())); out["sub"] = list(sent); sent.clear()
    asyncio.run(m.callbacks(Upd("history"), Ctx())); out["history"] = list(sent); sent.clear()
    print("JSON:" + json.dumps(out, ensure_ascii=False))
''')


class MessageCardTests(unittest.TestCase):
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

    @staticmethod
    def _html(messages):
        return next(item for item in messages if item[1] == "HTML")

    def test_card_message_escapes_dynamic_text(self):
        text = self.out["escape"]
        self.assertIn("&lt;x&gt;", text)
        self.assertIn("a&amp;b", text)
        self.assertNotIn("<x>", text)
        self.assertNotIn("<i><o>", text)

    def test_welcome_uses_html_card(self):
        text, mode = self.out["start"][0]
        self.assertEqual(mode, "HTML")
        self.assertIn("<b>", text)
        self.assertIn("به مرکز خرید DIAMONDAI26 خوش آمدید", text)

    def test_subscription_status_card_keeps_all_fields(self):
        text, mode = self._html(self.out["sub"])
        self.assertEqual(mode, "HTML")
        for label in ("وضعیت", "تاریخ شروع", "تاریخ انقضا", "مدت اشتراک", "روزهای باقی‌مانده"):
            self.assertIn(label, text)

    def test_purchase_history_escapes_series_names_and_uses_html(self):
        text, mode = self._html(self.out["history"])
        self.assertEqual(mode, "HTML")
        self.assertIn("&lt;b&gt;&amp;amp; تست", text)
        self.assertNotIn("<b>&amp; تست", text)
        self.assertIn("سفارش #1", text)


if __name__ == "__main__":
    unittest.main()
