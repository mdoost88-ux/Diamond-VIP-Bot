"""User panel cleanup: one keyboard notice, one shortcut row, quieter admin, /help and /menu."""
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
    import asyncio, json, sys
    sys.path.insert(0, sys.argv[1])
    import main as m
    m.db.execute("INSERT INTO users(id,username,created,first_name,last_name) VALUES(100,'ali','2026-01-01 10:00:00','علی','رضایی')")
    m.db.commit()
    log = []
    def labels(mk):
        rows = getattr(mk, "keyboard", None) or (mk.args[0] if getattr(mk, "args", None) else [])
        return [[getattr(b, "text", None) or b.args[0] for b in row] for row in rows] if rows else None
    class Msg:
        def __init__(s, text=""): s.text = text; s.reply_markup = None; s.chat_id = 100; s.message_id = 1
        async def reply_text(s, t, **k): log.append(("reply", t, k.get("parse_mode"), labels(k.get("reply_markup"))))
        async def edit_text(s, t, **k): log.append(("edit", t, k.get("parse_mode"), None))
    class Query:
        def __init__(s, data):
            s.data = data; s.from_user = type("u", (), {"id": 100, "username": "ali"})(); s.message = Msg()
        async def answer(s, *a, **k): pass
        async def edit_message_text(s, text=None, **k): log.append(("edit", text, k.get("parse_mode"), None))
        async def edit_message_reply_markup(s, **k): pass
    class Upd:
        def __init__(s, data=None, text="/start", uid=100):
            s.callback_query = Query(data) if data else None
            s.effective_user = type("u", (), {"id": uid, "username": "ali", "first_name": "علی", "last_name": "رضایی"})()
            s.message = Msg(text) if not data else None
            s.effective_chat = type("c", (), {"id": 100})()
    class Ctx:
        def __init__(s): s.user_data = {}; s.args = []; s.bot = None
    out = {}
    asyncio.run(m.callbacks(Upd("user_panel"), Ctx())); out["panel"] = list(log); log.clear()
    asyncio.run(m.start(Upd(text="/start"), Ctx())); out["start_customer"] = list(log); log.clear()
    asyncio.run(m.start(Upd(text="/start", uid=1), Ctx())); out["start_admin"] = list(log); log.clear()
    asyncio.run(m.callbacks(Upd("home"), Ctx())); out["home_customer"] = list(log); log.clear()
    asyncio.run(m.help_command(Upd(text="/help"), Ctx())); out["help"] = list(log); log.clear()
    asyncio.run(m.persistent_menu_text(Upd(text="🏠 منوی اصلی"), Ctx())); out["home_text_customer"] = list(log); log.clear()
    asyncio.run(m.persistent_menu_text(Upd(text="🏠 منوی اصلی", uid=1), Ctx())); out["home_text_admin"] = list(log); log.clear()
    out["footer_rows"] = [[b.args[0] for b in row] for row in m.home_menu_button_rows(False)]
    app = m.build_application()
    out["commands"] = sorted({name for g in app.handlers.values() for c in g
                              for name in getattr(c, "commands", ()) })
    print("JSON:" + json.dumps(out, ensure_ascii=False, default=str))
''')


class PanelCleanupTests(unittest.TestCase):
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

    SIX = ["🛒 خرید تکی سریال", "👁 مشاهده سریال‌ها", "💎 خرید اشتراک VIP",
           "🔢 انتخاب سریال‌های VIP", "📦 سفارش‌های من", "📅 وضعیت اشتراک من"]

    def test_opening_user_panel_is_one_message_with_the_bottom_keyboard(self):
        self.assertEqual(len(self.out["panel"]), 1, self.out["panel"])
        kind, text, mode, labels = self.out["panel"][0]
        self.assertEqual(mode, "HTML")
        self.assertIn("پنل اصلی کاربران", text)
        self.assertIn("خرید تکی", text)
        flat = [x for row in labels for x in row]
        for item in self.SIX:
            self.assertIn(item, flat)

    def test_customer_start_is_one_message_with_the_six_buttons(self):
        self.assertEqual(len(self.out["start_customer"]), 1)
        kind, text, mode, labels = self.out["start_customer"][0]
        self.assertEqual(mode, "HTML")
        self.assertIn("به مرکز خرید DIAMONDAI26 خوش آمدید", text)
        flat = [x for row in labels for x in row]
        for item in self.SIX:
            self.assertIn(item, flat)

    def test_admin_start_keeps_the_two_panel_root(self):
        self.assertEqual(len(self.out["start_admin"]), 1)
        labels = self.out["start_admin"][0][3]
        self.assertEqual(labels, [["👤 پنل اصلی کاربران"], ["⚙️ پنل مدیریت"]])

    def test_customer_main_menu_keeps_the_six_buttons(self):
        self.assertEqual(len(self.out["home_customer"]), 1, self.out["home_customer"])
        flat = [x for row in self.out["home_customer"][0][3] for x in row]
        for item in self.SIX:
            self.assertIn(item, flat)

    def test_text_menu_home_matches_the_callback_home(self):
        flat = [x for row in self.out["home_text_customer"][0][3] for x in row]
        for item in self.SIX:
            self.assertIn(item, flat)
        self.assertEqual(self.out["home_text_admin"][0][3], [["👤 پنل اصلی کاربران"], ["⚙️ پنل مدیریت"]])

    def test_customer_footer_is_one_shortcut_not_six(self):
        self.assertEqual(self.out["footer_rows"], [["👤 پنل اصلی کاربران"]])

    def test_help_is_static_html_guide(self):
        kind, text, mode, _ = self.out["help"][0]
        self.assertEqual(mode, "HTML")
        self.assertIn("راهنمای خرید", text)
        self.assertIn("/menu", text)

    def test_menu_and_help_commands_registered(self):
        for name in ("start", "menu", "help", "cancel"):
            self.assertIn(name, self.out["commands"])

    def test_routine_reminders_no_longer_message_the_admin(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "send_message":
                text = ast.get_source_segment(src, node)
                self.assertNotIn("یادآوری انقضا ارسال شد", text)
                self.assertNotIn("یادآوری سهمیه VIP ارسال شد", text)


if __name__ == "__main__":
    unittest.main()
