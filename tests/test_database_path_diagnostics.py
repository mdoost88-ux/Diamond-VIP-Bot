"""Read-only diagnostics for locating the bot's SQLite database."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class DatabasePathDiagnosticsTests(unittest.TestCase):
    def test_existing_database_is_inspected_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            candidate = Path(tmp) / "archive.db"
            connection = sqlite3.connect(candidate)
            connection.execute("CREATE TABLE diagnostic_sentinel (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO diagnostic_sentinel(id) VALUES (73)")
            connection.commit()
            connection.close()
            before = candidate.read_bytes()

            env = os.environ.copy()
            env.update({
                "DB_PATH": str(Path(tmp) / "bot-runtime.db"),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
                "ALLOW_EMPTY_DB": "1",
            })
            script = (
                "import main; "
                f"main._diagnose_database_candidates({str(candidate)!r})"
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
            self.assertIn("DB_DIAGNOSTIC_CANDIDATE", result.stderr)
            self.assertIn("integrity=ok", result.stderr)
            self.assertIn("diagnostic_sentinel", result.stderr)
            self.assertEqual(candidate.read_bytes(), before)

    def test_missing_database_is_reported_without_creating_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "not-created.db"
            env = os.environ.copy()
            env.update({
                "DB_PATH": str(Path(tmp) / "bot-runtime.db"),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
            })
            script = (
                "import main; "
                f"main._diagnose_database_candidates({str(missing)!r})"
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
            self.assertIn("exists=false", result.stderr)
            self.assertFalse(missing.exists())


    def test_startup_refuses_empty_database_when_archive_exists_elsewhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "diamond.db"
            connection = sqlite3.connect(archive)
            connection.execute("CREATE TABLE archive_sentinel (id INTEGER PRIMARY KEY)")
            connection.commit()
            connection.close()
            missing = root / "selected.db"

            env = os.environ.copy()
            env.update({
                "PYTHONPATH": str(ROOT),
                "DB_PATH": str(missing),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
            })
            result = subprocess.run(
                [sys.executable, "-c", "import main"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("DB_DIAGNOSTIC_REFUSING_EMPTY_DATABASE", result.stderr)
            self.assertIn(str(archive), result.stderr)
            self.assertFalse(missing.exists())


    def test_nested_sqlite_archive_is_discovered_and_inspected_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "volume" / "archives"
            archive_dir.mkdir(parents=True)
            archive = archive_dir / "diamond.db.backup-20261224.sqlite3"
            connection = sqlite3.connect(archive)
            connection.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO users(id) VALUES (11)")
            connection.commit()
            connection.close()
            before = archive.read_bytes()
            env = os.environ.copy()
            env.update({
                "DB_PATH": str(root / "missing.db"),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
                "ALLOW_EMPTY_DB": "1",
                "PYTHONPATH": str(ROOT),
            })
            script = (
                "import main; "
                f"main._diagnose_database_candidates({str(root / 'missing.db')!r})"
            )
            result = subprocess.run(
                [sys.executable, "-c", script], cwd=root, env=env,
                capture_output=True, text=True, timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\\n" + result.stderr)
            self.assertIn(str(archive), result.stderr)
            self.assertIn("'users': 1", result.stderr)
            self.assertEqual(archive.read_bytes(), before)



if __name__ == "__main__":
    unittest.main()
