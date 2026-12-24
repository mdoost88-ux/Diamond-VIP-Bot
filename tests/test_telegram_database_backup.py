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
assert state["revision"] == before, "read-only commits must not schedule backups"
main.db.execute("UPDATE settings SET value='rolled-back' WHERE key='backup_tracking_test'")
main.db.rollback()
assert state["revision"] == before
'''
        self.run_isolated(script)

    def test_verified_automatic_backup_edits_the_existing_pinned_message(self):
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
            document=SimpleNamespace(file_id="old-file", file_name="previous.sqlite3", file_size=123),
        )
        self.pinned = self.old
        self.edits = []
        self.sent = []
        self.pins = []
        self.deleted = []

    async def get_chat(self, chat_id):
        assert chat_id == main.DB_BACKUP_CHANNEL_ID
        return SimpleNamespace(pinned_message=self.pinned)

    async def edit_message_media(self, **kwargs):
        self.edits.append(kwargs)
        media = kwargs["media"]
        size = int(media.caption.split("bytes=")[1].split()[0])
        self.pinned = SimpleNamespace(
            message_id=kwargs["message_id"],
            caption=media.caption,
            document=SimpleNamespace(file_id="new-file", file_name=kwargs.get("filename"), file_size=size),
        )
        return self.pinned

    async def send_document(self, **kwargs):
        self.sent.append(kwargs)
        raise AssertionError("routine backup must not create a new channel message")

    async def pin_chat_message(self, **kwargs):
        self.pins.append(kwargs)
        raise AssertionError("routine backup must not pin again")

    async def delete_message(self, **kwargs):
        self.deleted.append(kwargs)

async def run():
    bot = FakeBot()
    main.db.execute("INSERT INTO settings(key,value) VALUES('backup_rotation_test','yes')")
    main.db.commit()
    result = await main._create_telegram_database_backup(bot, reason="test")
    assert result["message_id"] == 41
    assert bot.pinned.message_id == 41
    assert len(bot.edits) == 1
    assert bot.edits[0]["message_id"] == 41
    assert bot.sent == [] and bot.pins == [] and bot.deleted == []
    assert f"sha256={result['sha256']}" in bot.pinned.caption
    assert f"bytes={result['bytes']}" in bot.pinned.caption
    assert bot.pinned.document.file_size == result["bytes"]
    assert main._DB_CHANGE_TRACKING["backed_up_revision"] >= result["revision"]

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_existing_non_backup_pin_is_never_overwritten(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main.DB_BACKUP_CHANNEL_ID = -1001234567890

class FakeBot:
    def __init__(self):
        self.pinned = SimpleNamespace(
            message_id=77, caption="A human announcement",
            document=SimpleNamespace(file_id="human-file", file_name="announcement.pdf", file_size=123),
        )
        self.edits = []
        self.sent = []
        self.pins = []

    async def get_chat(self, chat_id):
        return SimpleNamespace(pinned_message=self.pinned)

    async def edit_message_media(self, **kwargs):
        self.edits.append(kwargs)

    async def send_document(self, **kwargs):
        self.sent.append(kwargs)

    async def pin_chat_message(self, **kwargs):
        self.pins.append(kwargs)

async def run():
    bot = FakeBot()
    try:
        await main._create_telegram_database_backup(bot, reason="test")
    except RuntimeError as exc:
        assert "refusing to overwrite" in str(exc)
    else:
        raise AssertionError("a non-backup pinned message must not be overwritten")
    assert bot.edits == [] and bot.sent == [] and bot.pins == []
    assert bot.pinned.message_id == 77

asyncio.run(run())
'''
        self.run_isolated(script)

    def test_first_backup_sends_and_pins_exactly_once(self):
        script = r'''
import asyncio
from types import SimpleNamespace
import main

main.DB_BACKUP_CHANNEL_ID = -1001234567890

class FakeBot:
    def __init__(self):
        self.pinned = None
        self.sent = []
        self.pins = []

    async def get_chat(self, chat_id):
        return SimpleNamespace(pinned_message=self.pinned)

    async def send_document(self, **kwargs):
        payload = kwargs["document"].read()
        self.sent.append(kwargs)
        self.uploaded = SimpleNamespace(
            message_id=88, caption=kwargs["caption"],
            document=SimpleNamespace(file_size=len(payload), file_name=kwargs["filename"]),
        )
        return self.uploaded

    async def pin_chat_message(self, **kwargs):
        self.pins.append(kwargs)
        self.pinned = self.uploaded

async def run():
    bot = FakeBot()
    result = await main._create_telegram_database_backup(bot, reason="first")
    assert result["message_id"] == 88
    assert len(bot.sent) == 1 and len(bot.pins) == 1
    assert bot.pins[0]["message_id"] == 88
    assert bot.pinned.message_id == 88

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
    assert main.db.in_transaction, "the backup worker must not commit another handler's transaction"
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



class TelegramManualBackupCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def _invoke(self, backup_side_effect=None, backup_result=None):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import main

        class FakeQuery:
            def __init__(self):
                self.data = "admin_backup"
                self.from_user = SimpleNamespace(id=9286109408)
                self.message = SimpleNamespace(chat_id=1234, message_id=5678)
                self.answer_calls = 0
                self.edits = []

            async def answer(self, *args, **kwargs):
                self.answer_calls += 1

            async def edit_message_text(self, text, *args, **kwargs):
                self.edits.append((text, kwargs))
                return None

        query = FakeQuery()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=9286109408),
            callback_query=query,
        )
        context = SimpleNamespace(user_data={"nav_keyboard": "page", "bottom_menu": "admin"}, bot=object())
        backup = AsyncMock(return_value=backup_result, side_effect=backup_side_effect)
        with (
            patch.object(main, "is_admin", return_value=True),
            patch.object(main, "admin_can_callback", return_value=True),
            patch.object(main, "log_admin"),
            patch.object(main, "_create_telegram_database_backup", backup),
        ):
            await main.callbacks(update, context)
        return query, backup

    async def test_manual_backup_click_edits_same_admin_message_on_success(self):
        query, backup = await self._invoke(
            backup_result={"message_id": 41, "bytes": 2048, "revision": 7, "sha256": "a" * 64}
        )
        self.assertEqual(query.answer_calls, 1, "the callback should be acknowledged only once")
        backup.assert_awaited_once()
        self.assertEqual(len(query.edits), 1)
        self.assertIn("با موفقیت", query.edits[0][0])
        self.assertIn("2048", query.edits[0][0].replace(",", ""))
        self.assertIsNotNone(query.edits[0][1].get("reply_markup"))

    async def test_manual_backup_click_shows_failure_on_same_admin_message(self):
        query, backup = await self._invoke(backup_side_effect=RuntimeError("test failure"))
        self.assertEqual(query.answer_calls, 1, "the callback should be acknowledged only once")
        backup.assert_awaited_once()
        self.assertEqual(len(query.edits), 1)
        self.assertIn("انجام نشد", query.edits[0][0])
        self.assertIn("RuntimeError", query.edits[0][0])
        self.assertIsNotNone(query.edits[0][1].get("reply_markup"))


if __name__ == "__main__":
    unittest.main()
