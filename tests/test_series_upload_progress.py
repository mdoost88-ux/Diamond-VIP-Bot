"""Regression tests for the admin's unfinished-series upload warning."""
import ast
import sqlite3
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"
TREE = ast.parse(SOURCE.read_text(encoding="utf-8"))
NODE = next(
    node for node in TREE.body
    if isinstance(node, ast.FunctionDef) and node.name == "incomplete_series_uploads"
)


class IncompleteSeriesUploadTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                parent_id INTEGER,
                planned_episode_count INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                deleted_at TEXT,
                file_id TEXT,
                source_chat_id INTEGER,
                source_message_id INTEGER
            );
            CREATE TABLE series_completion (series_id INTEGER PRIMARY KEY);
            CREATE TABLE episode_batch_sessions (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER NOT NULL,
                status TEXT NOT NULL
            );
            CREATE TABLE episode_batch_items (
                id INTEGER PRIMARY KEY,
                session_id INTEGER NOT NULL,
                source_chat_id INTEGER,
                source_message_id INTEGER
            );
        """)
        namespace = {"db": self.db}
        exec(compile(ast.Module(body=[NODE], type_ignores=[]), str(SOURCE), "exec"), namespace)
        self.incomplete = namespace["incomplete_series_uploads"]

    def tearDown(self):
        self.db.close()

    def add_series(self, series_id, planned, name=None):
        self.db.execute(
            "INSERT INTO products(id,name,category,planned_episode_count) VALUES(?,?,'series',?)",
            (series_id, name or f"Series {series_id}", planned),
        )

    def add_uploaded(self, series_id, count):
        self.db.executemany(
            "INSERT INTO products(name,category,parent_id,active,file_id) VALUES(?,'episode',?,1,?)",
            [(f"Episode {i}", series_id, f"file-{series_id}-{i}") for i in range(count)],
        )

    def test_reports_remaining_count_from_published_episode_files(self):
        self.add_series(1, 55, "Series A")
        self.add_uploaded(1, 35)
        self.db.commit()
        rows = self.incomplete()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["received_count"], 35)
        self.assertEqual(rows[0]["planned_count"] - rows[0]["received_count"], 20)

    def test_counts_received_files_in_active_batch_queue_once(self):
        self.add_series(1, 55)
        self.add_uploaded(1, 35)
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(10,1,'collecting')")
        self.db.executemany(
            "INSERT INTO episode_batch_items(session_id,source_chat_id,source_message_id) VALUES(10,?,?)",
            [(100, 200), (100, 201), (100, 202)],
        )
        self.db.execute(
            "INSERT INTO products(name,category,parent_id,active,file_id,source_chat_id,source_message_id) "
            "VALUES('Pending','episode',1,0,'file-pending',100,200)"
        )
        self.db.commit()
        row = self.incomplete()[0]
        self.assertEqual(row["received_count"], 37)
        self.assertEqual(row["planned_count"] - row["received_count"], 18)

    def test_completed_series_are_not_reported_as_unfinished(self):
        self.add_series(1, 55)
        self.add_uploaded(1, 35)
        self.db.execute("INSERT INTO series_completion VALUES(1)")
        self.db.commit()
        self.assertEqual(self.incomplete(), [])

    def test_fully_uploaded_series_are_not_reported(self):
        self.add_series(1, 35)
        self.add_uploaded(1, 35)
        self.db.commit()
        self.assertEqual(self.incomplete(), [])

    def test_all_received_file_backed_episode_rows_count_including_pending(self):
        self.add_series(1, 3)
        self.db.executemany(
            "INSERT INTO products(name,category,parent_id,active,file_id) VALUES(?,'episode',1,?,?)",
            [("A", 1, "a"), ("B", 0, "b"), ("C", 1, None)],
        )
        self.db.commit()
        row = self.incomplete()[0]
        self.assertEqual(row["received_count"], 2)
        self.assertEqual(row["planned_count"] - row["received_count"], 1)


if __name__ == "__main__":
    unittest.main()
