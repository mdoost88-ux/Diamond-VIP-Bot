"""Regression tests for duplicate episode filenames across archive and batch queues."""
import ast
import re
import sqlite3
import unicodedata
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "main.py"


def load_helpers(db):
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    wanted = {"_normalize_episode_filename", "_find_episode_duplicate"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    if {n.name for n in nodes} != wanted:
        raise AssertionError("Duplicate filename helpers are missing")
    ns = {"db": db, "unicodedata": unicodedata, "re": re}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), "exec"), ns)
    return ns


class DuplicateEpisodeFilenameTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY, parent_id INTEGER, category TEXT,
                deleted_at TEXT, episode_number INTEGER, name TEXT, file_name TEXT,
                active INTEGER, file_id TEXT, file_unique_id TEXT
            );
            CREATE TABLE episode_batch_sessions (
                id INTEGER PRIMARY KEY, parent_id INTEGER, status TEXT
            );
            CREATE TABLE episode_batch_items (
                id INTEGER PRIMARY KEY, session_id INTEGER, file_id TEXT,
                file_unique_id TEXT, file_name TEXT, source_chat_id INTEGER,
                source_message_id INTEGER
            );
        """)
        self.helpers = load_helpers(self.db)

    def tearDown(self):
        self.db.close()

    def test_detects_filename_in_existing_inactive_pending_product(self):
        self.db.execute(
            "INSERT INTO products VALUES(1,10,'episode',NULL,-1,'pending','  Part 01.MP4 ',0,'f1','u1')")
        self.db.commit()
        found = self.helpers["_find_episode_duplicate"](10, "new-id", "new-unique", "part 01.mp4")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 1)
        self.assertEqual(found["active"], 0)

    def test_uses_legacy_episode_name_when_file_name_metadata_is_missing(self):
        self.db.execute(
            "INSERT INTO products VALUES(1,10,'episode',NULL,1,'legacy-name.mp4',NULL,1,'f1','u1')")
        self.db.commit()
        found = self.helpers["_find_episode_duplicate"](10, "f2", "u2", "legacy-name.mp4")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], 1)

    def test_detects_filename_in_an_active_batch_queue(self):
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(3,10,'collecting')")
        self.db.execute(
            "INSERT INTO episode_batch_items VALUES(5,3,'queued-id','queued-unique','Episode 02.MKV',7,99)")
        self.db.commit()
        found = self.helpers["_find_episode_duplicate"](10, "another-id", "another-unique", "episode 02.mkv")
        self.assertIsNotNone(found)
        self.assertEqual(found["name"], "فایل در صف آپلود")

    def test_cancelled_batch_queue_does_not_block_a_later_upload(self):
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(4,10,'cancelled')")
        self.db.execute(
            "INSERT INTO episode_batch_items VALUES(6,4,'cancelled-id','cancelled-unique','episode 03.mp4',7,100)")
        self.db.commit()
        self.assertIsNone(self.helpers["_find_episode_duplicate"](10, "new-id", "new-unique", "episode 03.mp4"))

    def test_filename_match_is_scoped_to_the_same_series(self):
        self.db.execute(
            "INSERT INTO products VALUES(1,11,'episode',NULL,1,'published','same-name.mp4',1,'f1','u1')")
        self.db.commit()
        self.assertIsNone(self.helpers["_find_episode_duplicate"](10, "f2", "u2", "same-name.mp4"))

    def test_normalizes_case_unicode_and_whitespace(self):
        normalize = self.helpers["_normalize_episode_filename"]
        self.assertEqual(normalize("  EPISODE   01.MP4 "), normalize("episode 01.mp4"))


    def test_current_batch_can_exclude_its_own_queue_but_detect_other_batches(self):
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(3,10,'collecting')")
        self.db.execute("INSERT INTO episode_batch_sessions VALUES(4,10,'collecting')")
        self.db.execute(
            "INSERT INTO episode_batch_items VALUES(5,3,'own-id','own-unique','episode 04.mp4',7,99)"
        )
        self.db.execute(
            "INSERT INTO episode_batch_items VALUES(6,4,'other-id','other-unique','episode 05.mp4',7,100)"
        )
        self.db.commit()
        helper = self.helpers["_find_episode_duplicate"]
        self.assertIsNone(helper(10, "own-id", "own-unique", "episode 04.mp4", exclude_session_id=3))
        self.assertIsNotNone(helper(10, "other-id", "other-unique", "episode 05.mp4", exclude_session_id=3))


if __name__ == "__main__":
    unittest.main()
