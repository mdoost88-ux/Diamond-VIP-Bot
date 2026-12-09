"""Regression tests for VIP suspension enforcement."""
import ast
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_function(name, namespace):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == name
    )
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace[name]


class VipSuspensionTests(unittest.TestCase):
    def test_database_suspension_helper_reads_current_status(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE subscriptions(user_id INTEGER PRIMARY KEY,status TEXT)")
        db.executemany("INSERT INTO subscriptions VALUES(?,?)", [(7, "suspended"), (8, "active")])
        db.commit()
        try:
            helper = load_function("is_subscription_suspended", {"db": db})
            self.assertTrue(helper(7))
            self.assertFalse(helper(8))
            self.assertFalse(helper(9))
        finally:
            db.close()

    def test_suspension_blocks_even_previously_earned_series_grace(self):
        namespace = {
            "is_admin": lambda _uid: False,
            "is_subscription_suspended": lambda _uid: True,
            "vip_migration_access_blocked": lambda _uid: False,
            "subscription_is_valid": lambda *_args: False,
            "vip_series_is_selected": lambda *_args: False,
            "vip_series_earned_in_active_period": lambda *_args: False,
            "record_vip_series_start": lambda *_args, **_kwargs: None,
            "has_vip_series_grace": lambda *_args: True,
            "now": lambda: datetime(2026, 12, 6, tzinfo=timezone.utc),
        }
        access = load_function("has_vip_access", namespace)
        product = {"id": 10, "category": "series", "active": 1, "deleted_at": None}
        self.assertFalse(access(7, product))

    def test_earned_series_grace_returns_after_suspension_is_lifted(self):
        namespace = {
            "is_admin": lambda _uid: False,
            "is_subscription_suspended": lambda _uid: False,
            "vip_migration_access_blocked": lambda _uid: False,
            "subscription_is_valid": lambda *_args: False,
            "vip_series_is_selected": lambda *_args: False,
            "vip_series_earned_in_active_period": lambda *_args: False,
            "record_vip_series_start": lambda *_args, **_kwargs: None,
            "has_vip_series_grace": lambda *_args: True,
            "now": lambda: datetime(2026, 12, 6, tzinfo=timezone.utc),
        }
        access = load_function("has_vip_access", namespace)
        product = {"id": 10, "category": "series", "active": 1, "deleted_at": None}
        self.assertTrue(access(7, product))


if __name__ == "__main__":
    unittest.main()
