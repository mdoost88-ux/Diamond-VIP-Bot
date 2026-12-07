"""Regression tests for VIP auto-delivery eligibility at subscription/completion boundaries."""
import ast
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_helper(db, status):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "vip_series_auto_eligible"
    )
    namespace = {
        "db": db,
        "now": lambda: datetime.fromisoformat("2026-12-08T12:00:00+00:00"),
        "current_vip_period": lambda user_id, at_time=None: {
            "start_date": "2026-12-08T10:00:00+00:00"
        },
        "parse_date": datetime.fromisoformat,
        "get_series_status": lambda series_id: status,
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["vip_series_auto_eligible"]


class VipCompletionTimingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            "CREATE TABLE series_completion(series_id INTEGER PRIMARY KEY, completed_at TEXT)"
        )

    def tearDown(self):
        self.db.close()

    def eligible(self, completed_at):
        self.db.execute("DELETE FROM series_completion")
        self.db.execute(
            "INSERT INTO series_completion(series_id,completed_at) VALUES(7,?)",
            (completed_at,),
        )
        self.db.commit()
        return load_helper(self.db, "completed")(42, 7)

    def test_completed_before_subscription_start_is_not_auto_delivered(self):
        self.assertFalse(self.eligible("2026-12-08T09:59:59+00:00"))

    def test_completion_at_exact_subscription_start_is_not_auto_delivered(self):
        self.assertFalse(self.eligible("2026-12-08T10:00:00+00:00"))

    def test_completion_after_subscription_start_is_auto_eligible_even_same_day(self):
        self.assertTrue(self.eligible("2026-12-08T10:00:01+00:00"))

    def test_ongoing_series_is_auto_eligible(self):
        helper = load_helper(self.db, "ongoing")
        self.assertTrue(helper(42, 7))


if __name__ == "__main__":
    unittest.main()
