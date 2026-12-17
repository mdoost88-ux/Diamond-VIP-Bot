"""Customer file lookup fixes: partial search, ledger-only customers, single purchases,
VIP period/quota display and de-duplicated VIP selections. Synthetic data only."""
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
    d.execute("INSERT INTO users(id,username,created,first_name,last_name) VALUES(100,'ali_reza','2026-01-01 10:00:00','علی','رضایی')")
    d.execute("INSERT INTO users(id,username,created,first_name,last_name) VALUES(102,'ali_m','2026-02-02 10:00:00','علی','محمدی')")
    d.execute("INSERT INTO products(id,name,category,price,active) VALUES(10,'سریال الف','series',50000,1)")
    d.execute("INSERT INTO products(id,name,category,price,active,deleted_at) VALUES(12,'سریال حذفی','series',40000,0,'2026-03-01 00:00:00')")
    d.execute("INSERT INTO products(id,name,category,price,active) VALUES(13,'سریال ب','series',30000,1)")
    d.execute("INSERT INTO orders(user_id,product_id,amount,status,created) VALUES(100,10,50000,'approved','2026-03-05 09:00:00')")
    d.execute("INSERT INTO orders(user_id,product_id,amount,status,created) VALUES(100,12,40000,'approved','2026-03-06 09:00:00')")
    d.execute("INSERT INTO orders(user_id,product_id,amount,status,created) VALUES(777,10,50000,'approved','2026-03-08 09:00:00')")
    d.execute("INSERT INTO subscriptions(user_id,start_date,end_date,status) VALUES(100,'2026-12-01 00:00:00','2099-03-01 00:00:00','active')")
    d.execute("INSERT INTO vip_subscription_periods(id,user_id,start_date,end_date,quota_total,created_at,source) VALUES(1,100,'2026-12-01 00:00:00','2099-03-01 00:00:00',3,'2026-12-01 00:00:00','purchase')")
    d.execute("INSERT INTO vip_period_selections(period_id,user_id,series_id,selected_at) VALUES(1,100,10,'2026-12-02 10:00:00')")
    d.execute("INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) VALUES(100,10,1,'2026-12-02 10:00:05','2099-03-01 00:00:00')")
    d.execute("INSERT INTO vip_series_selections(user_id,series_id,period_id,selected_at,subscription_end) VALUES(100,13,0,'2025-11-01 10:00:00','2026-01-01 00:00:00')")
    d.commit()

    class Msg:
        def __init__(s, t): s.text = t; s.out = []
        async def reply_text(s, t, **k): s.out.append(t)
        async def edit_text(s, t, **k): s.out.append(t)
    class U:
        def __init__(s, t): s.effective_user = type("u", (), {"id": m.ADMIN_ID})(); s.message = Msg(t)
    class C:
        def __init__(s): s.user_data = {"admin_state": "customer_lookup"}
    def ask(q):
        u = U(q); asyncio.run(m.admin_text(u, C())); return "\n".join(u.message.out)

    def counts():
        return {t: d.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in
                ("users","orders","products","subscriptions","vip_subscription_periods",
                 "vip_period_selections","vip_series_selections","payment_receipts")}
    before = counts()
    out = {q: ask(q) for q in ("ali_reza", "reza", "رضایی", "علی", "777", "100", "order:3", "zzz-none")}
    hist = Msg("")
    asyncio.run(m.render_customer_history(hist, 100, 0))
    out["history"] = "\n".join(hist.out)
    out["unchanged"] = before == counts()
    print("JSON:" + json.dumps(out, ensure_ascii=False))
''')


class CustomerLookupFixTests(unittest.TestCase):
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

    def test_partial_username_and_name_search(self):
        for q in ("reza", "رضایی"):
            self.assertIn("شناسه کاربر: 100", self.out[q])

    def test_ambiguous_partial_search_lists_candidates_instead_of_guessing(self):
        self.assertIn("چند مشتری", self.out["علی"])
        self.assertIn("شناسه 100", self.out["علی"])
        self.assertIn("شناسه 102", self.out["علی"])
        self.assertNotIn("پرونده مشتری", self.out["علی"])

    def test_customer_with_records_but_no_user_row_is_found(self):
        self.assertIn("شناسه کاربر: 777", self.out["777"])

    def test_unknown_query_reports_not_found(self):
        self.assertIn("پیدا نشد", self.out["zzz-none"])

    def test_single_purchases_show_date_amount_and_flag_deleted_series(self):
        text = self.out["100"]
        self.assertIn("خریدهای تکی تأییدشده: 2", text)
        self.assertIn("سفارش #1", text)
        self.assertIn("غیرفعال/حذف‌شده از کاتالوگ", text)

    def test_vip_current_period_and_quota_are_shown(self):
        self.assertIn("دوره فعلی: #1 | سهمیه 3 | مصرف‌شده 1 | باقی‌مانده 2", self.out["100"])

    def test_vip_selections_are_deduplicated_and_legacy_is_labelled(self):
        text = self.out["100"]
        section = text.split("انتخاب‌های سریال VIP")[1].split("تاریخچه تحویل")[0]
        self.assertEqual(section.count("سریال الف"), 1)
        self.assertIn("قدیمی/خارج از سهمیه", section)

    def test_paginated_history_includes_legacy_selection(self):
        self.assertIn("انتخاب VIP قدیمی", self.out["history"])

    def test_lookup_is_read_only(self):
        self.assertTrue(self.out["unchanged"])


if __name__ == "__main__":
    unittest.main()
