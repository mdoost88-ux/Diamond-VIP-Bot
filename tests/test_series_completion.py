"""Regression tests for recording the actual episode count on series completion."""
import ast
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_completion_helper(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "mark_series_completed"
    )

    def stamp(value=None):
        return (value or datetime(2026, 12, 6, tzinfo=timezone.utc)).isoformat()

    namespace = {"db": db, "stamp": stamp}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["mark_series_completed"]


class SeriesCompletionTests(unittest.TestCase):
    def test_completion_persists_count_of_active_uploaded_episodes(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER,
                category TEXT NOT NULL,
                active INTEGER NOT NULL,
                deleted_at TEXT,
                file_id TEXT
            );
            CREATE TABLE series_completion (
                series_id INTEGER PRIMARY KEY,
                completed_at TEXT NOT NULL,
                completed_by INTEGER NOT NULL,
                actual_episode_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE series_status (
                series_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                updated_by INTEGER
            );
        """)
        try:
            db.executemany(
                "INSERT INTO products(id,parent_id,category,active,deleted_at,file_id) VALUES(?,10,'episode',?,?,?)",
                [
                    (1, 1, None, "file-1"),
                    (2, 1, None, "file-2"),
                    (3, 1, None, "file-3"),
                    (4, 0, None, "inactive-file"),
                    (5, 1, "2026-12-01T00:00:00+00:00", "deleted-file"),
                    (6, 1, None, None),
                ],
            )
            db.commit()

            actual = load_completion_helper(db)(10, 9286109408)
            row = db.execute(
                "SELECT actual_episode_count,completed_by FROM series_completion WHERE series_id=10"
            ).fetchone()

            self.assertEqual(actual, 3)
            self.assertEqual(row["actual_episode_count"], 3)
            self.assertEqual(row["completed_by"], 9286109408)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
