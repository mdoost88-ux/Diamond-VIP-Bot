"""GitHub self-updater: validation, backups, swap, rollback, health notice, safe defaults.
Every file operation happens in a temporary directory; the real main.py is never modified."""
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
    import asyncio, hashlib, json, os, sys, tempfile
    sys.path.insert(0, sys.argv[1])
    import main as m
    real = open(os.path.join(sys.argv[1], "main.py"), "rb").read()
    tmp = tempfile.mkdtemp()
    target = os.path.join(tmp, "main.py")
    out = {}

    # --- validation
    out["valid_real"] = m.selfupdate_validate(real)[0]
    out["valid_tiny"] = m.selfupdate_validate(b"print(1)")[0]
    out["valid_syntax"] = m.selfupdate_validate(real + b"\ndef broken(:\n")[0]
    out["valid_missing"] = m.selfupdate_validate(b"x = 1\n" * 100000)[0]
    out["smoke_real"] = m.selfupdate_smoke_test(real)[0]
    out["smoke_bad"] = m.selfupdate_smoke_test(real + b"\nraise RuntimeError('boom')\n")[0]

    # --- apply: backups, state, atomic swap
    old = real + b"\n# old\n"
    new = real + b"\n# new\n"
    open(target, "wb").write(old)
    restarts = []
    m.selfupdate_apply(new, path=target, restart=lambda: restarts.append(1))
    state = json.load(open(target + ".update-state.json", encoding="utf-8"))
    out["apply_swapped"] = open(target, "rb").read() == new
    out["apply_backup_ok"] = open(state["backup"], "rb").read() == old
    out["apply_db_backup"] = os.path.exists(state["db_backup"])
    out["apply_restarted"] = len(restarts)
    out["apply_state_starts"] = state["starts"]

    # --- startup guard: two unhealthy starts tolerated, third rolls back and blocks the bad version
    rolled = []
    m.selfupdate_startup_guard(path=target, restart=lambda: rolled.append(1))
    m.selfupdate_startup_guard(path=target, restart=lambda: rolled.append(1))
    out["guard_before"] = (len(rolled), open(target, "rb").read() == new)
    m.selfupdate_startup_guard(path=target, restart=lambda: rolled.append(1))
    out["guard_after"] = (len(rolled), open(target, "rb").read() == old)
    out["guard_blocked"] = json.load(open(target + ".update-blocked.json"))["sha"] == hashlib.sha256(new).hexdigest()
    out["guard_state"] = json.load(open(target + ".update-state.json")).get("rolled_back")

    # --- health notice
    sent = []
    class Bot:
        async def send_message(self, chat, text, **k): sent.append(text)
    class Ctx:
        bot = Bot()
    asyncio.run(m.selfupdate_confirm_health(Ctx(), path=target))
    out["health_msg"] = sent[0] if sent else ""
    out["health_state_cleared"] = not os.path.exists(target + ".update-state.json")

    # --- check cycle with a fake GitHub
    def cycle(path, data, **kw):
        flag = []
        async def go():
            fetch = (lambda *a: (data, "etag1")) if not callable(data) else data
            return await m.selfupdate_check(Ctx(), manual=True, path=path, fetch=fetch, restart=lambda: flag.append(1), **kw)
        return asyncio.run(go()), len(flag)
    m.selfupdate_smoke_test = lambda data: (True, "")        # smoke test covered above
    t2 = os.path.join(tmp, "c.py"); open(t2, "wb").write(old)
    out["check_same"] = cycle(t2, old)
    out["check_new"] = cycle(t2, new)
    out["check_new_written"] = open(t2, "rb").read() == new
    out["check_invalid"] = cycle(t2, b"print('hi')")
    def boom(*a): raise OSError("network down")
    out["check_fetch_fail"] = cycle(t2, boom)
    from urllib.error import HTTPError
    def missing(*a): raise HTTPError("https://api.github.com/repos/private/repo/contents/main.py", 404, "Not Found", {}, None)
    def forbidden(*a): raise HTTPError("https://api.github.com/repos/private/repo/contents/main.py", 403, "Forbidden", {}, None)
    out["check_404"] = cycle(t2, missing)
    out["check_403"] = cycle(t2, forbidden)

    # Automatic fetch failures notify the owner once without exposing credentials.
    sent[:] = []
    m._SELFUPDATE_LAST_ERROR = {"value": None}
    original_check = m.selfupdate_check
    async def missing_check(ctx): return "fetch_not_found"
    m.selfupdate_check = missing_check
    async def exercise_auto_notice():
        await m.selfupdate_job(Ctx())
        await m.selfupdate_job(Ctx())
        out["auto_notice_count"] = len(sent)
        out["auto_notice_text"] = sent[-1] if sent else ""
        async def recovered(ctx): return "up_to_date"
        m.selfupdate_check = recovered
        await m.selfupdate_job(Ctx())
        out["auto_notice_cleared"] = m._SELFUPDATE_LAST_ERROR["value"] is None
    asyncio.run(exercise_auto_notice())
    m.selfupdate_check = original_check

    t3 = os.path.join(tmp, "d.py"); open(t3, "wb").write(old)
    json.dump({"sha": hashlib.sha256(new).hexdigest()}, open(t3 + ".update-blocked.json", "w"))
    out["check_blocked"] = cycle(t3, new)
    out["blocked_untouched"] = open(t3, "rb").read() == old
    out["real_main_untouched"] = open(os.path.join(sys.argv[1], "main.py"), "rb").read() == real

    # --- safe defaults
    out["enabled_default"] = m.AUTO_UPDATE_ENABLED
    jobs = lambda app: [getattr(getattr(job, "callback", None), "__name__", "") for job in (app.job_queue.jobs() if callable(app.job_queue.jobs) else app.job_queue.jobs)]
    out["jobs_default"] = jobs(m.build_application())
    m.AUTO_UPDATE_ENABLED = True
    out["jobs_enabled"] = jobs(m.build_application())
    out["post_init_configured"] = getattr(m.build_application(), "post_init", None) is m.selfupdate_post_init

    # Health confirmation must still be scheduled when JobQueue is unavailable.
    scheduled = []
    class FakeLoop:
        def call_later(self, delay, callback): scheduled.append((delay, callback))
    class FakeApp:
        bot = Bot()
    state_path = os.path.join(tmp, "post-init-main.py")
    open(m._selfupdate_state_file(state_path), "w", encoding="utf-8").write("{}")
    confirmed = []
    original_confirm = m.selfupdate_confirm_health
    async def fake_confirm(context, path=None): confirmed.append((context.bot, path))
    m.selfupdate_confirm_health = fake_confirm
    async def exercise_post_init():
        from unittest.mock import patch
        with patch("asyncio.get_running_loop", return_value=FakeLoop()):
            await m.selfupdate_post_init(FakeApp(), path=state_path)
        scheduled[0][1]()
        await asyncio.sleep(0)
    asyncio.run(exercise_post_init())
    out["post_init_delay"] = scheduled[0][0]
    out["post_init_confirmed"] = len(confirmed)
    out["post_init_uses_bot"] = bool(confirmed and confirmed[0][0] is FakeApp.bot)
    out["post_init_path"] = confirmed[0][1] if confirmed else None
    m.selfupdate_confirm_health = original_confirm
    m.AUTO_UPDATE_ENABLED = False
    # owner-only /update
    replies = []
    class Msg:
        async def reply_text(self, t, **k): replies.append(t)
    class U:
        def __init__(s, uid): s.effective_user = type("u", (), {"id": uid})(); s.message = Msg()
    asyncio.run(m.selfupdate_command(U(555), Ctx())); out["cmd_outsider"] = list(replies)
    asyncio.run(m.selfupdate_command(U(m.ADMIN_ID), Ctx())); out["cmd_disabled"] = list(replies)
    print("JSON:" + json.dumps(out, ensure_ascii=False))
