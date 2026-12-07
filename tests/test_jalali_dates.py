"""Regression tests for Iran-local Jalali date rendering."""
import ast
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_formatters():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {
        "_gregorian_to_jalali", "_persian_digits", "_as_datetime",
        "format_jalali_date", "format_jalali_datetime",
    }
    nodes = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    ]

    def parse_date(value):
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

    namespace = {
        "datetime": datetime,
        "timedelta": timedelta,
        "timezone": timezone,
        "parse_date": parse_date,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


class IranLocalJalaliDateTests(unittest.TestCase):
    def test_timestamp_near_utc_midnight_uses_iran_local_calendar_day(self):
        f = load_formatters()
        # 21:00 UTC is 00:30 the following day in Iran.
        self.assertEqual(
            f["format_jalali_date"]("2026-03-20T21:00:00+00:00"),
            "۱۴۰۵/۰۱/۰۱",
        )

    def test_datetime_shows_iran_local_time_and_date(self):
        f = load_formatters()
        self.assertEqual(
            f["format_jalali_datetime"]("2026-03-20T21:00:00+00:00"),
            "۱۴۰۵/۰۱/۰۱ ۰۰:۳۰",
        )


    def test_naive_datetime_is_interpreted_as_utc(self):
        f = load_formatters()
        self.assertEqual(
            f["format_jalali_datetime"](datetime(2026, 3, 20, 21, 0, 0)),
            "۱۴۰۵/۰۱/۰۱ ۰۰:۳۰",
        )

    def test_existing_iran_offset_is_not_applied_twice(self):
        f = load_formatters()
        self.assertEqual(
            f["format_jalali_datetime"]("2026-03-21T00:30:00+03:30"),
            "۱۴۰۵/۰۱/۰۱ ۰۰:۳۰",
        )


if __name__ == "__main__":
    unittest.main()
