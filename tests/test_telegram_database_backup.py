"""Focused tests for Telegram-backed database backup and startup recovery."""
import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = ("users", "products", "orders", "subscriptions", "admin_logs")


def make_database(path, marker_value="preserved"):
    connection = sqlite3.connect(path)
    for table in REQUIRED:
        connection.execute(f"CREATE TABLE {table} (value TEXT)")
    connection.execute("INSERT INTO users(value) VALUES (?)", (marker_value,))
    connection.commit()
    connection.close()
    return Path(path).read_bytes()


class TelegramDatabaseBackupTests(unittest.TestCase):
    def run_isolated(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.update({
                "PYTHONPATH": str(ROOT),
                "DB_PATH": str(Path(tmp) / "runtime.db"),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
                "DB_BACKUP_CHANNEL_ID": "",
            })
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

    def test_explicit_db_path_refuses_empty_database_when_working_archive_exists(self):
        script = r'''
import sqlite3, os
from pathlib import Path
# The archive must exist before import: startup diagnostics run before sqlite3.connect.
c = sqlite3.connect("diamond.db")
c.execute("CREATE TABLE archive_sentinel (value TEXT)")
c.commit(); c.close()
target = Path(os.environ["DB_PATH"])
assert not target.exists()
try:
    import main
except RuntimeError as exc:
    assert "working_directory" in str(exc)
else:
    raise AssertionError("startup must refuse an empty DB when a cwd archive exists")
assert not target.exists(), "startup must not create the configured database"
'''
        self.run_isolated(script)

    def test_database_validator_requires_integrity_and_core_schema(self):
        script = r'''
import sqlite3, tempfile, main
from pathlib import Path
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "good.sqlite3"
    c = sqlite3.connect(p)
    for name in ("users", "products", "orders", "subscriptions", "admin_logs"):
        c.execute(f"CREATE TABLE {name} (value TEXT)")
    c.commit(); c.close()
    assert main._db_validate_file(p) == (True, "ok")
    bad = Path(d) / "incomplete.sqlite3"
    c = sqlite3.connect(bad); c.execute("CREATE TABLE users (value TEXT)"); c.close()
    valid, reason = main._db_validate_file(bad)
    assert not valid and "missing required tables" in reason
'''
        self.run_isolated(script)

    def test_restore_downloads_and_verifies_before_installing(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.sqlite3"
            payload = make_database(source, "restored")
            digest = hashlib.sha256(payload).hexdigest()
            target = Path(tmp) / "restored.sqlite3"
            script = rf'''
import shutil, main, sqlite3
from pathlib import Path
source = {str(source)!r}
target = {str(target)!r}
caption = "DIAMOND_DB_BACKUP:v1 sha256={digest} bytes={len(payload)}"
def api(method, data):
    if method == "getChat":
        return {{"pinned_message": {{"caption": caption, "document": {{"file_id": "test-file", "file_size": {len(payload)}}}}}}}
    if method == "getFile":
        return {{"file_path": "mock/file.sqlite3"}}
    raise AssertionError(method)
def download(file_path, destination):
    assert file_path == "mock/file.sqlite3"
    assert Path(destination).parent == Path(target).parent
    shutil.copyfile(source, destination)
assert main._restore_database_from_telegram_backup(
    target, channel_id=-1001234567890, api_call=api, download_file=download
)
valid, reason = main._db_validate_file(target)
assert valid, reason
c = sqlite3.connect(target)
assert c.execute("SELECT value FROM users").fetchone()[0] == "restored"
c.close()
'''
            self.run_isolated(script)


    def test_restore_accepts_legacy_sqlite_backup_without_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "diamond-backup.sqlite3"
            payload = make_database(source, "legacy-restored")
            target = Path(tmp) / "restored.sqlite3"
            script = rf'''
import shutil, main, sqlite3
from pathlib import Path
source = {str(source)!r}
target = {str(target)!r}
def api(method, data):
    if method == "getChat":
        return {{"pinned_message": {{"caption": "پشتیبان قدیمی", "document": {{
            "file_id": "legacy-file", "file_name": "diamond-backup.sqlite3",
            "file_size": {len(payload)}
        }}}}}}
    if method == "getFile":
        return {{"file_path": "mock/legacy.sqlite3"}}
    raise AssertionError(method)
def download(file_path, destination):
    assert file_path == "mock/legacy.sqlite3"
    assert Path(destination).parent == Path(target).parent
    shutil.copyfile(source, destination)
assert main._restore_database_from_telegram_backup(
    target, channel_id=-1001234567890, api_call=api, download_file=download
)
valid, reason = main._db_validate_file(target)
assert valid, reason
c = sqlite3.connect(target)
assert c.execute("SELECT value FROM users").fetchone()[0] == "legacy-restored"
c.close()
'''
            self.run_isolated(script)

    def test_invalid_legacy_backup_never_replaces_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "invalid.sqlite3"
            connection = sqlite3.connect(source)
            connection.execute("CREATE TABLE users (value TEXT)")
            connection.commit()
            connection.close()
            target = Path(tmp) / "existing.sqlite3"
            original = b"keep-existing-database"
            target.write_bytes(original)
            script = rf'''
import shutil, main
source = {str(source)!r}
target = {str(target)!r}
def api(method, data):
    if method == "getChat":
        return {{"pinned_message": {{"caption": "", "document": {{
            "file_id": "legacy-file", "file_name": "invalid.sqlite3",
            "file_size": {source.stat().st_size}
        }}}}}}
    if method == "getFile":
        return {{"file_path": "mock/invalid.sqlite3"}}
    raise AssertionError(method)
def download(file_path, destination):
    shutil.copyfile(source, destination)
try:
    main._restore_database_from_telegram_backup(
        target, channel_id=-1001234567890, api_call=api, download_file=download
    )
except RuntimeError as exc:
    assert "SQLite/schema validation" in str(exc)
else:
    raise AssertionError("invalid legacy backup was accepted")
assert open(target, "rb").read() == {original!r}
'''
            self.run_isolated(script)

    def test_valid_existing_database_is_not_replaced_or_downloaded(self):
        script = r'''
import sqlite3, tempfile, main
from pathlib import Path
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "valid.sqlite3"
    c = sqlite3.connect(p)
    for name in ("users", "products", "orders", "subscriptions", "admin_logs"):
        c.execute(f"CREATE TABLE {name} (value TEXT)")
    c.commit(); c.close()
    before = p.read_bytes()
    def forbidden_api(method, data):
        raise AssertionError("Telegram must not be contacted for a valid DB")
    assert main._restore_database_from_telegram_backup(
        p, channel_id=-1001234567890, api_call=forbidden_api
    ) is False
    assert p.read_bytes() == before
'''
        self.run_isolated(script)

    def test_bad_hash_never_replaces_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.sqlite3"
            payload = make_database(source, "untrusted")
            target = Path(tmp) / "existing.sqlite3"
            original = b"keep-me-existing-file"
            target.write_bytes(original)
            script = rf'''
import shutil, main
source = {str(source)!r}
target = {str(target)!r}
caption = "DIAMOND_DB_BACKUP:v1 sha256={'0' * 64} bytes={len(payload)}"
def api(method, data):
    if method == "getChat":
        return {{"pinned_message": {{"caption": caption, "document": {{"file_id": "test-file", "file_size": {len(payload)}}}}}}}
    if method == "getFile":
        return {{"file_path": "mock/file.sqlite3"}}
    raise AssertionError(method)
def download(file_path, destination):
    shutil.copyfile(source, destination)
try:
    main._restore_database_from_telegram_backup(
        target, channel_id=-1001234567890, api_call=api, download_file=download
    )
except RuntimeError as exc:
    assert "SHA-256" in str(exc)
else:
    raise AssertionError("invalid backup hash was accepted")
assert open(target, "rb").read() == {original!r}
'''
            self.run_isolated(script)


class TelegramPinRollbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_unverified_new_pin_is_removed_and_previous_pin_restored(self):
        import main

        class FakeBot:
            def __init__(self):
                self.calls = []

            async def unpin_chat_message(self, **kwargs):
                self.calls.append(("unpin", kwargs))

            async def pin_chat_message(self, **kwargs):
                self.calls.append(("pin", kwargs))

        class Previous:
            message_id = 42

        bot = FakeBot()
        await main._db_restore_previous_pin(bot, -1001234567890, 99, Previous())
        self.assertEqual(
            [name for name, _ in bot.calls],
            ["unpin", "pin"],
        )
        self.assertEqual(bot.calls[0][1]["message_id"], 99)
        self.assertEqual(bot.calls[1][1]["message_id"], 42)

    async def test_unverified_new_pin_is_removed_when_no_previous_pin_existed(self):
        import main

        class FakeBot:
            def __init__(self):
                self.calls = []

            async def unpin_chat_message(self, **kwargs):
                self.calls.append(("unpin", kwargs))

            async def pin_chat_message(self, **kwargs):
                self.calls.append(("pin", kwargs))

        bot = FakeBot()
        await main._db_restore_previous_pin(bot, -1001234567890, 99, None)
        self.assertEqual([name for name, _ in bot.calls], ["unpin"])


class AutomaticDatabaseBackupTests(unittest.TestCase):
    def run_isolated(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            env = os.environ.copy()
            env.update({
                "PYTHONPATH": str(ROOT),
                "DB_PATH": str(Path(tmp) / "runtime.db"),
                "TELEGRAM_BOT_TOKEN": "123456:CI_DUMMY_TOKEN",
                "ADMIN_ID": "9286109408",
                "CARD_NUMBER": "0000000000000000",
                "VIP_CHANNEL_ID": "",
                "DB_BACKUP_CHANNEL_ID": "",
            })
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\\n" + result.stderr)

    def test_committed_database_changes_are_tracked_and_rollbacks_are_not(self):
        script = r'''
import main
state = main._DB_CHANGE_TRACKING
assert state["enabled"]
before = state["revision"]
main.db.execute("INSERT INTO settings(key,value) VALUES('backup_tracking_test','one')")
main.db.commit()
assert state["revision"] == before + 1
before = state["revision"]
main.db.execute("SELECT value FROM settings WHERE key='backup_tracking_test'").fetchall()
main.db.commit()
assert state["revision"] == before
main.db.execute("UPDATE settings SET value='rolled-back' WHERE key='backup_tracking_test'")
main.db.rollback()
assert state["revision"] == before
'''
        self.run_isolated(script)

    def test_existing_backup_is_replaced_on_the_same_pinned_message(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main.DB_BACKUP_CHANNEL_ID = -1001234567890

class FakeBot:
    def __init__(self):
        self.old = SimpleNamespace(
            message_id=41,
            caption=f"{main.DB_BACKUP_MARKER} sha256={'a' * 64} bytes=123",
            document=SimpleNamespace(file_size=123, file_name="previous.sqlite3"),
        )
        self.pinned = self.old
        self.edited = None
        self.sent = 0
        self.pinned_calls = 0
        self.deleted = []

    async def get_chat(self, chat_id):
        return SimpleNamespace(pinned_message=self.pinned)

    async def edit_message_media(self, **kwargs):
        assert kwargs["message_id"] == 41
        media = kwargs["media"]
        assert main.DB_BACKUP_MARKER in media.caption
        assert media.media.filename.endswith(".sqlite3")
        size = len(media.media.input_file_content)
        self.edited = SimpleNamespace(
            message_id=41, caption=media.caption,
            document=SimpleNamespace(file_size=size, file_name=media.media.filename),
        )
        self.pinned = self.edited
        return self.edited

    async def send_document(self, **kwargs):
        self.sent += 1
        raise AssertionError("routine backups must edit the existing message")

    async def pin_chat_message(self, **kwargs):
        self.pinned_calls += 1
        raise AssertionError("routine backups must not pin again")

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs["message_id"])

async def run():
    bot = FakeBot()
    main.db.execute("INSERT INTO settings(key,value) VALUES('backup_edit_test','yes')")
    main.db.commit()
    result = await main._create_telegram_database_backup(bot, reason="test")
    assert result["message_id"] == 41
    assert bot.pinned.message_id == 41
    assert bot.edited.document.file_size == result["bytes"]
    assert f"sha256={result['sha256']}" in bot.edited.caption
    assert bot.sent == 0 and bot.pinned_calls == 0 and bot.deleted == []

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_non_backup_pinned_message_is_never_overwritten(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main.DB_BACKUP_CHANNEL_ID = -1001234567890

class FakeBot:
    def __init__(self):
        self.pinned = SimpleNamespace(
            message_id=61, caption="An unrelated channel post",
            document=None,
        )
        self.edits = 0
        self.sent = 0

    async def get_chat(self, **kwargs):
        return SimpleNamespace(pinned_message=self.pinned)

    async def edit_message_media(self, **kwargs):
        self.edits += 1

    async def send_document(self, **kwargs):
        self.sent += 1

async def run():
    bot = FakeBot()
    try:
        await main._create_telegram_database_backup(bot, reason="test")
    except RuntimeError as exc:
        assert "not a recognized database backup" in str(exc)
    else:
        raise AssertionError("an unrelated pinned message must not be overwritten")
    assert bot.edits == 0 and bot.sent == 0

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_first_backup_is_sent_and_pinned_once_when_channel_has_no_pin(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main.DB_BACKUP_CHANNEL_ID = -1001234567890

class FakeBot:
    def __init__(self):
        self.pinned = None
        self.sent = 0
        self.pin_calls = 0

    async def get_chat(self, **kwargs):
        return SimpleNamespace(pinned_message=self.pinned)

    async def send_document(self, **kwargs):
        self.sent += 1
        payload = kwargs["document"].read()
        self.uploaded = SimpleNamespace(
            message_id=71, caption=kwargs["caption"],
            document=SimpleNamespace(file_size=len(payload)),
        )
        return self.uploaded

    async def pin_chat_message(self, **kwargs):
        self.pin_calls += 1
        self.pinned = self.uploaded

async def run():
    bot = FakeBot()
    result = await main._create_telegram_database_backup(bot, reason="first")
    assert result["message_id"] == 71
    assert bot.pinned.message_id == 71
    assert bot.sent == 1 and bot.pin_calls == 1

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_auto_refresh_failure_does_not_send_admin_message(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main._DB_CHANGE_TRACKING["revision"] = 2
main._DB_CHANGE_TRACKING["backed_up_revision"] = 1
main._DB_CHANGE_TRACKING["last_change_monotonic"] = 0

class FakeBot:
    def __init__(self): self.messages = 0
    async def get_chat(self, **kwargs): raise RuntimeError("test backup failure")
    async def send_message(self, *args, **kwargs): self.messages += 1

async def run():
    bot = FakeBot()
    await main.refresh_telegram_database_backup(SimpleNamespace(bot=bot))
    assert bot.messages == 0

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_backup_does_not_commit_another_handler_transaction(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main.DB_BACKUP_CHANNEL_ID = -1001234567890

class FakeBot:
    async def get_chat(self, **kwargs):
        raise AssertionError("backup must wait while a transaction is active")

async def run():
    before_revision = main._DB_CHANGE_TRACKING["revision"]
    main.db.execute("INSERT INTO settings(key,value) VALUES('backup_pending_test','uncommitted')")
    assert main.db.in_transaction
    await main.refresh_telegram_database_backup(SimpleNamespace(bot=FakeBot()))
    assert main.db.in_transaction
    assert main._DB_CHANGE_TRACKING["revision"] == before_revision
    main.db.rollback()

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_auto_refresh_is_scheduled_and_skips_a_clean_database(self):
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("run_repeating(refresh_telegram_database_backup, interval=10, first=20)", source)
        script = r'''
import asyncio
from types import SimpleNamespace
import main

class FakeBot:
    def __init__(self): self.sent = 0
    async def get_chat(self, **kwargs): raise AssertionError("clean DB must not upload")
    async def send_document(self, **kwargs): self.sent += 1

async def run():
    main._DB_CHANGE_TRACKING["backed_up_revision"] = main._DB_CHANGE_TRACKING["revision"]
    bot = FakeBot()
    await main.refresh_telegram_database_backup(SimpleNamespace(bot=bot))
    assert bot.sent == 0

asyncio.run(run())
'''
        self.run_isolated(script)


if __name__ == "__main__":
    unittest.main()