''')


class SelfUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DB_PATH=os.path.join(tmp, "t.db"), TELEGRAM_BOT_TOKEN="000:TEST",
                       ADMIN_ID="1")
            env.pop("AUTO_UPDATE_ENABLED", None)
            res = subprocess.run([sys.executable, "-c", CHILD, str(ROOT)], env=env,
                                 capture_output=True, text=True, timeout=300)
        line = next((l for l in res.stdout.splitlines() if l.startswith("JSON:")), None)
        if line is None:
            raise AssertionError(res.stdout + "\n" + res.stderr)
        cls.out = json.loads(line[5:])

    def test_validation_accepts_real_file_and_rejects_bad_ones(self):
        o = self.out
        self.assertTrue(o["valid_real"])
        self.assertFalse(o["valid_tiny"])
        self.assertFalse(o["valid_syntax"])
        self.assertFalse(o["valid_missing"])

    def test_smoke_test_imports_candidate_in_isolation(self):
        self.assertTrue(self.out["smoke_real"])
        self.assertFalse(self.out["smoke_bad"])

    def test_apply_backs_up_code_and_database_before_swapping(self):
        o = self.out
        self.assertTrue(o["apply_swapped"])
        self.assertTrue(o["apply_backup_ok"])
        self.assertTrue(o["apply_db_backup"])
        self.assertEqual(o["apply_restarted"], 1)
        self.assertEqual(o["apply_state_starts"], 0)

    def test_rollback_after_three_unhealthy_starts_and_bad_version_is_blocked(self):
        o = self.out
        self.assertEqual(o["guard_before"], [0, True])
        self.assertEqual(o["guard_after"], [1, True])
        self.assertTrue(o["guard_blocked"])
        self.assertTrue(o["guard_state"])

    def test_owner_is_told_how_the_update_ended(self):
        self.assertIn("برگشت", self.out["health_msg"])
        self.assertTrue(self.out["health_state_cleared"])

    def test_check_cycle_statuses(self):
        o = self.out
        self.assertEqual(o["check_same"], ["up_to_date", 0])
        self.assertEqual(o["check_new"], ["restarting", 1])
        self.assertTrue(o["check_new_written"])
        self.assertEqual(o["check_invalid"], ["invalid", 0])
        self.assertEqual(o["check_fetch_fail"], ["fetch_failed", 0])
        self.assertEqual(o["check_404"], ["fetch_not_found", 0])
        self.assertEqual(o["check_403"], ["fetch_forbidden", 0])
        self.assertEqual(o["auto_notice_count"], 1)
        self.assertIn("AUTO_UPDATE_TOKEN", o["auto_notice_text"])
        self.assertTrue(o["auto_notice_cleared"])
        self.assertEqual(o["check_blocked"], ["blocked", 0])
        self.assertTrue(o["blocked_untouched"])

    def test_real_main_py_is_never_touched_by_tests(self):
        self.assertTrue(self.out["real_main_untouched"])

    def test_health_confirmation_is_scheduled_without_job_queue(self):
        o = self.out
        self.assertTrue(o["post_init_configured"])
        self.assertEqual(o["post_init_delay"], 60)
        self.assertEqual(o["post_init_confirmed"], 1)
        self.assertTrue(o["post_init_uses_bot"])
        self.assertTrue(o["post_init_path"].endswith("post-init-main.py"))

    def test_disabled_by_default_and_owner_only_command(self):
        o = self.out
        self.assertFalse(o["enabled_default"])
        self.assertNotIn("selfupdate_job", o["jobs_default"])
        self.assertIn("selfupdate_job", o["jobs_enabled"])
        self.assertEqual(o["cmd_outsider"], [])
        self.assertTrue(any("خاموش" in t for t in o["cmd_disabled"]))


if __name__ == "__main__":
    unittest.main()
