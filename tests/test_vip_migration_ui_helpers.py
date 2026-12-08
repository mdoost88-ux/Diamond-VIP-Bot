"""Regression tests for the VIP migration form's shared UI helpers."""
import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_functions(*names):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    found = {node.name for node in wanted}
    if found != set(names):
        raise AssertionError(f"Missing source helpers: {set(names) - found}")
    namespace = {"datetime": datetime, "timedelta": timedelta, "timezone": timezone}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class VipMigrationUiHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helpers = load_functions(
            "_jalali_to_gregorian", "_receipt_date_bound", "clear_transient_flow_state"
        )

    def test_persian_and_arabic_digits_parse_to_same_jalali_date(self):
        parse = self.helpers["_receipt_date_bound"]
        persian = parse("۱۴۰۵/۰۹/۰۱")
        arabic = parse("١٤٠٥/٠٩/٠١")
        self.assertEqual(persian, arabic)
        self.assertEqual(persian, "2026-11-22T00:00:00+00:00")

    def test_end_date_includes_the_entire_jalali_day(self):
        parse = self.helpers["_receipt_date_bound"]
        result = parse("۱۴۰۵/۰۹/۰۱", True)
        self.assertEqual(result, "2026-11-22T23:59:59.999999+00:00")

    def test_invalid_date_shape_is_rejected(self):
        parse = self.helpers["_receipt_date_bound"]
        with self.assertRaises(ValueError):
            parse("۱۴۰۵/۰۹")

    def test_back_navigation_clears_migration_form_and_admin_state(self):
        clear = self.helpers["clear_transient_flow_state"]
        context = type("Context", (), {})()
        context.user_data = {
            "vip_migration_form": {"user_id": 7, "start": "2026-11-22"},
            "admin_state": "vip_migration_months",
            "current_page": "vip_migration_review_user_7",
            "nav_history": ["admin", "vip_migration_review"],
        }
        clear(context)
        self.assertNotIn("vip_migration_form", context.user_data)
        self.assertNotIn("admin_state", context.user_data)
        self.assertEqual(context.user_data["current_page"], "vip_migration_review_user_7")
        self.assertEqual(context.user_data["nav_history"], ["admin", "vip_migration_review"])


if __name__ == "__main__":
    unittest.main()
