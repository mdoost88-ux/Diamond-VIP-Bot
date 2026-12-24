"""Focused tests for Telegram-hosted SQLite backup and startup recovery."""
import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_helper(script, db_path):
    env = os.environ.copy()
    env.update({
        "DB_PATH": str(db_path),
        "DB_BACKUP_CHANNEL_ID": "-1001234567890",
        "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
        "ADMIN_ID": "9286109408",
        "CARD_NUMBER": "0000000000000000",
        "VIP_CHANNEL_ID": "",
    })
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=45
    )


class TelegramDatabaseBackupTests(unittest.TestCase):
    def make_database(self, path):
        connection = sqlite3.connect(path)
        connection.executescript("""
            CREATE TABLE users (id INTEGER PRIMARY KEY);
            CREATE TABLE products (id INTEGER PRIMARY KEY);
            CREATE TABLE orders (id INTEGER PRIMARY KEY);
            CREATE TABLE subscriptions (id INTEGER PRIMARY KEY);
            CREATE TABLE admin_logs (id INTEGER PRIMARY KEY);
            INSERT INTO users(id) VALUES (73);
        """)
        connection.commit()
        connection.close()
        return Path(path).read_bytes()

    def test_validate_accepts_intact_diamond_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "good.sqlite3"
            self.make_database(source)
            script = (
                "import main; "
                f"tables=main._db_backup_validate({str(source)!r}); "
                "assert {'users','products','orders','subscriptions','admin_logs'} <= tables"
            )
            result = run_helper(script, Path(tmp) / "runtime.db")
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

    def test_recovery_downloads_only_the_hash_verified_pinned_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite3"
            payload = self.make_database(source)
            digest = hashlib.sha256(payload).hexdigest()
            target = root / "restored.sqlite3"
            caption = f"DIAMOND_DB_BACKUP:v1 sha256={digest} bytes={len(payload)}"
            script = """
import main, pathlib
payload = __PAYLOAD__
calls = []
def api(method, args):
    calls.append((method,args))
    if method == "getChat":
        return {"pinned_message": {"caption": __CAPTION__, "document": {"file_id":"file-1"}}}
    if method == "getFile":
        return {"file_path":"backup/file.sqlite3", "file_size":len(payload)}
    raise AssertionError(method)
def download(file_path, destination):
    pathlib.Path(destination).write_bytes(payload)
assert main._restore_database_from_telegram(__TARGET__, api_call=api, downloader=download)
assert pathlib.Path(__TARGET__).is_file()
assert main._db_backup_validate(__TARGET__)
assert [item[0] for item in calls] == ["getChat","getFile"]
"""
            script = (script.replace("__PAYLOAD__", repr(payload))
                      .replace("__CAPTION__", repr(caption))
                      .replace("__TARGET__", repr(str(target))))
            result = run_helper(script, root / "runtime.db")
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
            restored = sqlite3.connect(target)
            self.assertEqual(restored.execute("SELECT id FROM users").fetchone()[0], 73)
            restored.close()

    def test_invalid_hash_does_not_create_or_replace_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = self.make_database(root / "source.sqlite3")
            caption = f"DIAMOND_DB_BACKUP:v1 sha256={'0' * 64} bytes={len(payload)}"
            target = root / "restored.sqlite3"
            script = """
import main, pathlib
payload = __PAYLOAD__
def api(method, args):
    if method == "getChat":
        return {"pinned_message": {"caption": __CAPTION__, "document": {"file_id":"file-1"}}}
    if method == "getFile":
        return {"file_path":"backup/file.sqlite3", "file_size":len(payload)}
def download(file_path, destination):
    pathlib.Path(destination).write_bytes(payload)
try:
    main._restore_database_from_telegram(__TARGET__, api_call=api, downloader=download)
except RuntimeError:
    pass
else:
    raise AssertionError("invalid backup unexpectedly restored")
assert not pathlib.Path(__TARGET__).exists()
"""
            script = (script.replace("__PAYLOAD__", repr(payload))
                      .replace("__CAPTION__", repr(caption))
                      .replace("__TARGET__", repr(str(target))))
            result = run_helper(script, root / "runtime.db")
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

    def test_existing_database_is_never_overwritten_by_telegram_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "existing.sqlite3"
            self.make_database(target)
            before = target.read_bytes()
            script = """
import main, pathlib
assert main._restore_database_from_telegram(
    __TARGET__, api_call=lambda *a: (_ for _ in ()).throw(AssertionError("network called"))
) is False
assert pathlib.Path(__TARGET__).read_bytes() == __BEFORE__
"""
            script = (script.replace("__TARGET__", repr(str(target)))
                      .replace("__BEFORE__", repr(before)))
            result = run_helper(script, root / "runtime.db")
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    unittest.main()
