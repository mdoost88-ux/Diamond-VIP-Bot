import os
import asyncio
import io
import sqlite3
import logging
import secrets
import hashlib
import re
import sys
import unicodedata
import json as _db_json
import shutil as _db_shutil
import tempfile as _db_tempfile
import time as _db_time
import urllib.request as _db_urlrequest
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from telegram import (Update, Bot, InputFile, InputMediaDocument, InlineKeyboardButton,
                      InlineKeyboardMarkup as _TelegramInlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)
from telegram.error import RetryAfter

# Normalize generic navigation shortcuts before adding one shared footer.
# Reply-keyboard menus use the persistent bottom keyboard; inline-only pages receive
# equivalent callback buttons because Telegram cannot edit a message with a reply keyboard.
_SHARED_BOTTOM_NAV_LABELS = {"🔙 بازگشت", "🏠 منوی اصلی", "⚙️ پنل مدیریت", "🔙 پنل مدیریت"}

def TelegramInlineKeyboardMarkup(rows, *args, **kwargs):
    """Build inline menus with the shared navigation footer unless explicitly disabled."""
    navigation = kwargs.pop("navigation", True)
    cleaned_rows = []
    for row in rows:
        cleaned = [button for button in row
                   if str(getattr(button, "text", button)).strip() not in _SHARED_BOTTOM_NAV_LABELS]
        if cleaned:
            cleaned_rows.append(cleaned)

    # Inline-only screens (including menus edited in place) need their own footer:
    # Telegram cannot attach a persistent ReplyKeyboardMarkup to editMessageText.
    # Keep the footer in the final row so it is always below the page actions.
    if navigation:
        footer = [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")]
        if _BOTTOM_NAV_ADMIN.get():
            footer.append(InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"))
        footer.append(InlineKeyboardButton("🔙 بازگشت", callback_data="back"))
        cleaned_rows.append(footer)

    return _TelegramInlineKeyboardMarkup(cleaned_rows, *args, **kwargs)

# All navigation/action keyboards are rendered as persistent reply keyboards at the bottom.
# URL-only buttons (e.g. a private content access link) remain inline because Telegram
# reply keyboards cannot open URLs.
_BOTTOM_ACTIONS = {}
_BOTTOM_KEY_SEQUENCE = 0
_BOTTOM_NAV_ADMIN = ContextVar("diamond_bottom_nav_admin", default=False)


async def _render_menu_message(context, chat_id, text, *args, **kwargs):
    """Keep one visible bot menu message; replace it when Telegram requires a new reply keyboard."""
    # Keep the explicit text argument; extra positional arguments are forwarded below.
    text = clean_user_message_text(text)
    fallback_message = kwargs.pop("_fallback_message", None)
    if getattr(context, "bot", None) is None:
        # Test doubles and lightweight integrations may expose only Message.reply_text.
        if fallback_message is None:
            return None
        sent = await fallback_message.reply_text(text, *args, **kwargs)
        if sent is not None and getattr(sent, "message_id", None) is not None:
            context.user_data["menu_message_chat_id"] = chat_id
            context.user_data["menu_message_id"] = sent.message_id
        return sent
    markup = kwargs.get("reply_markup")
    old_chat_id = context.user_data.get("menu_message_chat_id")
    old_message_id = context.user_data.get("menu_message_id")
    same_chat = old_chat_id in (None, chat_id)

    # ReplyKeyboardMarkup cannot be attached to editMessageText. Send its replacement,
    # then remove the previous menu message so only one menu remains visible.
    replace_message = isinstance(markup, ReplyKeyboardMarkup) or not same_chat
    if old_message_id and not replace_message:
        edit_kwargs = dict(kwargs)
        try:
            return await context.bot.edit_message_text(
                chat_id=chat_id, message_id=int(old_message_id), text=text, **edit_kwargs
            )
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return None
            log.info("MENU_EDIT_FALLBACK chat_id=%s message_id=%s error=%s",
                     chat_id, old_message_id, exc)

    send_kwargs = dict(kwargs)
    sent = await context.bot.send_message(chat_id=chat_id, text=text, **send_kwargs)
    context.user_data["menu_message_chat_id"] = chat_id
    context.user_data["menu_message_id"] = sent.message_id
    if old_message_id and same_chat and int(old_message_id) != int(sent.message_id):
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=int(old_message_id))
        except Exception as exc:
            log.info("MENU_OLD_MESSAGE_DELETE_SKIPPED chat_id=%s message_id=%s error=%s",
                     chat_id, old_message_id, exc)
    return sent


def _clear_user_data_preserving_menu(context):
    """Reset navigation state without losing the ID of the one editable menu message."""
    menu_chat_id = context.user_data.get("menu_message_chat_id")
    menu_message_id = context.user_data.get("menu_message_id")
    context.user_data.clear()
    if menu_chat_id is not None and menu_message_id is not None:
        context.user_data["menu_message_chat_id"] = menu_chat_id
        context.user_data["menu_message_id"] = menu_message_id


class _MenuMessageProxy:
    """Route text replies from a persistent-menu action into the single menu message."""
    def __init__(self, message, context):
        self._message = message
        self._context = context

    def __getattr__(self, name):
        return getattr(self._message, name)

    async def reply_text(self, text, *args, **kwargs):
        return await _render_menu_message(
            self._context, self._message.chat_id, text, *args,
            _fallback_message=self._message, **kwargs
        )


def _dedupe_navigation_rows(rows):
    """Remove repeated navigation buttons while preserving all other choices."""
    result = []
    seen = set()
    for row in rows:
        clean_row = []
        for button in row:
            label = str(getattr(button, "text", button)).strip()
            if "منوی اصلی" in label:
                key = "__home__"
            elif label == "🔙 بازگشت":
                key = "__back__"
            else:
                key = label
            if key in seen:
                continue
            seen.add(key)
            clean_row.append(button)
        if clean_row:
            result.append(clean_row)
    return result

def _bottom_unique_suffix(number=None):
    # Random invisible tag keeps old keyboards unambiguous across bot restarts.
    bits = "".join(f"{byte:08b}" for byte in secrets.token_bytes(4))
    return "\u200b" + "".join("\u200b" if bit == "0" else "\u2063" for bit in bits)

def InlineKeyboardMarkup(rows, navigation=True):
    global _BOTTOM_KEY_SEQUENCE
    rows = _dedupe_navigation_rows(rows)
    if navigation:
        shared_labels = {"🔙 بازگشت", "🏠 منوی اصلی", "⚙️ پنل مدیریت", "🔙 پنل مدیریت"}
        rows = [[button for button in row if str(button.text).strip() not in shared_labels]
                for row in rows]
        rows = [row for row in rows if row]
    normalized_rows = []
    contains_url = False
    for row in rows:
        normalized = []
        for button in row:
            if getattr(button, "url", None):
                contains_url = True
            normalized.append(button)
        normalized_rows.append(normalized)
    if contains_url:
        return TelegramInlineKeyboardMarkup(rows, navigation=navigation)

    keyboard_rows = []
    for row in normalized_rows:
        keyboard_row = []
        for button in row:
            label = str(button.text)
            action = getattr(button, "callback_data", None)
            if action is not None:
                _BOTTOM_KEY_SEQUENCE += 1
                # Invisible separator makes repeated labels such as "Back" unambiguous.
                # Telegram reply-keyboard button text is limited to 64 characters.
                # Preserve the action mapping while shortening only unusually long labels.
                suffix = _bottom_unique_suffix(_BOTTOM_KEY_SEQUENCE)
                visible_limit = max(1, 64 - len(suffix))
                visible_label = label if len(label) <= visible_limit else label[:visible_limit - 1] + "…"
                key_text = visible_label + suffix
                mapped_action = "back" if label.strip() == "🔙 بازگشت" else str(action)
                _BOTTOM_ACTIONS[key_text] = mapped_action
                if "db" in globals():
                    db.execute("INSERT OR REPLACE INTO bottom_keyboard_actions(key_text,action,created_at) VALUES(?,?,?)",
                               (key_text, mapped_action, datetime.now(timezone.utc).isoformat()))
                keyboard_row.append(KeyboardButton(key_text))
            else:
                keyboard_row.append(KeyboardButton(label))
        if keyboard_row:
            keyboard_rows.append(keyboard_row)
    # Most detail screens receive shared Back/Home controls. Root menu screens
    # pass navigation=True because they are destinations, not child pages.
    if not navigation:
        if "db" in globals():
            db.commit()
        return ReplyKeyboardMarkup(keyboard_rows, resize_keyboard=True, is_persistent=True,
                                   one_time_keyboard=False, input_field_placeholder="یک گزینه را انتخاب کنید...")

    # Generic navigation controls are centralized in one footer row. Remove
    # legacy copies from page content so they never appear above the footer.
    footer = [KeyboardButton("🏠 منوی اصلی")]
    if _BOTTOM_NAV_ADMIN.get():
        footer.append(KeyboardButton("⚙️ پنل مدیریت"))
    footer.append(KeyboardButton("🔙 بازگشت"))
    keyboard_rows.append(footer)
    if "db" in globals():
        db.commit()
    return ReplyKeyboardMarkup(keyboard_rows, resize_keyboard=True, is_persistent=True,
                               one_time_keyboard=False, input_field_placeholder="یک گزینه را انتخاب کنید...")

# Required environment variables:
# TELEGRAM_BOT_TOKEN, ADMIN_ID, CARD_NUMBER, VIP_CHANNEL_ID
# Diamond VIP owner lock (best-effort anti-copy protection):
# The bot must authenticate as the one official Telegram bot, and the admin
# account must match the owner ID embedded in this source.
# NOTE: this is a deterrent, not tamper-proof licensing; a person able to edit
# the source can remove or alter any client-side check.
DIAMOND_OWNER_ID = 9286109408
DIAMOND_OFFICIAL_BOT_USERNAME = "MyVIPMovieCenterBot"
# Compatibility gate: prevents stale GitHub revisions from downgrading durable batch-upload fixes.
DIAMOND_UPDATE_COMPATIBILITY_MARKER = "diamond-vip-queue-v2-persist-before-count"
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", str(DIAMOND_OWNER_ID)))
CARD_NUMBER = os.getenv("CARD_NUMBER", "شماره کارت تنظیم نشده")
CHANNEL_ID = os.getenv("VIP_CHANNEL_ID")
def _diagnose_database_candidates(selected_path=None, enforce_selected_path=False):
    """Log database locations and inspect existing SQLite files without writing to them."""
    from pathlib import Path

    selected = Path(selected_path or DB_PATH).expanduser()
    try:
        selected_resolved = selected.resolve()
    except Exception:
        selected_resolved = selected
    working_dir = Path.cwd()
    candidates = [
        ("selected", selected),
        ("persistent_volume", Path("/app/data/diamond.db")),
        ("legacy_data", Path("/data/diamond.db")),
    ]
    # The working-directory database may be the only surviving archive
    # after a redeploy. Inspect it even when DB_PATH is explicitly configured:
    # startup must refuse to create an empty database while that archive exists.
    candidates.append(("working_directory", working_dir / "diamond.db"))
    seen = set()
    existing_files = []
    log.info(
        "DB_DIAGNOSTIC_START selected_path=%s cwd=%s app_data_dir_exists=%s "
        "data_dir_exists=%s",
        selected, working_dir, Path("/app/data").is_dir(), Path("/data").is_dir()
    )
    for label, candidate in candidates:
        try:
            resolved = candidate.resolve()
        except Exception:
            resolved = candidate
        identity = str(resolved)
        if identity in seen:
            continue
        seen.add(identity)
        if not resolved.is_file():
            log.info("DB_DIAGNOSTIC_CANDIDATE label=%s path=%s exists=false", label, resolved)
            continue
        existing_files.append((label, resolved))
        try:
            size = resolved.stat().st_size
            # mode=ro is essential: this diagnostic must never create or modify a DB.
            uri = resolved.as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=2)
            try:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                tables = [
                    row[0] for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
                    ).fetchall()
                ]
            finally:
                connection.close()
            log.info(
                "DB_DIAGNOSTIC_CANDIDATE label=%s path=%s exists=true size_bytes=%s "
                "integrity=%s table_count=%s tables=%s",
                label, resolved, size, integrity, len(tables), ",".join(tables[:80])
            )
        except Exception as exc:
            log.warning(
                "DB_DIAGNOSTIC_CANDIDATE label=%s path=%s exists=true inspection_error=%s",
                label, resolved, exc
            )

    # On real startup, never let SQLite silently create a blank database when
    # the configured path is missing but an existing archive is found elsewhere.
    alternatives = [
        (label, path) for label, path in existing_files
        if path != selected_resolved
    ]
    if enforce_selected_path and not selected_resolved.is_file() and alternatives:
        locations = ", ".join(f"{label}:{path}" for label, path in alternatives)
        log.critical(
            "DB_DIAGNOSTIC_REFUSING_EMPTY_DATABASE selected_path=%s existing_alternatives=%s",
            selected_resolved, locations
        )
        raise RuntimeError(
            "Configured database is missing while an existing database was found at "
            f"{locations}; refusing to create an empty database."
        )

    log.info("DB_DIAGNOSTIC_END")


DB_PATH = os.getenv("DB_PATH", "/data/diamond.db" if os.path.isdir("/data") else "diamond.db")
DB_BACKUP_CHANNEL_ID = os.getenv("DB_BACKUP_CHANNEL_ID", "").strip()
if DB_BACKUP_CHANNEL_ID and DB_BACKUP_CHANNEL_ID.lstrip("-").isdigit():
    DB_BACKUP_CHANNEL_ID = int(DB_BACKUP_CHANNEL_ID)
DB_BACKUP_MAX_BYTES = 20 * 1024 * 1024
DB_BACKUP_MARKER = "DIAMOND_DB_BACKUP:v1"
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
if CHANNEL_ID and CHANNEL_ID.lstrip("-").isdigit():
    CHANNEL_ID = int(CHANNEL_ID)


def _db_validate_file(path):
    """Validate SQLite integrity and the minimum Diamond VIP archive schema."""
    connection = None
    try:
        uri = os.path.abspath(path)
        connection = sqlite3.connect("file:" + uri + "?mode=ro", uri=True, timeout=5)
        integrity = connection.execute("PRAGMA integrity_check").fetchone()
        tables = {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        required = {"users", "products", "orders", "subscriptions", "admin_logs"}
        if not integrity or integrity[0] != "ok":
            return False, "SQLite integrity_check failed"
        missing = sorted(required - tables)
        if missing:
            return False, "missing required tables: " + ",".join(missing)
        return True, "ok"
    except Exception as exc:
        return False, str(exc)
    finally:
        if connection is not None:
            connection.close()


def _db_telegram_api_call(method, payload):
    if not TOKEN:
        raise RuntimeError("Telegram bot token is not configured.")
    request = _db_urlrequest.Request(
        f"https://api.telegram.org/bot{TOKEN}/{method}",
        data=_db_json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _db_urlrequest.urlopen(request, timeout=25) as response:
        result = _db_json.loads(response.read().decode("utf-8"))
    if not result.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {result.get('description', 'unknown error')}")
    return result.get("result")


def _db_download_telegram_file(file_path, destination):
    url = f"https://api.telegram.org/file/bot{TOKEN}/{file_path}"
    request = _db_urlrequest.Request(url, method="GET")
    with _db_urlrequest.urlopen(request, timeout=60) as response, open(destination, "wb") as output:
        _db_shutil.copyfileobj(response, output)
        output.flush()
        os.fsync(output.fileno())


def _restore_database_from_telegram_backup(target_path=None, channel_id=None,
                                           api_call=None, download_file=None):
    """Restore only the verified latest pinned Telegram backup; never overwrite a valid DB."""
    target_path = target_path or DB_PATH
    channel_id = DB_BACKUP_CHANNEL_ID if channel_id is None else channel_id
    api_call = api_call or _db_telegram_api_call
    download_file = download_file or _db_download_telegram_file
    if not channel_id:
        raise RuntimeError("DB_BACKUP_CHANNEL_ID is not configured.")
    if os.path.isfile(target_path):
        current_valid, _ = _db_validate_file(target_path)
        if current_valid:
            return False
    chat = api_call("getChat", {"chat_id": channel_id})
    pinned = chat.get("pinned_message") if isinstance(chat, dict) else None
    if not pinned:
        raise RuntimeError("No pinned Diamond VIP database backup was found in the private channel.")
    caption = pinned.get("caption") or ""
    document = pinned.get("document") or {}
    file_id = document.get("file_id")
    if not file_id:
        raise RuntimeError("The pinned backup has no downloadable document.")

    # New-format backups require marker, SHA-256 and declared-size verification.
    # Legacy SQLite archives are accepted only as explicitly named SQLite documents.
    is_legacy = DB_BACKUP_MARKER not in caption
    digest_match = re.search(r"\bsha256=([0-9a-f]{64})\b", caption)
    size_match = re.search(r"\bbytes=(\d+)\b", caption)
    if is_legacy:
        filename = str(document.get("file_name") or "")
        if os.path.splitext(filename)[1].lower() not in {".sqlite3", ".sqlite", ".db"}:
            raise RuntimeError("The pinned legacy backup must have a SQLite filename.")
        telegram_size = document.get("file_size")
        if telegram_size is None:
            raise RuntimeError("The pinned legacy backup has no declared file size.")
        declared_size = int(telegram_size)
    else:
        declared_size = int(size_match.group(1)) if size_match else None
        if not digest_match or not size_match:
            raise RuntimeError("The pinned backup metadata is incomplete.")

    if declared_size is None or declared_size <= 0 or declared_size > DB_BACKUP_MAX_BYTES:
        raise RuntimeError("The pinned backup exceeds Telegram's supported restore size.")
    telegram_size = document.get("file_size")
    if telegram_size is not None and int(telegram_size) != declared_size:
        raise RuntimeError("The pinned backup size metadata does not match the document.")
    file_info = api_call("getFile", {"file_id": file_id})
    file_path = file_info.get("file_path") if isinstance(file_info, dict) else None
    if not file_path:
        raise RuntimeError("Telegram did not provide a downloadable backup file.")
    parent = os.path.dirname(os.path.abspath(target_path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, temporary_path = _db_tempfile.mkstemp(prefix="diamond-db-restore-", suffix=".sqlite3", dir=parent)
    os.close(fd)
    try:
        download_file(file_path, temporary_path)
        actual_size = os.path.getsize(temporary_path)
        if actual_size != declared_size:
            raise RuntimeError("Downloaded backup size does not match its verified metadata.")
        digest = hashlib.sha256()
        with open(temporary_path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        if not is_legacy and digest.hexdigest() != digest_match.group(1):
            raise RuntimeError("Downloaded backup SHA-256 verification failed.")
        valid, reason = _db_validate_file(temporary_path)
        if not valid:
            raise RuntimeError("Downloaded backup failed SQLite/schema validation: " + reason)
        os.replace(temporary_path, target_path)
        log.info("DB_BACKUP_RESTORED channel=%s bytes=%s sha256=%s legacy=%s",
                 channel_id, actual_size, digest.hexdigest(), is_legacy)
        return True
    finally:
        try:
            if os.path.exists(temporary_path):
                os.remove(temporary_path)
        except OSError:
            log.warning("Could not remove temporary Telegram database restore file")




async def _db_restore_previous_pin(bot, channel_id, new_message_id, old_pinned):
    """Undo an unverified pin and restore whatever was pinned before rotation."""
    try:
        await bot.unpin_chat_message(chat_id=channel_id, message_id=new_message_id)
    except Exception:
        log.warning("Could not unpin unverified Telegram database backup")
    old_message_id = getattr(old_pinned, "message_id", None) if old_pinned else None
    if old_message_id:
        try:
            await bot.pin_chat_message(
                chat_id=channel_id, message_id=old_message_id, disable_notification=True
            )
        except Exception:
            log.exception("Could not restore the previous pinned Telegram channel message")


async def _create_telegram_database_backup(bot, reason="automatic", skip_if_clean=False):
    """Create, validate, upload and rotate one consistent SQLite backup."""
    async with _DB_BACKUP_LOCK:
        if skip_if_clean and (
            _DB_CHANGE_TRACKING["revision"] <= _DB_CHANGE_TRACKING["backed_up_revision"]
        ):
            return None
        if not DB_BACKUP_CHANNEL_ID:
            raise RuntimeError("DB_BACKUP_CHANNEL_ID is not configured.")

        backup_path = None
        backup_db = None
        try:
            fd, backup_path = _db_tempfile.mkstemp(
                prefix="diamond-db-backup-", suffix=".sqlite3", dir="/tmp"
            )
            os.close(fd)

            # Never commit another handler's in-flight transaction from this background job.
            # Wait for the owning operation to commit, then snapshot only durable state.
            if db.in_transaction:
                raise RuntimeError("A database transaction is still active; retry after it commits.")
            snapshot_revision = _DB_CHANGE_TRACKING["revision"]
            backup_db = sqlite3.connect(backup_path)
            db.backup(backup_db)
            backup_db.close()
            backup_db = None

            valid, validation_reason = _db_validate_file(backup_path)
            if not valid:
                raise RuntimeError(
                    "SQLite backup failed integrity/schema validation: " + validation_reason
                )
            backup_size = os.path.getsize(backup_path)
            if backup_size <= 0 or backup_size > DB_BACKUP_MAX_BYTES:
                raise RuntimeError(
                    "Database backup exceeds the supported 20 MB Telegram restore limit."
                )

            digest = hashlib.sha256()
            with open(backup_path, "rb") as backup_file:
                for chunk in iter(lambda: backup_file.read(1024 * 1024), b""):
                    digest.update(chunk)
            checksum = digest.hexdigest()

            old_chat = await bot.get_chat(DB_BACKUP_CHANNEL_ID)
            old_pinned = old_chat.pinned_message
            caption = (
                f"{DB_BACKUP_MARKER} sha256={checksum} bytes={backup_size}\\n"
                f"Diamond VIP verified SQLite backup; reason={reason}"
            )
            filename = (
                f"diamond-db-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.sqlite3"
            )

            if old_pinned:
                # Only replace a known SQLite backup. Never overwrite an unrelated pinned post.
                old_document = getattr(old_pinned, "document", None)
                old_filename = str(getattr(old_document, "file_name", "") or "")
                old_caption = getattr(old_pinned, "caption", "") or ""
                is_known_backup = (
                    old_document is not None
                    and (
                        DB_BACKUP_MARKER in old_caption
                        or os.path.splitext(old_filename)[1].lower() in {".sqlite3", ".sqlite", ".db"}
                    )
                )
                if not is_known_backup:
                    raise RuntimeError(
                        "The pinned channel message is not a recognized SQLite backup; "
                        "refusing to replace it."
                    )

                # Edit the existing message in place: its message_id and pin stay unchanged.
                with open(backup_path, "rb") as backup_file:
                    edited = await bot.edit_message_media(
                        chat_id=DB_BACKUP_CHANNEL_ID,
                        message_id=old_pinned.message_id,
                        media=InputMediaDocument(
                            media=InputFile(backup_file, filename=filename),
                            caption=caption,
                        ),
                    )
                if (
                    not edited
                    or getattr(edited, "message_id", None) != old_pinned.message_id
                    or DB_BACKUP_MARKER not in (getattr(edited, "caption", "") or "")
                    or f"sha256={checksum}" not in (getattr(edited, "caption", "") or "")
                    or f"bytes={backup_size}" not in (getattr(edited, "caption", "") or "")
                ):
                    raise RuntimeError("The existing pinned database backup could not be verified after editing.")

                verified_chat = await bot.get_chat(DB_BACKUP_CHANNEL_ID)
                verified_pin = verified_chat.pinned_message
                verified_document = getattr(verified_pin, "document", None)
                verified_size = getattr(verified_document, "file_size", None)
                if (
                    not verified_pin
                    or verified_pin.message_id != old_pinned.message_id
                    or DB_BACKUP_MARKER not in (verified_pin.caption or "")
                    or f"sha256={checksum}" not in (verified_pin.caption or "")
                    or f"bytes={backup_size}" not in (verified_pin.caption or "")
                    or (verified_size is not None and int(verified_size) != backup_size)
                ):
                    raise RuntimeError("The edited database backup is no longer the verified pinned message.")
                uploaded = verified_pin
            else:
                # First-ever backup only: create and pin one message. Future runs edit it.
                with open(backup_path, "rb") as backup_file:
                    uploaded = await bot.send_document(
                        chat_id=DB_BACKUP_CHANNEL_ID,
                        document=backup_file,
                        filename=filename,
                        caption=caption,
                        disable_notification=True,
                    )
                try:
                    await bot.pin_chat_message(
                        chat_id=DB_BACKUP_CHANNEL_ID,
                        message_id=uploaded.message_id,
                        disable_notification=True,
                    )
                    verified_chat = await bot.get_chat(DB_BACKUP_CHANNEL_ID)
                    verified_pin = verified_chat.pinned_message
                    verified_document = getattr(verified_pin, "document", None)
                    verified_size = getattr(verified_document, "file_size", None)
                    if (
                        not verified_pin
                        or verified_pin.message_id != uploaded.message_id
                        or DB_BACKUP_MARKER not in (verified_pin.caption or "")
                        or f"sha256={checksum}" not in (verified_pin.caption or "")
                        or f"bytes={backup_size}" not in (verified_pin.caption or "")
                        or (verified_size is not None and int(verified_size) != backup_size)
                    ):
                        raise RuntimeError("The first database backup could not be verified after pinning.")
                    uploaded = verified_pin
                except Exception:
                    await _db_restore_previous_pin(
                        bot, DB_BACKUP_CHANNEL_ID, uploaded.message_id, None
                    )
                    raise RuntimeError("The first database backup could not be verified.") from None

            _DB_CHANGE_TRACKING["backed_up_revision"] = max(
                _DB_CHANGE_TRACKING["backed_up_revision"], snapshot_revision
            )
            _DB_BACKUP_STATE["last_error"] = None
            log.info(
                "DB_BACKUP_CREATED reason=%s revision=%s bytes=%s sha256=%s",
                reason, snapshot_revision, backup_size, checksum,
            )
            return {
                "message_id": uploaded.message_id,
                "revision": snapshot_revision,
                "bytes": backup_size,
                "sha256": checksum,
            }
        finally:
            if backup_db is not None:
                backup_db.close()
            if backup_path and os.path.exists(backup_path):
                try:
                    os.remove(backup_path)
                except OSError:
                    log.warning("Could not remove temporary Telegram database backup file")


async def refresh_telegram_database_backup(context: ContextTypes.DEFAULT_TYPE):
    """Debounce committed DB changes and retry Telegram backup failures automatically."""
    if db.in_transaction:
        return
    revision = _DB_CHANGE_TRACKING["revision"]
    if revision <= _DB_CHANGE_TRACKING["backed_up_revision"]:
        return
    if _db_time.monotonic() - _DB_CHANGE_TRACKING["last_change_monotonic"] < 2.0:
        return

    try:
        result = await _create_telegram_database_backup(
            context.bot, reason="automatic", skip_if_clean=True
        )
        if result:
            log.info(
                "DB_BACKUP_AUTO_REFRESH_OK revision=%s message_id=%s",
                result["revision"], result["message_id"],
            )
    except Exception as exc:
        error_key = type(exc).__name__
        _DB_BACKUP_STATE["last_error"] = error_key
        log.error("Automatic Telegram database backup failed (%s)", error_key)


def _ensure_database_available():
    """Recover a missing/corrupt production DB before sqlite3.connect can create an empty one."""
    valid, reason = _db_validate_file(DB_PATH) if os.path.isfile(DB_PATH) else (False, "database file missing")
    if valid:
        return
    production_path = os.path.abspath(DB_PATH).startswith(("/app/data/", "/data/"))
    if DB_BACKUP_CHANNEL_ID:
        _restore_database_from_telegram_backup(DB_PATH, DB_BACKUP_CHANNEL_ID)
        valid, reason = _db_validate_file(DB_PATH)
        if not valid:
            raise RuntimeError("Recovered database did not pass final validation: " + reason)
        return
    if production_path:
        raise RuntimeError(
            "Production database is missing or invalid and DB_BACKUP_CHANNEL_ID is not configured; "
            "refusing to create an empty database. " + reason
        )




logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO
)
log = logging.getLogger("diamond")

_diagnose_database_candidates(DB_PATH, enforce_selected_path=not bool(DB_BACKUP_CHANNEL_ID))
_ensure_database_available()
_DB_CHANGE_TRACKING = {
    "enabled": False,
    "revision": 0,
    "backed_up_revision": 0,
    "last_change_monotonic": 0.0,
}
_DB_BACKUP_STATE = {"last_error": None, "last_notice_monotonic": 0.0}
_DB_BACKUP_LOCK = asyncio.Lock()


class _TrackedSQLiteConnection(sqlite3.Connection):
    """Track committed data changes without treating read-only commits as mutations."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._tracked_total_changes = self.total_changes

    def _mark_committed_change(self):
        if _DB_CHANGE_TRACKING["enabled"]:
            _DB_CHANGE_TRACKING["revision"] += 1
            _DB_CHANGE_TRACKING["last_change_monotonic"] = _db_time.monotonic()

    def commit(self):
        had_transaction = self.in_transaction
        super().commit()
        current_changes = self.total_changes
        if had_transaction and current_changes > self._tracked_total_changes:
            self._mark_committed_change()
        self._tracked_total_changes = current_changes

    def rollback(self):
        super().rollback()
        self._tracked_total_changes = self.total_changes

    def executescript(self, sql_script):
        previous_changes = self.total_changes
        result = super().executescript(sql_script)
        current_changes = self.total_changes
        if current_changes > previous_changes:
            self._mark_committed_change()
        self._tracked_total_changes = current_changes
        return result


db = sqlite3.connect(
    DB_PATH, check_same_thread=False, factory=_TrackedSQLiteConnection
)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys=ON")

db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN ('series','episode')),
    price INTEGER NOT NULL DEFAULT 0,
    file_id TEXT,
    file_type TEXT DEFAULT 'video',
    parent_id INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    published_at TEXT,
    source_chat_id INTEGER,
    source_message_id INTEGER
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created TEXT NOT NULL,
    receipt_file_id TEXT,
    receipt_type TEXT
);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS test_expiry_backup (
    user_id INTEGER PRIMARY KEY,
    original_start_date TEXT NOT NULL,
    original_end_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_users (
 user_id INTEGER PRIMARY KEY,
 role TEXT NOT NULL CHECK(role IN ('viewer','support','finance','content','full')),
 is_active INTEGER NOT NULL DEFAULT 1,
 created_by INTEGER NOT NULL,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    details TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vip_deliveries (
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    sent_at TEXT,
    error TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    retry_at TEXT,
    created_at TEXT,
    last_attempt_at TEXT,
    resend_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(user_id, product_id)
);
CREATE TABLE IF NOT EXISTS vip_episode_deliveries (
    user_id INTEGER NOT NULL,
    episode_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    sent_at TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    last_attempt_at TEXT,
    PRIMARY KEY(user_id, episode_id)
);
CREATE TABLE IF NOT EXISTS subscription_reminders (
    user_id INTEGER NOT NULL,
    end_date TEXT NOT NULL,
    days_before INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY(user_id, end_date, days_before)
);
CREATE TABLE IF NOT EXISTS vip_selection_reminders (
    period_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    reminder_no INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    remaining_quota INTEGER NOT NULL,
    PRIMARY KEY(period_id, reminder_no)
);
CREATE INDEX IF NOT EXISTS idx_vip_selection_reminders_user
    ON vip_selection_reminders(user_id, period_id);
CREATE TABLE IF NOT EXISTS content_delivery_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    access_type TEXT NOT NULL,
    event_type TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_attempts (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 user_id INTEGER NOT NULL,
 product_id INTEGER NOT NULL,
 access_type TEXT NOT NULL,
 event_type TEXT NOT NULL,
 status TEXT NOT NULL,
 telegram_message_id INTEGER,
 telegram_file_id TEXT,
 error_text TEXT,
 attempted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_delivery_attempts_user_product ON delivery_attempts(user_id,product_id,attempted_at);

CREATE TABLE IF NOT EXISTS secure_access_links (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    access_type TEXT NOT NULL CHECK(access_type IN ('purchase','vip')),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS content_delivery_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sent_at TEXT NOT NULL,
    deleted_at TEXT,
    delete_error TEXT
);
CREATE TABLE IF NOT EXISTS delivery_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    series_id INTEGER NOT NULL,
    access_type TEXT NOT NULL CHECK(access_type IN ('purchase','vip')),
    status TEXT NOT NULL DEFAULT 'sending',
    expected_count INTEGER NOT NULL,
    sent_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    last_customer_message_id INTEGER,
    admin_report_message_id INTEGER,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    acknowledged_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_delivery_rounds_user_series
    ON delivery_rounds(user_id,series_id,created_at);
CREATE TABLE IF NOT EXISTS delivery_round_episodes (
    round_id INTEGER NOT NULL,
    episode_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    customer_message_id INTEGER,
    error_text TEXT,
    PRIMARY KEY(round_id,episode_id),
    FOREIGN KEY(round_id) REFERENCES delivery_rounds(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_delivery_round_episodes_status
    ON delivery_round_episodes(round_id,status);
CREATE TABLE IF NOT EXISTS delivery_acknowledgements (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 user_id INTEGER NOT NULL,
 product_id INTEGER NOT NULL,
 message_id INTEGER NOT NULL,
 acknowledged_at TEXT NOT NULL,
 UNIQUE(user_id, product_id, message_id)
);

CREATE TABLE IF NOT EXISTS bottom_keyboard_actions (
    key_text TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_batch_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    parent_id INTEGER NOT NULL,
    expected_count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'collecting',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    file_type TEXT NOT NULL,
    source_chat_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    UNIQUE(session_id, source_chat_id, source_message_id),
    FOREIGN KEY(session_id) REFERENCES episode_batch_sessions(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS independent_upload_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    parent_id INTEGER NOT NULL,
    expected_count INTEGER NOT NULL,
    selected_numbers TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'collecting',
    status_chat_id INTEGER,
    status_message_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_independent_upload_sessions_admin_status
    ON independent_upload_sessions(admin_id,status);
CREATE TABLE IF NOT EXISTS independent_upload_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL,
    episode_number INTEGER,
    file_id TEXT NOT NULL,
    file_type TEXT NOT NULL,
    file_unique_id TEXT,
    file_name TEXT,
    source_chat_id INTEGER NOT NULL,
    source_message_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_number',
    note TEXT,
    UNIQUE(session_id,source_chat_id,source_message_id),
    FOREIGN KEY(session_id) REFERENCES independent_upload_sessions(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_independent_upload_items_session_status
    ON independent_upload_items(session_id,status);
CREATE TABLE IF NOT EXISTS vip_series_progress (
    user_id INTEGER NOT NULL,
    series_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    last_episode_id INTEGER,
    PRIMARY KEY(user_id, series_id)
);
CREATE TABLE IF NOT EXISTS vip_subscription_periods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    quota_total INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'migration',
    order_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_vip_period_user_dates
    ON vip_subscription_periods(user_id, start_date, end_date);
CREATE TABLE IF NOT EXISTS vip_series_selections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    series_id INTEGER NOT NULL,
    period_id INTEGER NOT NULL,
    selected_at TEXT NOT NULL,
    subscription_end TEXT NOT NULL,
    UNIQUE(period_id, series_id)
);
CREATE INDEX IF NOT EXISTS idx_vip_series_selections_series ON vip_series_selections(series_id);
CREATE TABLE IF NOT EXISTS vip_period_selections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    series_id INTEGER NOT NULL,
    selected_at TEXT NOT NULL,
    UNIQUE(period_id, series_id)
);
CREATE TABLE IF NOT EXISTS vip_series_period_progress (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    series_id INTEGER NOT NULL,
    period_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    last_episode_id INTEGER,
    UNIQUE(user_id, series_id, period_id)
);
CREATE INDEX IF NOT EXISTS idx_vip_period_selections_user_period ON vip_period_selections(user_id, period_id);
CREATE TABLE IF NOT EXISTS vip_migration_review (
    user_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL,
    detected_at TEXT NOT NULL,
    blocks_access INTEGER NOT NULL DEFAULT 1,
    resolved_at TEXT,
    resolved_by INTEGER,
    resolution_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_vip_migration_review_access
    ON vip_migration_review(blocks_access, resolved_at);
CREATE TABLE IF NOT EXISTS series_completion (
    series_id INTEGER PRIMARY KEY,
    completed_at TEXT NOT NULL,
    completed_by INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS series_status (
    series_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('ongoing','completed')),
    updated_at TEXT NOT NULL,
    updated_by INTEGER
);
""")

# Persist Telegram display names for customer search and support records.
_user_columns = {row["name"] for row in db.execute("PRAGMA table_info(users)").fetchall()}
for _column in ("first_name", "last_name"):
    if _column not in _user_columns:
        db.execute(f"ALTER TABLE users ADD COLUMN {_column} TEXT")
db.commit()

# Durable receipt ledger: receipts survive deletion of operational order rows.
db.executescript("""
CREATE TABLE IF NOT EXISTS payment_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL UNIQUE,
    user_id INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    product_id INTEGER,
    receipt_file_id TEXT NOT NULL,
    receipt_type TEXT,
    created TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
);
CREATE INDEX IF NOT EXISTS idx_payment_receipts_user ON payment_receipts(user_id, created);
CREATE INDEX IF NOT EXISTS idx_payment_receipts_created ON payment_receipts(created);
CREATE INDEX IF NOT EXISTS idx_payment_receipts_status ON payment_receipts(status);
""")
db.execute("""INSERT OR IGNORE INTO payment_receipts(order_id,user_id,amount,receipt_file_id,receipt_type,created,status)
    SELECT id,user_id,amount,receipt_file_id,receipt_type,created,status FROM orders
    WHERE receipt_file_id IS NOT NULL AND TRIM(receipt_file_id)<>''""")
db.commit()

# Safe, additive migrations: preserve the existing SQLite database and its records.
def ensure_column(table, column, declaration):
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

ensure_column("products", "file_type", "TEXT NOT NULL DEFAULT 'video'")
ensure_column("products", "deleted_at", "TEXT")
ensure_column("products", "deleted_by", "INTEGER")
ensure_column("products", "episode_number", "INTEGER")
ensure_column("products", "file_unique_id", "TEXT")
ensure_column("products", "file_name", "TEXT")
ensure_column("products", "planned_episode_count", "INTEGER NOT NULL DEFAULT 0")
ensure_column("products", "price_mode", "TEXT NOT NULL DEFAULT 'auto'")
# Owner confirmed all pre-existing series used automatic pricing.
db.execute("UPDATE products SET price_mode='auto' WHERE category='series' AND (price_mode IS NULL OR TRIM(price_mode)='')")
db.executescript("""
CREATE TABLE IF NOT EXISTS product_file_replacement_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL,
    old_file_id TEXT,
    old_file_type TEXT,
    old_file_unique_id TEXT,
    old_file_name TEXT,
    old_source_chat_id INTEGER,
    old_source_message_id INTEGER,
    replaced_by INTEGER NOT NULL,
    replaced_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_file_replacement_product
    ON product_file_replacement_history(product_id, replaced_at);
""")
ensure_column("payment_receipts", "product_id", "INTEGER")
# Recover product type for older receipt-ledger rows while their order still exists.
db.execute("""UPDATE payment_receipts
    SET product_id=(SELECT product_id FROM orders WHERE orders.id=payment_receipts.order_id)
    WHERE product_id IS NULL AND EXISTS (
        SELECT 1 FROM orders WHERE orders.id=payment_receipts.order_id
    )""")
ensure_column("series_completion", "actual_episode_count", "INTEGER NOT NULL DEFAULT 0")
# Backfill the actual uploaded episode count for series completed by older versions.
db.execute("""UPDATE series_completion SET actual_episode_count=(
    SELECT COUNT(*) FROM products e
    WHERE e.parent_id=series_completion.series_id AND e.category='episode'
    AND e.active=1 AND e.deleted_at IS NULL AND e.file_id IS NOT NULL
) WHERE actual_episode_count=0""")
ensure_column("episode_batch_items", "file_unique_id", "TEXT")
ensure_column("episode_batch_items", "file_name", "TEXT")
# Keep the live Telegram status message linked to its durable upload session.
# This prevents status updates from becoming detached after user_data is rebuilt.
ensure_column("episode_batch_sessions", "status_chat_id", "INTEGER")
ensure_column("episode_batch_sessions", "status_message_id", "INTEGER")
ensure_column("episode_batch_sessions", "status_received_count", "INTEGER NOT NULL DEFAULT -1")
# One-time, non-destructive backfill: preserve the current ID-based episode order.
for _ep in db.execute(
    "SELECT id,parent_id FROM products WHERE category='episode' AND episode_number IS NULL ORDER BY parent_id,id"
).fetchall():
    _next_no = db.execute(
        "SELECT COUNT(*) FROM products WHERE parent_id=? AND category='episode' AND id<=?",
        (_ep["parent_id"], _ep["id"]),
    ).fetchone()[0]
    db.execute("UPDATE products SET episode_number=? WHERE id=?", (_next_no, _ep["id"]))
db.commit()
ensure_column("orders", "receipt_type", "TEXT")
ensure_column("vip_series_selections", "period_id", "INTEGER NOT NULL DEFAULT 0")
# Older saved databases may have created this table without an integer ID.
# CREATE TABLE IF NOT EXISTS does not alter an existing table, so rebuild it
# transactionally when needed and copy every legacy selection without loss.
_vip_selection_columns = {
    row["name"] for row in db.execute("PRAGMA table_info(vip_series_selections)").fetchall()
}
if "id" not in _vip_selection_columns:
    db.execute("SAVEPOINT migrate_vip_series_selections_id")
    try:
        db.execute("""
            CREATE TABLE vip_series_selections__new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                series_id INTEGER NOT NULL,
                period_id INTEGER NOT NULL DEFAULT 0,
                selected_at TEXT NOT NULL,
                subscription_end TEXT NOT NULL
            )
        """)
        db.execute("""
            INSERT INTO vip_series_selections__new
                (user_id, series_id, period_id, selected_at, subscription_end)
            SELECT user_id, series_id, COALESCE(period_id, 0), selected_at, subscription_end
            FROM vip_series_selections
        """)
        db.execute("DROP TABLE vip_series_selections")
        db.execute("ALTER TABLE vip_series_selections__new RENAME TO vip_series_selections")
        db.execute("CREATE INDEX IF NOT EXISTS idx_vip_series_selections_series ON vip_series_selections(series_id)")
        db.execute("RELEASE SAVEPOINT migrate_vip_series_selections_id")
    except Exception:
        db.execute("ROLLBACK TO SAVEPOINT migrate_vip_series_selections_id")
        db.execute("RELEASE SAVEPOINT migrate_vip_series_selections_id")
        raise

ensure_column("subscriptions", "status", "TEXT NOT NULL DEFAULT 'active'")
ensure_column("vip_subscription_periods", "order_id", "INTEGER")
for column, declaration in (
    ("published_at", "TEXT"),
    ("source_chat_id", "INTEGER"), ("source_message_id", "INTEGER")
):
    ensure_column("products", column, declaration)
for column, declaration in (
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"), ("retry_at", "TEXT"),
    ("created_at", "TEXT"), ("last_attempt_at", "TEXT"),
    ("resend_count", "INTEGER NOT NULL DEFAULT 0")
):
    ensure_column("vip_deliveries", column, declaration)
db.commit()
db.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_active_end ON subscriptions(status, end_date)")
db.execute("CREATE INDEX IF NOT EXISTS idx_products_active_category ON products(active, category)")
db.execute("CREATE INDEX IF NOT EXISTS idx_vip_deliveries_status ON vip_deliveries(status)")
db.execute("CREATE INDEX IF NOT EXISTS idx_vip_series_progress_series ON vip_series_progress(series_id)")
db.execute("CREATE INDEX IF NOT EXISTS idx_vip_series_period_progress_series ON vip_series_period_progress(series_id)")
db.execute("CREATE INDEX IF NOT EXISTS idx_vip_period_order ON vip_subscription_periods(order_id)")
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA busy_timeout=5000")

# VIP plan prices retain the previously agreed relative ratios. The one-month
# price is the base; changing it recalculates all plans. Other plans remain
# individually editable until the next base-price change.
DEFAULT_VIP_PRICES = {
    1: 450000, 2: 850000, 3: 1200000, 4: 1550000,
    5: 1850000, 6: 2100000, 7: 2400000, 8: 2650000,
    9: 2900000, 10: 3150000, 11: 3400000, 12: 3600000,
}
VIP_BASE_PRICE_INITIAL = 250000
VIP_PRICE_BASELINE = DEFAULT_VIP_PRICES[1]

def calculate_vip_plan_price(base_price, months):
    """Scale the established 12-plan price ratios from the one-month base.

    Round to the nearest 1,000 toman for clean customer-facing prices.
    """
    if months not in DEFAULT_VIP_PRICES:
        raise ValueError("Invalid VIP plan duration")
    raw = int(base_price) * DEFAULT_VIP_PRICES[months] / VIP_PRICE_BASELINE
    return max(1000, int((raw + 500) // 1000) * 1000)

for months, legacy_price in DEFAULT_VIP_PRICES.items():
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (f"vip_{months}", str(legacy_price)))
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (f"vip_enabled_{months}", "1"))

# One-time pricing migration: start from 250,000 toman and scale all 12 plans
# using the established ratios. Do not repeat on later restarts, so individual
# plan edits remain intact. Enabled/disabled flags are never modified here.
base_migration = db.execute("SELECT value FROM settings WHERE key='vip_base_price_migration_v1'").fetchone()
if not base_migration:
    db.execute("INSERT INTO settings(key,value) VALUES('vip_base_price',?) "
               "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (str(VIP_BASE_PRICE_INITIAL),))
    for months in range(1, 13):
        db.execute("UPDATE settings SET value=? WHERE key=?",
                   (str(calculate_vip_plan_price(VIP_BASE_PRICE_INITIAL, months)), f"vip_{months}"))
    db.execute("INSERT INTO settings(key,value) VALUES('vip_base_price_migration_v1','1')")
else:
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('vip_base_price',?)",
               (str(VIP_BASE_PRICE_INITIAL),))
# One-time migration: old releases enabled only 3/6/12-month plans by default.
# Enable all 12 once, then preserve any later admin toggles.
plan_migration = db.execute("SELECT value FROM settings WHERE key='vip_12_plan_migration_v1'").fetchone()
if not plan_migration:
    for months in range(1, 13):
        db.execute("UPDATE settings SET value='1' WHERE key=?", (f"vip_enabled_{months}",))
    db.execute("INSERT INTO settings(key,value) VALUES('vip_12_plan_migration_v1','1')")
# Replace only known legacy defaults; preserve prices previously customized by the administrator.
legacy_defaults = {3: 250000, 6: 450000, 12: 800000}
for months, legacy_value in legacy_defaults.items():
    db.execute("UPDATE settings SET value=? WHERE key=? AND value=?",
               (str(DEFAULT_VIP_PRICES[months]), f"vip_{months}", str(legacy_value)))
for key, value in (("default_series_price", "200000"),
                   ("default_special_series_price", "250000"), ("default_episode_price", "30000"),
                   ("series_episode_base_price", "1500")):
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (key, value))
# Ensure legacy series created without a price receive the configured whole-series price.
series_default_row = db.execute("SELECT value FROM settings WHERE key='default_series_price'").fetchone()
series_default_price = int(series_default_row["value"]) if series_default_row else 200000
db.execute("UPDATE products SET price=? WHERE category='series' AND price<=0", (series_default_price,))
db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_products_channel_message ON products(source_chat_id, source_message_id) WHERE source_chat_id IS NOT NULL AND source_message_id IS NOT NULL")
# Recover interrupted in-flight rows after a process restart. Telegram delivery is at-least-once,
# so a crash after Telegram accepted a message but before SQLite commit can rarely duplicate it.
db.execute("UPDATE vip_deliveries SET status='pending', retry_at=NULL WHERE status='sending'")
db.execute(
    "UPDATE vip_episode_deliveries SET status='sent',sent_at=COALESCE(sent_at,?),error=NULL "
    "WHERE status='sending' AND ("
    "EXISTS(SELECT 1 FROM delivery_attempts a WHERE a.user_id=vip_episode_deliveries.user_id "
    "AND a.product_id=vip_episode_deliveries.episode_id AND a.status IN ('sent','confirmed')) "
    "OR EXISTS(SELECT 1 FROM content_delivery_messages m WHERE m.user_id=vip_episode_deliveries.user_id "
    "AND m.product_id=vip_episode_deliveries.episode_id))",
    (datetime.now(timezone.utc).isoformat(),)
)
db.execute("UPDATE vip_episode_deliveries SET status='unknown',error=COALESCE(error,'نتیجه ارسال هنگام توقف ربات نامشخص است؛ بررسی مدیر لازم است') WHERE status='sending'")
db.commit()

# Start with one pending snapshot after startup. This also covers changes made
# immediately before a previous process stopped, which cannot survive in memory.
_DB_CHANGE_TRACKING.update(
    enabled=True, revision=1, backed_up_revision=0,
    last_change_monotonic=_db_time.monotonic(),
)


def log_admin(admin_id, action, details=""):
    db.execute("INSERT INTO admin_logs(admin_id,action,details,created) VALUES(?,?,?,?)",
               (admin_id, action, details, stamp()))
    db.commit()


def get_series_episode_base_price():
    row = db.execute("SELECT value FROM settings WHERE key='series_episode_base_price'").fetchone()
    try:
        return max(1, int(row["value"])) if row else 1500
    except (TypeError, ValueError):
        return 1500


def series_pricing_rows(auto_only=False):
    """Return all non-deleted series with uploaded episode count and planned fallback."""
    where_mode = " AND s.price_mode='auto'" if auto_only else ""
    return db.execute(
        """SELECT s.id,s.name,s.price,s.price_mode,s.active,
                  COALESCE(ep.episode_count,0) AS actual_episode_count,
                  COALESCE(s.planned_episode_count,0) AS planned_episode_count
           FROM products s
           LEFT JOIN (
               SELECT parent_id,COUNT(*) AS episode_count
               FROM products
               WHERE category='episode' AND active=1 AND deleted_at IS NULL
                 AND file_id IS NOT NULL AND TRIM(file_id)<>''
               GROUP BY parent_id
           ) ep ON ep.parent_id=s.id
           WHERE s.category='series' AND s.deleted_at IS NULL""" + where_mode +
        " ORDER BY s.id DESC"
    ).fetchall()


def series_pricing_count(row):
    actual = int(row["actual_episode_count"] or 0)
    planned = int(row["planned_episode_count"] or 0)
    return actual if actual > 0 else planned


def add_calendar_months(value, months):
    import calendar
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


def now():
    return datetime.now(timezone.utc)


def stamp(value=None):
    return (value or now()).isoformat()


def parse_date(value):
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)

# Monthly selection quota: 3 series per month (1–12 months = 3–36); quota resets independently each period.
def record_vip_subscription_period(user_id, start_date, end_date, months, source="purchase_v2", order_id=None):
    """Create an independent, non-carrying quota ledger for one subscription purchase."""
    months = max(1, min(12, int(months)))
    db.execute(
        "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at,source,order_id) VALUES(?,?,?,?,?,?,?)",
        (int(user_id), stamp(start_date), stamp(end_date), months * 3, stamp(), source, int(order_id) if order_id is not None else None),
    )

# One-time, conservative migration from the legacy 30-days-per-month rule.
# Only adjust active subscriptions with exactly one approved VIP order, no manual
# grant history, and an end date that exactly matches start + (months * 30 days).
# This preserves ambiguous renewals and all other existing database records.
calendar_migration = db.execute(
    "SELECT value FROM settings WHERE key='calendar_month_subscription_migration_v1'"
).fetchone()
if not calendar_migration:
    migrated_subscriptions = 0
    active_rows = db.execute(
        "SELECT user_id, start_date, end_date FROM subscriptions WHERE status='active'"
    ).fetchall()
    for sub_row in active_rows:
        approved_orders = db.execute(
            "SELECT product_id FROM orders WHERE user_id=? AND product_id<0 AND status='approved'",
            (sub_row['user_id'],)
        ).fetchall()
        if len(approved_orders) != 1:
            continue
        manual_grant = db.execute(
            "SELECT 1 FROM admin_logs WHERE action='manual_vip_grant' AND details LIKE ? LIMIT 1",
            (f"user={sub_row['user_id']},%",)
        ).fetchone()
        if manual_grant:
            continue
        months = abs(int(approved_orders[0]['product_id']))
        if months < 1 or months > 12:
            continue
        start_dt = parse_date(sub_row['start_date'])
        current_end = parse_date(sub_row['end_date'])
        legacy_end_date = (start_dt + timedelta(days=30 * months)).date()
        if current_end.date() != legacy_end_date:
            continue
        corrected_end = add_calendar_months(start_dt, months)
        if corrected_end > current_end:
            db.execute(
                "UPDATE subscriptions SET end_date=? WHERE user_id=?",
                (stamp(corrected_end), sub_row['user_id'])
            )
            migrated_subscriptions += 1
    db.execute(
        "INSERT INTO settings(key,value) VALUES('calendar_month_subscription_migration_v1',?)",
        (str(migrated_subscriptions),)
    )
    db.commit()
    if migrated_subscriptions:
        log.info("Migrated %s unambiguous active subscriptions to calendar-month duration", migrated_subscriptions)


# Migrate legacy subscriptions only when a user has no period ledger at all.
# A subscription row may span several purchases; turning its min/max bounds into
# one synthetic period would incorrectly grant VIP during gaps between purchases.
_legacy_subs = db.execute("SELECT user_id,start_date,end_date FROM subscriptions").fetchall()
for _sub in _legacy_subs:
    _user_id = int(_sub["user_id"])
    _period = db.execute(
        "SELECT id FROM vip_subscription_periods WHERE user_id=? "
        "AND start_date<=? AND end_date>? ORDER BY start_date DESC,id DESC LIMIT 1",
        (_user_id, stamp(), stamp()),
    ).fetchone()
    if not _period:
        _period = db.execute(
            "SELECT id FROM vip_subscription_periods WHERE user_id=? ORDER BY start_date DESC,id DESC LIMIT 1",
            (_user_id,),
        ).fetchone()
    _has_any_period = db.execute(
        "SELECT 1 FROM vip_subscription_periods WHERE user_id=? LIMIT 1",
        (_user_id,),
    ).fetchone()
    if not _has_any_period:
        # Rebuild a legacy period only when one approved VIP order and its
        # calendar-month duration unambiguously match the aggregate subscription.
        # Multiple/absent orders, manual grants, or mismatched dates are ambiguous:
        # never turn aggregate min/max dates into entitlement across purchase gaps.
        _approved_vip_orders = db.execute(
            "SELECT id,product_id FROM orders WHERE user_id=? AND product_id<0 AND status='approved' ORDER BY created,id",
            (_user_id,)
        ).fetchall()
        _manual_grant = db.execute(
            "SELECT 1 FROM admin_logs WHERE action='manual_vip_grant' AND details LIKE ? LIMIT 1",
            (f"user={_user_id},%",)
        ).fetchone()
        _reconstructed = False
        if len(_approved_vip_orders) == 1 and not _manual_grant:
            _order = _approved_vip_orders[0]
            _months = abs(int(_order["product_id"]))
            _start, _end = parse_date(_sub["start_date"]), parse_date(_sub["end_date"])
            if 1 <= _months <= 12 and add_calendar_months(_start, _months).date() == _end.date():
                _cur = db.execute(
                    "INSERT INTO vip_subscription_periods(user_id,start_date,end_date,quota_total,created_at,source,order_id) VALUES(?,?,?,?,?,'migration',?)",
                    (_user_id, _sub["start_date"], _sub["end_date"], _months * 3, stamp(), int(_order["id"])),
                )
                _period_id = int(_cur.lastrowid)
                _reconstructed = True
        if not _reconstructed:
            _period_id = None
            db.execute(
                """INSERT INTO vip_migration_review(user_id,reason,detected_at,blocks_access)
                   VALUES(?,?,?,1)
                   ON CONFLICT(user_id) DO UPDATE SET
                     reason=excluded.reason, detected_at=excluded.detected_at,
                     blocks_access=1, resolved_at=NULL, resolved_by=NULL, resolution_note=NULL""",
                (_user_id, "ambiguous_legacy_subscription_history", stamp())
            )
            log.warning("VIP legacy migration requires manual review user=%s approved_vip_orders=%s manual_grant=%s",
                        _user_id, len(_approved_vip_orders), bool(_manual_grant))
    elif _period:
        _period_id = int(_period["id"])
    else:
        # The user has period history but no matching current subscription row.
        # Do not fabricate a new period from the aggregate subscription bounds.
        _period_id = None
    # Legacy selections are mapped individually below using their own
    # selected_at/subscription_end values; do not bulk-assign them to the newest period.
# Attach legacy series-grace records to the exact period containing their start
# timestamp. This makes later receipt deletion able to revoke only that period's
# entitlement instead of leaving an unscoped legacy grace row behind.
for _progress in db.execute(
    "SELECT user_id,series_id,started_at,last_episode_id FROM vip_series_progress"
).fetchall():
    _progress_period = db.execute(
        "SELECT id FROM vip_subscription_periods WHERE user_id=? "
        "AND start_date<=? AND end_date>? ORDER BY start_date DESC,id DESC LIMIT 1",
        (int(_progress["user_id"]), _progress["started_at"], _progress["started_at"])
    ).fetchone()
    if _progress_period:
        db.execute(
            """INSERT OR IGNORE INTO vip_series_period_progress(
                   user_id,series_id,period_id,started_at,last_episode_id
               ) VALUES(?,?,?,?,?)""",
            (int(_progress["user_id"]), int(_progress["series_id"]),
             int(_progress_period["id"]), _progress["started_at"], _progress["last_episode_id"])
        )
        db.execute(
            "DELETE FROM vip_series_progress WHERE user_id=? AND series_id=? AND started_at=?",
            (int(_progress["user_id"]), int(_progress["series_id"]), _progress["started_at"])
        )

for _sel in db.execute(
    "SELECT id,user_id,series_id,period_id,selected_at,subscription_end FROM vip_series_selections"
).fetchall():
    _period_id = int(_sel["period_id"] or 0)
    if not _period_id:
        # Prefer the exact historical subscription end stored with the choice,
        # then fall back to the period containing the selection timestamp.
        _legacy_period = db.execute(
            "SELECT id FROM vip_subscription_periods WHERE user_id=? AND end_date=? "
            "ORDER BY start_date DESC,id DESC LIMIT 1",
            (int(_sel["user_id"]), _sel["subscription_end"])
        ).fetchone()
        if not _legacy_period:
            _legacy_period = db.execute(
                "SELECT id FROM vip_subscription_periods WHERE user_id=? "
                "AND start_date<=? AND end_date>? ORDER BY start_date DESC,id DESC LIMIT 1",
                (int(_sel["user_id"]), _sel["selected_at"], _sel["selected_at"])
            ).fetchone()
        if _legacy_period:
            _period_id = int(_legacy_period["id"])
            db.execute("UPDATE vip_series_selections SET period_id=? WHERE id=?",
                       (_period_id, int(_sel["id"])))
    if _period_id:
        db.execute("INSERT OR IGNORE INTO vip_period_selections(period_id,user_id,series_id,selected_at) VALUES(?,?,?,?)",
                   (_period_id, int(_sel["user_id"]), int(_sel["series_id"]), _sel["selected_at"]))
    else:
        # Preserve unmatched legacy choices without assigning them to an arbitrary period.
        db.execute(
            """INSERT INTO vip_migration_review(user_id,reason,detected_at,blocks_access)
               VALUES(?,?,?,0)
               ON CONFLICT(user_id) DO NOTHING""",
            (int(_sel["user_id"]), "unmatched_legacy_series_selection", stamp())
        )
db.commit()


def admin_role_for(user_id):
    """There is exactly one administrator: the configured bot owner."""
    try:
        return "owner" if int(user_id) == int(ADMIN_ID) else None
    except (TypeError, ValueError):
        return None


def is_admin(user_id):
    """Only the configured primary owner may enter or execute admin operations."""
    try:
        return int(user_id) == int(ADMIN_ID)
    except (TypeError, ValueError):
        return False


def admin_can_callback(user_id, action):
    """All administrative callbacks are exclusive to the configured owner."""
    try:
        return int(user_id) == int(ADMIN_ID)
    except (TypeError, ValueError):
        return False


def admin_can_text_state(user_id, state):
    """All administrative text-input flows are exclusive to the configured owner."""
    try:
        return int(user_id) == int(ADMIN_ID)
    except (TypeError, ValueError):
        return False


def clear_transient_flow_state(context, preserve_keys=()):
    """Clear an unfinished form without destroying navigation or preserved selections."""
    transient_keys = (
        "admin_state", "new_kind", "new_product_name", "bulk_category",
        "price_selection", "price_category", "pending_price_ids",
        "pending_price_value", "pending_series_episode_base_price", "selected_series_price_id", "selected_series_price_name",
        "pending_series_price_id", "pending_series_price_value", "manual_user_id", "vip_months",
        "parent_series", "pending_parent_series", "pending_file_product", "pending_episode_number",
        "archive_product_id", "archive_edit_episode_id", "price_months", "waiting_receipt", "customer_lookup_query",
        "episode_batch_collect", "episode_batch_state", "episode_batch_edit_index", "episode_batch_edit_name_index", "vip_migration_form",
        "pending_single_episode", "new_series_episode_count", "series_flow_chat_id", "series_flow_message_id",
        "ind_upload_parent_id", "ind_upload_selected", "ind_upload_count_parent",
        "ind_upload_count_selected", "ind_upload_session_id",
    )
    preserved = set(preserve_keys or ())
    for key in transient_keys:
        if key not in preserved:
            context.user_data.pop(key, None)


async def update_series_flow_prompt(update, context, text_value, reply_markup=None):
    """Edit the current series-creation prompt; fall back to a fresh message only if needed."""
    chat_id = context.user_data.get("series_flow_chat_id")
    message_id = context.user_data.get("series_flow_message_id")
    if chat_id and message_id:
        try:
            await context.bot.edit_message_text(chat_id=chat_id, message_id=message_id,
                                                text=clean_user_message_text(text_value), reply_markup=reply_markup)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
    target = getattr(update, "effective_message", None) or getattr(update, "message", None)
    if target:
        sent = await target.reply_text(clean_user_message_text(text_value), reply_markup=reply_markup)
        context.user_data["series_flow_chat_id"] = sent.chat_id
        context.user_data["series_flow_message_id"] = sent.message_id


def clean_user_message_text(value):
    """Keep Telegram message bodies concise while preserving useful Persian text and punctuation."""
    text = str(value or "")
    # Remove pictographs and decorative symbols, but preserve ordinary arrows,
    # mathematical signs, Persian punctuation, and meaningful text.
    text = re.sub(
        r"[\U0001F000-\U0001FAFF\u2600-\u26FF\u2700-\u27BF\uFE0F\u20E3\u200D]",
        "",
        text,
    )
    # Strip decorative separators only at line starts; normalize real whitespace.
    text = re.sub(r"^[ \t|=*_~—–·•]+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()

def money(value):
    return f"{int(value):,} تومان"


import html as _html_lib

_CARD_RULE = "─" * 14


def _esc(value):
    """Escape dynamic text (names, usernames) before placing it in a Telegram HTML message."""
    return _html_lib.escape(str(value if value is not None else ""), quote=False)


def card_message(title, rows=(), note=None):
    """Consistent customer-facing card: bold title, thin rule, label/value rows, optional note.

    Presentation only. Every dynamic value is HTML-escaped; send with parse_mode="HTML".
    """
    parts = [f"<b>{_esc(title)}</b>", _CARD_RULE]
    for label, value in rows:
        parts.append(f"{_esc(label)}: <b>{_esc(value)}</b>")
    if note:
        parts += ["", f"<i>{_esc(note)}</i>"]
    return "\n".join(parts)


def main_keyboard(admin=False):
    """Render the customer menu unchanged; the owner gets catalogue-only access here."""
    if admin:
        rows = [
            [InlineKeyboardButton("👁 مشاهده سریال‌ها", callback_data="view_series")],
        ]
    else:
        rows = [
            [InlineKeyboardButton("🛒 خرید تکی سریال", callback_data="series"),
             InlineKeyboardButton("👁 مشاهده سریال‌ها", callback_data="view_series")],
            [InlineKeyboardButton("💎 خرید اشتراک VIP", callback_data="vip"),
             InlineKeyboardButton("🔢 انتخاب سریال‌های VIP", callback_data="vip_catalog")],
            [InlineKeyboardButton("📦 سفارش‌های من", callback_data="history"),
             InlineKeyboardButton("📅 وضعیت اشتراک", callback_data="my_subscription")],
        ]
    # Navigation lives in the persistent bottom keyboard, not inside page content.
    return InlineKeyboardMarkup(rows)

def home_menu_button_rows(admin=False):
    """Show purchase/history destinations only to customers, never to the owner."""
    if admin:
        return [
            [InlineKeyboardButton("👁 مشاهده سریال‌ها", callback_data="view_series")],
            [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
        ]
    # The six destinations already live in the user panel and bottom keyboard;
    # repeating them under every page only added clutter.
    return [[InlineKeyboardButton("👤 پنل اصلی کاربران", callback_data="user_panel")]]


def persistent_home_keyboard(admin=False):
    """The root contains only the two distinct panels: users and the owner admin."""
    rows = [[KeyboardButton("👤 پنل اصلی کاربران")]]
    if admin:
        rows.append([KeyboardButton("⚙️ پنل مدیریت")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True,
                               one_time_keyboard=False,
                               input_field_placeholder="یک پنل را انتخاب کنید...")


def persistent_main_keyboard(admin=False):
    """Customer menu; the owner sees only the free series catalogue, not purchase flows."""
    if admin:
        rows = [
            [KeyboardButton("👁 مشاهده سریال‌ها")],
        ]
    else:
        rows = [
            [KeyboardButton("🛒 خرید تکی سریال"), KeyboardButton("👁 مشاهده سریال‌ها")],
            [KeyboardButton("💎 خرید اشتراک VIP"), KeyboardButton("🔢 انتخاب سریال‌های VIP")],
            [KeyboardButton("📦 سفارش‌های من"), KeyboardButton("📅 وضعیت اشتراک من")],
        ]
    footer = [KeyboardButton("🏠 منوی اصلی")]
    if admin:
        footer.append(KeyboardButton("⚙️ پنل مدیریت"))
    footer.append(KeyboardButton("🔙 بازگشت"))
    rows.append(footer)
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True,
                               one_time_keyboard=False,
                               input_field_placeholder="یک بخش را انتخاب کنید...")
def persistent_back_only_keyboard(admin=True):
    """Keep the common bottom navigation visible during text-input flows."""
    footer = [KeyboardButton("🏠 منوی اصلی")]
    if admin:
        footer.append(KeyboardButton("⚙️ پنل مدیریت"))
    footer.append(KeyboardButton("🔙 بازگشت"))
    return ReplyKeyboardMarkup(
        [footer], resize_keyboard=True, is_persistent=True,
        one_time_keyboard=False,
        input_field_placeholder="از دکمه‌های پایین برای جابه‌جایی استفاده کنید...",
    )
def persistent_admin_keyboard(section="admin"):
    """Admin section controls with the shared three-button footer on one row."""
    if section == "content":
        rows = [
            [KeyboardButton("🗃 آرشیو سریال‌ها"), KeyboardButton("🗂 مدیریت سریال‌ها")],
            [KeyboardButton("🗑 حذف محتوا")],
        ]
    else:
        rows = [
            [KeyboardButton("👥 مشتریان"), KeyboardButton("💰 امور مالی")],
            [KeyboardButton("🎬 آرشیو سریال‌ها"), KeyboardButton("📨 کنترل ارسال")],
            [KeyboardButton("🧾 پیگیری درخواست خریداران")],
            [KeyboardButton("📊 گزارش‌ها")],
        ]
    rows.append([
        KeyboardButton("🏠 منوی اصلی"),
        KeyboardButton("⚙️ پنل مدیریت"),
        KeyboardButton("🔙 بازگشت"),
    ])
    rows = _dedupe_navigation_rows(rows)
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True,
                               one_time_keyboard=False,
                               input_field_placeholder="گزینه مدیریتی را انتخاب کنید...")
def archive_reply_keyboard(rows):
    """Archive controls followed by the same single-row bottom navigation."""
    keyboard = [
        [KeyboardButton(label if len(str(label)) <= 64 else str(label)[:63] + "…")
         for label in row]
        for row in rows if row
    ]
    keyboard.append([
        KeyboardButton("🏠 منوی اصلی"),
        KeyboardButton("⚙️ پنل مدیریت"),
        KeyboardButton("🔙 بازگشت"),
    ])
    keyboard = _dedupe_navigation_rows(keyboard)
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True,
                               one_time_keyboard=False,
                               input_field_placeholder="مورد آرشیو را انتخاب کنید...")
def archive_action_from_text(text):
    """Resolve archive reply-keyboard labels, tolerating Telegram Unicode variants."""
    import re
    value = str(text or "").strip()
    # Telegram clients may preserve invisible direction/format characters in
    # copied or tapped keyboard labels. Remove them before matching.
    value = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", value)
    value = re.sub(r"\s+", " ", value).strip()
    static = {
        "🗃 آرشیو سریال‌ها": "archive_series",
        "📺 فهرست سریال‌های آرشیو": "archive_series",
        "🎬 ساخت تیزر تبلیغاتی": "teaser_series",
        "🔎 جست‌وجوی آرشیو": "archive_search",
        "🔙 آرشیو مدیریت": "archive_admin",
    }
    normalized_static = {
        re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]", "", key): route
        for key, route in static.items()
    }
    if value in normalized_static:
        return normalized_static[value]

    # Match the ID independently from the display name/status. The old parser
    # required an exact prefix and could miss labels altered by client spacing.
    match = re.match(r"^(?:📺|🎞)\s*#\s*(\d+)(?:\s*[|｜].*)?$", value)
    if match:
        return "archive_open_" + match.group(1)

    patterns = (
        (r"^▶️\s*مشاهده فایل\s*#\s*(\d+)", "archive_preview_"),
        (r"^✏️\s*تغییر نام\s*#\s*(\d+)", "archive_editname_"),
        (r"^🔢\s*(?:تغییر شماره قسمت|اصلاح شماره)\s*#\s*(\d+)", "archive_editnumber_"),
        (r"^💰\s*تغییر قیمت\s*#\s*(\d+)", "archive_editprice_"),
        (r"^🔄\s*جایگزینی فایل\s*#\s*(\d+)", "archive_replace_"),
        (r"^⛔\s*غیرفعال‌سازی\s*#\s*(\d+)", "deactivate_"),
        (r"^✅\s*فعال‌سازی\s*#\s*(\d+)", "activate_"),
        (r"^🗑\s*حذف کامل\s*#\s*(\d+)", "delete_"),

    )
    for pattern, action_prefix in patterns:
        match = re.match(pattern, value)
        if match:
            return action_prefix + match.group(1)
    return None


async def persistent_menu_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Route taps on the bottom keyboard to the existing callback actions."""
    if update.effective_user:
        _BOTTOM_NAV_ADMIN.set(is_admin(update.effective_user.id))
    text = (update.message.text or "").strip()
    main_routes = {
        "🔙 بازگشت": "back",
        "👤 پنل اصلی کاربران": "user_panel",
        "📺 سریال‌ها": "series", "🛒 خرید تکی سریال": "series",
        "👁 مشاهده سریال‌ها": "view_series",
        "👑 اشتراک VIP": "vip", "💎 خرید اشتراک VIP": "vip",
        "🔢 انتخاب سریال‌های VIP": "vip_catalog",
        "📦 سفارش‌های من": "history", "🧾 گزارش خرید تکی سریال": "history",
        "🧾 سوابق خرید": "history", "📅 اشتراک من": "my_subscription",
        "📅 وضعیت اشتراک من": "my_subscription",
        "💎 گزارش اشتراک VIP": "vip_history", "🏠 منوی اصلی": "home",
        "⚙️ پنل مدیریت": "admin",
    }
    admin_routes = {
        "👥 مشتریان": "admin_sec_customers",
        "🧾 پیگیری درخواست خریداران": "admin_sec_buyer_requests",
        "💰 امور مالی": "admin_sec_finance",
        "🎬 آرشیو سریال‌ها": "admin_sec_series",
        "📨 کنترل ارسال": "admin_sec_delivery",
        "📊 گزارش‌ها": "admin_sec_reports",
        "🗂 مدیریت سریال‌ها": "manage_products",
        "🗑 حذف محتوا": "manage_delete",
        "👥 مدیریت مشتریان": "admin_sec_customers",
        "👥 ۱. مشتریان": "admin_sec_customers",
        "🛒 ۲. خریداران": "admin_sec_customers",
        "💰 امور مالی و فروش": "admin_sec_finance",
        "💰 ۳. امور مالی و فروش": "admin_sec_finance",
        "🎬 مدیریت سریال و قسمت‌ها": "admin_sec_series",
        "🎬 ۴. مدیریت سریال و قسمت‌ها": "admin_sec_series",
        "📨 کنترل ارسال": "admin_sec_delivery",
        "📨 ۵. کنترل ارسال و رسیدها": "admin_sec_delivery",
        "📊 گزارش‌های مدیریتی": "admin_sec_reports",
        "📊 ۶. گزارش‌های مدیریتی": "admin_sec_reports",
        "🔙 پنل مدیریت": "admin", "🗃 آرشیو سریال‌ها": "archive_series", "🗂 مدیریت محتوا": "manage_products",
        "🔢 تغییر شماره قسمت": "episode_renumber_menu",
        "🗂 فهرست و مدیریت سریال‌ها": "manage_products",
        "🗂 محتوای فعال": "manage_products", "📦 محتوای غیرفعال": "manage_products",
        "🗑 حذف کامل محتوا": "manage_delete",
        "➕ افزودن سریال": "add_series",
        "➕ افزودن قسمت": "add_episode", "💰 مدیریت قیمت محتوا": "product_prices", "💰 مدیریت قیمت سریال‌ها": "product_prices",
        "👑 قیمت پلن‌های VIP": "prices", "👑 مدیریت اشتراک‌ها": "manage_subscriptions",
        "➕ تمدید دستی VIP": "manualsub", "📋 سفارش‌های در انتظار": "orders",
        "🧩 بررسی اشتراک‌های قدیمی": "vip_migration_review", "🧾 آرشیو رسیدها": "receipt_archive", "🔎 جست‌وجو و پرونده مشتری": "customer_lookup", "📊 گزارش فروش": "reports",
        "📈 داشبورد مدیریتی": "dashboard", "⚠️ ارسال‌های ناموفق": "failed_deliveries",
        "📚 گزارش سریال‌ها": "catalog_report",
    }
    action = archive_action_from_text(text)
    # Compatibility with older persistent archive keyboards: some deployed
    # versions displayed series titles as plain-text buttons ("📺 <title>").
    # Resolve that title to the actual series row before generic admin_text can
    # consume it as an answer to a stale prompt. Accept only a unique prefix.
    if action is None and text.startswith("📺 "):
        title = text[2:].strip()
        title = re.sub(r"\s*[|｜]\s*(?:فعال|غیرفعال)\s*$", "", title).strip()
        title = re.sub(r"(?:\.\.\.|…)+$", "", title).strip()
        candidates = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND deleted_at IS NULL ORDER BY id DESC"
        ).fetchall()
        normalized_title = " ".join(title.split())
        matches = [r for r in candidates
                   if " ".join(str(r["name"] or "").split()).startswith(normalized_title)]
        if len(matches) == 1:
            action = f"archive_open_{int(matches[0]['id'])}"
        elif len(matches) > 1:
            await update.message.reply_text(
                "⚠️ نام دکمه با بیش از یک سریال مطابقت دارد. از فهرست تازه آرشیو، سریال را انتخاب کنید."
            )
            return
    if action is None and text == "📚 گزارش سریال‌ها":
        action = "catalog_report"
    if action is None:
        action = _BOTTOM_ACTIONS.get(text)
    # Robustly recognize the Series destination even if Telegram/Android
    # changes Persian spacing, Arabic/Persian letter forms, or invisible marks.
    if action is None:
        normalized_menu_text = text.replace("\u200b", "").replace("\u2063", "")
        normalized_menu_text = normalized_menu_text.replace("ي", "ی").replace("ك", "ک")
        normalized_menu_text = re.sub(r"[\uFE0E\uFE0F]", "", normalized_menu_text)
        normalized_menu_text = re.sub(r"\s+", " ", normalized_menu_text).strip()
        normalized_menu_text = normalized_menu_text.replace(" ", "")
        if normalized_menu_text in ("📺سریالها", "سریالها", "📺سریال‌هایمن", "سریال‌هایمن"):
            action = "series"
    if action is None and ("\u2063" in text or "\u200b" in text):
        saved_action = db.execute("SELECT action FROM bottom_keyboard_actions WHERE key_text=?", (text,)).fetchone()
        action = saved_action["action"] if saved_action else None
    action = action or ("back" if text == "🔙 بازگشت" else None) or main_routes.get(text) or admin_routes.get(text)
    # DVB-007: the persistent reply-keyboard "سریال‌ها" shortcut is shared by
    # customers and administrators. Resolve it here as well as in callbacks;
    # otherwise older/reply keyboards can still send an administrator into
    # the customer catalog and expose the purchase-price screen.
    if action == "series" and is_admin(update.effective_user.id):
        action = "archive_series"
    if action is None:
        # Telegram/Android can alter RTL marks, variation selectors, ZWNJ,
        # whitespace, and the visual order of emoji. Match the actual words.
        def _route_key(value):
            value = str(value or "")
            value = value.replace("ي", "ی").replace("ك", "ک")
            value = value.replace("ۀ", "ه").replace("ة", "ه")
            return "".join(
                ch for ch in value
                if unicodedata.category(ch)[0] in ("L", "N")
            ).casefold()

        normalized_routes = {_route_key(k): v for k, v in {**main_routes, **admin_routes}.items()}
        action = normalized_routes.get(_route_key(text))
        if action is None:
            action = {
                "سریالها": "series",
                "اشتراکvip": "vip",
                "اشتراکمن": "my_subscription",
                "سوابقخرید": "history",
                "پنلمدیریت": "admin",
                "بازگشت": "back",
                "منویاصلی": "home",
            }.get(_route_key(text))
    # Context-aware Back from an archive rename prompt: return to the selected
    # series archive page (status + episode management), not generic Admin.
    # If the renamed item is an episode, resolve its parent series.
    if action == "back" and context.user_data.get("admin_state") == "archive_edit_name":
        editing_id = int(context.user_data.get("archive_product_id", 0) or 0)
        editing_row = db.execute(
            "SELECT id,category,parent_id FROM products WHERE id=? AND deleted_at IS NULL",
            (editing_id,),
        ).fetchone()
        if editing_row:
            return_series_id = (int(editing_row["parent_id"])
                                if editing_row["category"] == "episode" and editing_row["parent_id"]
                                else int(editing_row["id"]))
            history_stack = context.user_data.setdefault("nav_history", [])
            expected_parent = f"archive_open_{return_series_id}"
            if not history_stack or history_stack[-1] != expected_parent:
                # After a restart there may be no usable history entry. Open
                # the selected series as the current page without pushing the
                # rename prompt back onto the stack.
                action = expected_parent
                context.user_data["current_page"] = expected_parent
            # When history is intact, leave action="back" so the common
            # navigation handler pops the real parent exactly once.

    if not action:
        # This handler now receives all ordinary text messages so menu labels
        # cannot fall through to a stale/unfinished admin prompt. Non-menu text
        # must still reach the original admin input state machine.
        await admin_text(update, context)
        return
    if is_admin(update.effective_user.id) and not admin_can_callback(update.effective_user.id, action):
        await update.message.reply_text("⛔ سطح دسترسی شما اجازه ورود به این بخش را نمی‌دهد.")
        return
    # A navigation tap must never be consumed as the answer to an unfinished
    # price/name/ID prompt. Preserve nav_history/current_page/bottom_menu.
    if action in ("back", "home", "admin", "user_panel", "series", "vip", "my_subscription",
                  "history", "archive_series", "archive_admin", "archive_search", "manage_products",
                  "manage_inactive", "manage_delete", "manage_subscriptions",
                  "add_series", "add_episode", "manualsub", "prices", "product_prices",
                  "reports", "customers", "customer_lookup", "orders", "receipt_archive", "dashboard", "catalog_report", "failed_deliveries"):
        preserve = ()
        if action == "back" and context.user_data.get("current_page") == "finish_price_selection":
            # Back from price entry/confirmation returns to multi-select with prior choices intact.
            preserve = ("price_selection", "price_category")
        clear_transient_flow_state(context, preserve_keys=preserve)
    if action == "admin" and not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی به پنل مدیریت ندارید.")
        return
    if action in admin_routes.values() and action != "home" and not is_admin(update.effective_user.id):
        await update.message.reply_text("⛔ دسترسی به این بخش ندارید.")
        return
    if action == "home":
        _clear_user_data_preserving_menu(context)
        context.user_data["bottom_menu"] = "main"
        context.user_data["nav_history"] = []
        context.user_data["current_page"] = "home"
        context.user_data["nav_keyboard"] = "home"
        if is_admin(update.effective_user.id):
            await _render_menu_message(context, update.effective_chat.id, "💎 منوی اصلی:",
                                        reply_markup=persistent_home_keyboard(True),
                                        _fallback_message=update.message)
        else:
            context.user_data["nav_keyboard"] = "page"
            await _render_menu_message(context, update.effective_chat.id,
                                        "💎 منوی اصلی؛ یکی از بخش‌ها را انتخاب کنید.",
                                        reply_markup=persistent_main_keyboard(False),
                                        _fallback_message=update.message)
        return
    # The Admin panel is a navigation root: its own Back button must always
    # return to the customer Home menu. Do this explicitly instead of relying
    # on a possibly stale navigation stack (for example after a bot restart or
    # an older keyboard message). Back from Admin child pages still follows
    # the normal history path and returns to the Admin panel.
    if action == "back" and is_admin(update.effective_user.id):
        current_page = context.user_data.get("current_page")
        if current_page == "admin":
            _clear_user_data_preserving_menu(context)
            context.user_data["bottom_menu"] = "main"
            context.user_data["nav_history"] = []
            context.user_data["current_page"] = "home"
            context.user_data["nav_keyboard"] = "home"
            await _render_menu_message(
                context, update.effective_chat.id, "💎 منوی اصلی:",
                reply_markup=persistent_home_keyboard(True),
                _fallback_message=update.message,
            )
            return

    # All other destinations, including Back from Admin child pages, use the
    # common callback/navigation-history path. Log failures and show a visible
    # error instead of leaving a menu tap apparently unanswered.
    log.info("MENU_TAP user_id=%s action=%s text=%r", update.effective_user.id, action, text)
    try:
        await dispatch_bottom_action(update, context, action)
    except Exception:
        log.exception("MENU_ROUTE_FAILED user_id=%s action=%s text=%r",
                      update.effective_user.id, action, text)
        await update.message.reply_text(
            "⚠️ هنگام باز کردن این بخش خطایی رخ داد. خطا ثبت شد؛ لطفاً دوباره تلاش کنید."
        )


async def dispatch_bottom_action(update, context, action):
    """Reuse callback routing while rendering text-menu destinations in one bot message."""
    from types import SimpleNamespace
    menu_message = _MenuMessageProxy(update.message, context)

    async def edit_menu_text(*args, **kwargs):
        text = kwargs.pop("text", args[0] if args else "")
        remaining = args[1:] if args else ()
        return await _render_menu_message(
            context, update.effective_chat.id, text, *remaining,
            _fallback_message=update.message, **kwargs
        )

    fake_query = SimpleNamespace(
        answer=lambda *args, **kwargs: asyncio.sleep(0),
        from_user=update.effective_user,
        data=action,
        message=menu_message,
        edit_message_text=edit_menu_text,
    )
    fake_update = SimpleNamespace(callback_query=fake_query, effective_user=update.effective_user,
                                  effective_chat=update.effective_chat, message=update.message)
    await callbacks(fake_update, context)


def admin_keyboard():
    """Admin home; each operational area has its own section."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("👥 مشتریان", callback_data="admin_sec_customers"),
         InlineKeyboardButton("💰 امور مالی", callback_data="admin_sec_finance")],
        [InlineKeyboardButton("🎬 سریال‌ها و قسمت‌ها", callback_data="admin_sec_series"),
         InlineKeyboardButton("📨 کنترل ارسال", callback_data="admin_sec_delivery")],
        [InlineKeyboardButton("🧾 پیگیری درخواست خریداران", callback_data="admin_sec_buyer_requests")],
        [InlineKeyboardButton("📊 گزارش‌ها", callback_data="admin_sec_reports"),
         InlineKeyboardButton("⚙️ تنظیمات", callback_data="admin_sec_settings")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    _BOTTOM_NAV_ADMIN.set(is_admin(user.id))
    db.execute(
        """INSERT INTO users(id,username,created,first_name,last_name) VALUES(?,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET username=excluded.username,
        first_name=excluded.first_name,last_name=excluded.last_name""",
        (user.id, user.username, stamp(), user.first_name, user.last_name)
    )
    db.commit()
    previous_menu_chat_id = context.user_data.get("menu_message_chat_id")
    previous_menu_message_id = context.user_data.get("menu_message_id")
    context.user_data.clear()
    if previous_menu_chat_id is not None and previous_menu_message_id is not None:
        context.user_data["menu_message_chat_id"] = previous_menu_chat_id
        context.user_data["menu_message_id"] = previous_menu_message_id
    context.user_data["bottom_menu"] = "main"
    context.user_data["current_page"] = "home"
    context.user_data["nav_history"] = []
    context.user_data["nav_keyboard"] = "home"
    if is_admin(user.id):
        welcome_markup = persistent_home_keyboard(True)
        welcome_note = "یکی از پنل‌ها را انتخاب کنید"
    else:
        # Customers get the six purchase/status buttons immediately.
        welcome_markup = persistent_main_keyboard(False)
        welcome_note = "برای شروع، یکی از بخش‌ها را از دکمه‌های پایین انتخاب کنید"
        context.user_data["nav_keyboard"] = "page"
    await _render_menu_message(
        context, update.effective_chat.id,
        card_message("💎 به مرکز خرید DIAMONDAI26 خوش آمدید", note=welcome_note),
        parse_mode="HTML",
        reply_markup=welcome_markup,
        _fallback_message=update.message,
    )
    if context.args and context.args[0].startswith("dl_"):
        await open_secure_access(update, context, context.args[0][3:])


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Short, static purchase guide for customers (no database access)."""
    await update.message.reply_text(
        f"<b>راهنمای خرید</b>\n{_CARD_RULE}\n"
        "1) سریال یا اشتراک VIP را از پنل اصلی انتخاب کنید.\n"
        "2) مبلغ را کارت‌به‌کارت واریز کنید.\n"
        "3) عکس رسید را همین‌جا برای ربات بفرستید.\n"
        "4) بعد از تأیید، قسمت‌ها برای شما ارسال می‌شود.\n\n"
        "<i>برای بازگشت به منو دستور /menu را بفرستید.</i>",
        parse_mode="HTML",
    )


async def show_catalog(query, category, parent_id=None, page=0):
    if category == "view_series":
        rows = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND active=1 "
            "AND (deleted_at IS NULL OR deleted_at='') ORDER BY name COLLATE NOCASE"
        ).fetchall()
        title = "👁 مشاهده سریال‌ها\n\nبرای مشاهده قسمت‌ها، نام سریال را انتخاب کنید:"
        series_buttons = [
            InlineKeyboardButton(str(row["name"]), callback_data=f"viewseries_{int(row['id'])}")
            for row in rows
        ]
        buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]
        if is_admin(query.from_user.id):
            buttons.insert(0, [InlineKeyboardButton("🔎 جستجوی سریال", callback_data="view_series_search")])
        if not rows:
            title = "👁 مشاهده سریال‌ها\n\nفعلاً سریالی در آرشیو ثبت نشده است."
        buttons.append([InlineKeyboardButton("↩️ بازگشت به پنل کاربران", callback_data="user_panel")])
        await query.edit_message_text(title, reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return
    elif category == "view_episode":
        uid = int(query.from_user.id)
        parent = db.execute(
            "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (int(parent_id or 0),)
        ).fetchone()
        if not parent or (not is_admin(uid) and not (has_purchase_access(uid, parent) or has_vip_access(uid, parent))):
            await query.edit_message_text(
                "برای مشاهده قسمت‌های این سریال، ابتدا باید دسترسی خرید تکی یا VIP داشته باشید.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🛒 خرید تکی سریال", callback_data=f"product_{int(parent_id or 0)}")],
                    [InlineKeyboardButton("↩️ بازگشت به فهرست سریال‌ها", callback_data="view_series")],
                ])
            )
            return
        page_size = 48
        all_rows = db.execute(
            "SELECT * FROM products WHERE category='episode' AND parent_id=? "
            "AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL",
            (int(parent_id),)
        ).fetchall()
        all_rows = sorted(all_rows, key=_episode_sort_key)
        total = len(all_rows)
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page or 0), pages - 1))
        rows = all_rows[page * page_size:(page + 1) * page_size]
        title = f"قسمت‌های {parent['name']}\nصفحه {page + 1} از {pages}"
        # Episode numbers are the only content actions in this read-only menu.
        # product_<id> routes an entitled customer straight to the stored media
        # sender; it does not replace this catalogue message.
        buttons = [[InlineKeyboardButton(str(_episode_display_number(row)), callback_data=f"product_{int(row['id'])}")
                    for row in rows[i:i + 4]] for i in range(0, len(rows), 4)]
        if not rows:
            title += "\nهنوز قسمتی برای این سریال ثبت نشده است."
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"view_episode_page_{int(parent_id)}_{page-1}"))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"view_episode_page_{int(parent_id)}_{page+1}"))
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton("↩️ بازگشت به فهرست سریال‌ها", callback_data="view_series")])
        await query.edit_message_text(title, reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return
    elif category == "series":
        rows = db.execute(
            "SELECT * FROM products WHERE category='series' AND active=1 "
            "AND (deleted_at IS NULL OR deleted_at='') ORDER BY id DESC"
        ).fetchall()
        title = "📺 فهرست سریال‌ها"
        series_buttons = [
            InlineKeyboardButton(("🏁 " if series_is_completed(row["id"]) else "📺 ") + row["name"],
                                 callback_data=f"product_{row['id']}")
            for row in rows
        ]
        buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]
        if not rows:
            title += "\nمحتوایی ثبت نشده است."
        buttons.extend(home_menu_button_rows(is_admin(query.from_user.id)))
        markup = InlineKeyboardMarkup(buttons, navigation=True)
    elif category == "episode":
        # Never expose an episode catalogue until the caller has a valid entitlement.
        uid = int(query.from_user.id)
        parent = db.execute(
            "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (int(parent_id or 0),)
        ).fetchone()
        if not parent or not (has_purchase_access(uid, parent) or has_vip_access(uid, parent)):
            await query.answer("برای دیدن قسمت‌ها دسترسی معتبر لازم است.", show_alert=True)
            return
        # A compact 4-column grid avoids Telegram's per-row button limit and
        # paginates large catalogs without dropping episode numbers.
        page_size = 48
        total_row = db.execute(
            "SELECT COUNT(*) AS n FROM products WHERE category='episode' AND parent_id=? "
            "AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL",
            (parent_id,)
        ).fetchone()
        total = int(total_row["n"] or 0)
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(0, min(int(page or 0), pages - 1))
        all_rows = db.execute(
            "SELECT * FROM products WHERE category='episode' AND parent_id=? "
            "AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL",
            (parent_id,)
        ).fetchall()
        all_rows = sorted(all_rows, key=_episode_sort_key)
        rows = all_rows[page * page_size:(page + 1) * page_size]
        parent = db.execute("SELECT name FROM products WHERE id=?", (parent_id,)).fetchone()
        series_name = parent["name"] if parent else "قسمت‌ها"
        title = f"قسمت‌های {series_name}\nصفحه {page + 1} از {pages} | مجموع: {total} قسمت"
        episode_buttons = [
            InlineKeyboardButton(str(_episode_display_number(row)), callback_data=f"product_{row['id']}")
            for row in rows
        ]
        buttons = [episode_buttons[i:i + 4] for i in range(0, len(episode_buttons), 4)]
        if not rows:
            title += "\nقسمت فعالی برای نمایش وجود ندارد."
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"episode_page_{parent_id}_{page-1}"))
        if page + 1 < pages:
            navigation.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"episode_page_{parent_id}_{page+1}"))
        if navigation:
            buttons.append(navigation)
        buttons.append([InlineKeyboardButton("🔙 بازگشت به سریال‌ها", callback_data="series")])
        markup = TelegramInlineKeyboardMarkup(buttons)
    else:
        return

    await query.edit_message_text(title, reply_markup=markup)


async def deliver_media(bot, chat_id, product, caption, reply_markup=None):
    """Send the Telegram-hosted media with content protection enabled."""
    common = {"chat_id": chat_id, "caption": caption, "protect_content": int(chat_id) != int(ADMIN_ID)}
    if reply_markup is not None:
        common["reply_markup"] = reply_markup
    if product["file_type"] == "document":
        return await bot.send_document(document=product["file_id"], **common)
    return await bot.send_video(video=product["file_id"], **common)


async def send_stored_media(bot, user_id, product, caption=None, reply_markup=None):
    """Send stored Telegram media with protection and optional delivery controls."""
    if not product or not product["file_id"]:
        raise RuntimeError("فایل این محتوا در ربات موجود نیست یا حذف شده است.")
    return await deliver_media(bot, user_id, product, caption or product["name"], reply_markup=reply_markup)




def create_delivery_round(user_id, series_id, access_type, episode_ids):
    """Persist one customer-visible delivery round before sending its first file."""
    ids = [int(value) for value in episode_ids]
    if not ids:
        raise ValueError("delivery round requires at least one episode")
    cur = db.execute(
        """INSERT INTO delivery_rounds
           (user_id,series_id,access_type,status,expected_count,created_at)
           VALUES(?,?,?,'sending',?,?)""",
        (int(user_id), int(series_id), str(access_type), len(ids), stamp())
    )
    round_id = int(cur.lastrowid)
    db.executemany(
        "INSERT INTO delivery_round_episodes(round_id,episode_id,status) VALUES(?,?,'pending')",
        [(round_id, episode_id) for episode_id in ids]
    )
    db.commit()
    return round_id


def set_delivery_round_episode(round_id, episode_id, status, message_id=None, error=None):
    db.execute(
        """UPDATE delivery_round_episodes
           SET status=?,customer_message_id=COALESCE(?,customer_message_id),error_text=?
           WHERE round_id=? AND episode_id=?""",
        (str(status), int(message_id) if message_id else None,
         str(error)[:500] if error else None, int(round_id), int(episode_id))
    )
    counts = db.execute(
        """SELECT COUNT(*) AS total,
                  SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) AS sent,
                  SUM(CASE WHEN status IN ('failed','unknown') THEN 1 ELSE 0 END) AS failed
           FROM delivery_round_episodes WHERE round_id=?""", (int(round_id),)
    ).fetchone()
    db.execute(
        """UPDATE delivery_rounds SET sent_count=?,failed_count=?
           WHERE id=?""",
        (int(counts["sent"] or 0), int(counts["failed"] or 0), int(round_id))
    )
    db.commit()


async def refresh_delivery_round_admin_report(bot, round_id):
    """Create or edit the single admin report attached to a delivery round."""
    row = db.execute("SELECT * FROM delivery_rounds WHERE id=?", (int(round_id),)).fetchone()
    if not row:
        return
    items = db.execute(
        """SELECT r.episode_id,r.status,r.error_text,p.name,p.file_name,
                  p.episode_number,p.source_chat_id,p.source_message_id
           FROM delivery_round_episodes r JOIN products p ON p.id=r.episode_id
           WHERE r.round_id=? ORDER BY p.episode_number,p.id""", (int(round_id),)
    ).fetchall()
    try:
        chat = await bot.get_chat(int(row["user_id"]))
        display_name = " ".join(
            part for part in (
                str(getattr(chat, "first_name", "") or "").strip(),
                str(getattr(chat, "last_name", "") or "").strip()
            ) if part
        ) or "ثبت‌نشده"
        username = getattr(chat, "username", None)
    except Exception:
        log.exception("Could not load customer profile for delivery round=%s", round_id)
        display_name, username = "قابل دریافت نبود", None
    sent = sum(1 for item in items if item["status"] == "sent")
    failed = [item for item in items if item["status"] == "failed"]
    unknown = [item for item in items if item["status"] == "unknown"]
    pending = sum(1 for item in items if item["status"] == "pending")
    if row["status"] == "acknowledged":
        ack_status = "✅ دریافت کامل توسط خریدار تأیید شد"
    elif row["status"] == "awaiting_ack":
        ack_status = "⏳ منتظر تأیید دریافت خریدار"
    elif row["status"] == "sending":
        ack_status = "🔄 ارسال در حال انجام است"
    else:
        ack_status = "⚠️ ارسال ناقص؛ نیازمند پیگیری"
    lines = [
        "📦 گزارش نوبت تحویل Diamond VIP",
        f"نوع خرید: {'خرید تکی سریال' if row['access_type']=='purchase' else 'اشتراک VIP'}",
        f"نام خریدار: {display_name}",
        f"شناسه تلگرام: {int(row['user_id'])}",
        f"آدرس تلگرام: @{username if username else 'ندارد'}",
        f"شناسه نوبت: {int(round_id)} | شناسه سریال: {int(row['series_id'])}",
        f"وضعیت پرداخت/دسترسی: {'پرداخت تأییدشده' if row['access_type']=='purchase' else 'اشتراک VIP معتبر یا حق دسترسی ثبت‌شده'}",
        f"کل قسمت‌ها: {int(row['expected_count'])}",
        f"ارسال موفق: {sent} | در انتظار: {pending} | ناموفق: {len(failed)} | نامشخص: {len(unknown)}",
        f"وضعیت دریافت: {ack_status}",
        "",
        "فهرست فایل‌ها:"
    ]
    for item in items:
        filename = str(item["file_name"] or item["name"] or "نامشخص")
        label = "ارسال موفق" if item["status"] == "sent" else (
            "ناموفق" if item["status"] == "failed" else (
                "نتیجه نامشخص" if item["status"] == "unknown" else "در انتظار"
            )
        )
        episode_no = item["episode_number"] or item["episode_id"]
        lines.append(
            f"• قسمت {int(episode_no)} | شناسه آرشیو: {int(item['episode_id'])} | "
            f"فایل: {filename} — {label}"
        )
        if item["source_chat_id"] and item["source_message_id"]:
            lines.append(
                f"  منبع ثبت فایل در تلگرام: chat_id={int(item['source_chat_id'])} "
                f"| message_id={int(item['source_message_id'])}"
            )
        if item["status"] in ("failed", "unknown") and item["error_text"]:
            lines.append(f"  علت: {str(item['error_text'])[:250]}")
    report = "\n".join(lines)
    if len(report) > 3900:
        report = report[:3850] + "\n… ادامه فهرست در آرشیو قسمت‌ها"
    try:
        if row["admin_report_message_id"]:
            await bot.edit_message_text(
                chat_id=ADMIN_ID, message_id=int(row["admin_report_message_id"]), text=report
            )
        else:
            message = await bot.send_message(chat_id=ADMIN_ID, text=report)
            db.execute(
                "UPDATE delivery_rounds SET admin_report_message_id=? WHERE id=?",
                (int(message.message_id), int(round_id))
            )
            db.commit()
    except Exception:
        log.exception("Could not refresh admin delivery report round=%s", round_id)


async def send_episode_delivery_round(bot, user_id, series, episode, access_type, event_type, caption=None):
    """Send a one-episode delivery round with one final customer confirmation button."""
    uid = int(user_id)
    # An admin retry should repair the original incomplete series round when
    # this episode belongs to it, so the final customer acknowledgement remains
    # attached to the same delivery session and admin report.
    existing_round = db.execute(
        """SELECT r.id,r.access_type FROM delivery_rounds r
           JOIN delivery_round_episodes e ON e.round_id=r.id
           WHERE r.user_id=? AND r.series_id=? AND e.episode_id=?
             AND r.status IN ('incomplete','sending')
             AND e.status IN ('failed','pending','unknown')
           ORDER BY r.id DESC LIMIT 1""",
        (uid, int(series["id"]), int(episode["id"]))
    ).fetchone()
    if existing_round:
        round_id = int(existing_round["id"])
        access_type = str(existing_round["access_type"])
    else:
        round_id = create_delivery_round(uid, int(series["id"]), access_type, [int(episode["id"])])
    try:
        message = await send_stored_media(
            bot, uid, episode,
            caption or f"{series['name']} - قسمت {_episode_display_number(episode):02d} - {episode['name']}"
        )
        log_delivery_message(uid, int(episode["id"]), message)
        record_delivery_attempt(uid, episode, access_type, event_type, "sent", message=message)
        log_content_delivery(uid, int(episode["id"]), access_type, event_type)
        if access_type == "vip":
            record_vip_series_start(uid, int(series["id"]), int(episode["id"]))
        set_delivery_round_episode(round_id, int(episode["id"]), "sent", message.message_id)
        await finalize_delivery_round(bot, round_id)
        return message
    except Exception as exc:
        delivery_status = "unknown" if delivery_error_is_ambiguous(exc) else "failed"
        set_delivery_round_episode(round_id, int(episode["id"]), delivery_status, error=exc)
        db.execute("UPDATE delivery_rounds SET status='incomplete' WHERE id=?", (round_id,))
        db.commit()
        record_delivery_attempt(
            uid, episode, access_type, event_type, delivery_status, error=exc
        )
        await refresh_delivery_round_admin_report(bot, round_id)
        raise


async def finalize_delivery_round(bot, round_id):
    """Expose one acknowledgement on the final media message and create one editable admin report."""
    round_row = db.execute("SELECT * FROM delivery_rounds WHERE id=?", (int(round_id),)).fetchone()
    if not round_row or round_row["status"] == "acknowledged":
        return False
    episodes = db.execute(
        """SELECT r.episode_id,r.status,r.customer_message_id,p.name,p.file_name
           FROM delivery_round_episodes r JOIN products p ON p.id=r.episode_id
           WHERE r.round_id=? ORDER BY p.episode_number,p.id""", (int(round_id),)
    ).fetchall()
    if (len(episodes) != int(round_row["expected_count"]) or
            any(row["status"] != "sent" or not row["customer_message_id"] for row in episodes)):
        db.execute("UPDATE delivery_rounds SET status='incomplete' WHERE id=?", (int(round_id),))
        db.commit()
        await refresh_delivery_round_admin_report(bot, round_id)
        return False
    last_message_id = int(episodes[-1]["customer_message_id"])
    try:
        await bot.edit_message_reply_markup(
            chat_id=int(round_row["user_id"]), message_id=last_message_id,
            reply_markup=TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton("✅ همه فایل‌ها را دریافت کردم",
                                     callback_data=f"delivery_round_ack_{int(round_id)}")
            ]])
        )
    except Exception:
        log.exception("Could not attach final acknowledgement button round=%s", round_id)
        db.execute("UPDATE delivery_rounds SET status='incomplete' WHERE id=?", (int(round_id),))
        db.commit()
        return False

    db.execute(
        """UPDATE delivery_rounds SET status='awaiting_ack',last_customer_message_id=?,
           completed_at=? WHERE id=?""",
        (last_message_id, stamp(), int(round_id))
    )
    db.commit()
    await refresh_delivery_round_admin_report(bot, round_id)
    return True


async def acknowledge_delivery_round(query, user_id, round_id):
    """Validate the exact final media message, then edit customer and admin messages once."""
    row = db.execute("SELECT * FROM delivery_rounds WHERE id=?", (int(round_id),)).fetchone()
    if not row or int(row["user_id"]) != int(user_id):
        await query.answer("این تأیید متعلق به حساب شما نیست.", show_alert=True)
        return
    message_chat_id = getattr(getattr(query.message, "chat", None), "id", None)
    if message_chat_id is not None and int(message_chat_id) != int(user_id):
        await query.answer("این پیام در گفت‌وگوی خریدار اصلی نیست.", show_alert=True)
        return
    if int(getattr(query.message, "message_id", 0) or 0) != int(row["last_customer_message_id"] or 0):
        await query.answer("این دکمه به پیام نهایی این نوبت تعلق ندارد.", show_alert=True)
        return
    if row["status"] == "acknowledged":
        await query.answer("دریافت این نوبت قبلاً تأیید شده است.")
        return
    if row["status"] != "awaiting_ack":
        await query.answer("هنوز همه قسمت‌های این نوبت با موفقیت ارسال نشده‌اند.", show_alert=True)
        return
    incomplete = db.execute(
        "SELECT COUNT(*) FROM delivery_round_episodes WHERE round_id=? AND status!='sent'",
        (int(round_id),)
    ).fetchone()[0]
    if int(incomplete or 0):
        await query.answer("ارسال همه قسمت‌ها کامل نشده است.", show_alert=True)
        return
    updated = db.execute(
        "UPDATE delivery_rounds SET status='acknowledged',acknowledged_at=? WHERE id=? AND status='awaiting_ack'",
        (stamp(), int(round_id))
    )
    if updated.rowcount != 1:
        await query.answer("این نوبت قبلاً تأیید شده یا وضعیت آن تغییر کرده است.", show_alert=True)
        return
    db.commit()
    try:
        old_caption = str(getattr(query.message, "caption", "") or "")
        if "دریافت کامل شما تأیید شد" not in old_caption:
            confirmation = "\n\n✅ دریافت کامل شما تأیید شد."
            safe_caption = old_caption[:max(0, 1024 - len(confirmation))]
            await query.message.edit_caption(
                caption=(safe_caption + confirmation).strip(),
                reply_markup=None
            )
        else:
            await query.message.edit_reply_markup(reply_markup=None)
    except Exception:
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            log.exception("Could not edit customer final delivery message round=%s", round_id)
    await refresh_delivery_round_admin_report(query.get_bot(), round_id)
    await query.answer("تأیید دریافت کامل ثبت شد.")
    return


def log_delivery_message(user_id, product_id, message):
    if not message or not getattr(message, "message_id", None):
        return
    db.execute("INSERT INTO content_delivery_messages(user_id,product_id,message_id,sent_at) VALUES(?,?,?,?)",
               (user_id, product_id, message.message_id, stamp()))
    db.commit()


async def create_secure_link(bot, user_id, product_id, access_type):
    """Create an opaque Telegram deep link bound to one Telegram account and one product."""
    token = secrets.token_urlsafe(24).rstrip("=")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    db.execute("INSERT INTO secure_access_links(token_hash,user_id,product_id,access_type,created_at) VALUES(?,?,?,?,?)",
               (token_hash, user_id, product_id, access_type, stamp()))
    db.commit()
    me = await bot.get_me()
    return f"https://t.me/{me.username}?start=dl_{token}"


async def send_secure_access_link(bot, user_id, product, caption, access_type):
    """Send a user-bound link; actual media is released only after /start entitlement checks."""
    link = await create_secure_link(bot, user_id, product["id"], access_type)
    label = "🔐 دریافت اختصاصی محتوا"
    markup = InlineKeyboardMarkup([[InlineKeyboardButton(label, url=link)]])
    await bot.send_message(
        chat_id=user_id,
        text=f"{caption}\n\nاین لینک فقط برای حساب تلگرام شما معتبر است. برای دریافت محتوا روی دکمه زیر بزنید.",
        reply_markup=markup,
        protect_content=int(user_id) != int(ADMIN_ID)
    )


async def open_secure_access(update: Update, context: ContextTypes.DEFAULT_TYPE, token):
    """Resolve a deep link and re-check the caller's current purchase/VIP entitlement."""
    user_id = update.effective_user.id
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    link_row = db.execute("SELECT * FROM secure_access_links WHERE token_hash=?", (token_hash,)).fetchone()
    if not link_row or int(link_row["user_id"]) != int(user_id):
        await update.message.reply_text("⛔ این لینک برای حساب تلگرام شما صادر نشده یا معتبر نیست.")
        return
    product = db.execute("SELECT * FROM products WHERE id=?", (link_row["product_id"],)).fetchone()
    if not product or product["deleted_at"] or int(product["active"] or 0) != 1 or product["category"] != "series":
        await update.message.reply_text("این محتوا در دسترس نیست؛ دسترسی ربات فقط برای سریال‌ها فعال است.")
        return
    access_type = link_row["access_type"]
    if access_type == "purchase":
        if not has_purchase_access(user_id, product):
            await update.message.reply_text("⛔ خرید تأییدشده‌ای برای این محتوا در حساب شما پیدا نشد.")
            return
    else:
        if not has_vip_access(user_id, product):
            await update.message.reply_text("⛔ دسترسی VIP یا فرصت تکمیل این سریال برای حساب شما معتبر نیست.")
            return
    try:
        if product["category"] == "series":
            episodes = db.execute("SELECT * FROM products WHERE parent_id=? AND category='episode' AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL",
                                  (product["id"],)).fetchall()
            episodes = sorted(episodes, key=_episode_sort_key)
            if not episodes:
                await update.message.reply_text("هنوز قسمتی برای این سریال در آرشیو ثبت نشده است.")
                return
            episode_numbers = [
                InlineKeyboardButton(str(_episode_display_number(episode)), callback_data=f"product_{episode['id']}")
                for episode in episodes
            ]
            episode_buttons = [[InlineKeyboardButton("📥 دریافت همه قسمت‌ها از اول تا آخر", callback_data=f"download_all_{product['id']}")]]
            episode_buttons.extend([episode_numbers[i:i + 8] for i in range(0, len(episode_numbers), 8)])
            episode_buttons.append([InlineKeyboardButton("🔙 بازگشت به سریال‌ها", callback_data="series")])
            await update.message.reply_text(
                f"📺 قسمت‌های سریال «{product['name']}»\nبرای پخش، قسمت موردنظر را انتخاب کنید:",
                reply_markup=TelegramInlineKeyboardMarkup(episode_buttons),
                protect_content=int(user_id) != int(ADMIN_ID)
            )
            return
        else:
            sent_message = await send_stored_media(context.bot, user_id, product, product["name"])
            log_delivery_message(user_id, product["id"], sent_message)
            log_content_delivery(user_id, product["id"], access_type, "secure_link")
        await update.message.reply_text("✅ محتوای مجاز برای حساب شما ارسال شد. لینک در اختیار دیگران قابل استفاده نیست.",
                                        protect_content=int(user_id) != int(ADMIN_ID))
    except Exception:
        log.exception("Secure content delivery failed user=%s product=%s", user_id, product["id"])
        await update.message.reply_text("تحویل محتوا فعلاً انجام نشد. لطفاً کمی بعد دوباره تلاش کنید.")

def preview_vip_migration_review(db, user_id, start_date, end_date, months):
    """Read-only validation for the admin confirmation screen."""
    user_id, months = int(user_id), int(months)
    if not 1 <= months <= 12:
        raise ValueError("مدت اشتراک باید بین ۱ تا ۱۲ ماه باشد.")
    start, end = parse_date(str(start_date)), parse_date(str(end_date))
    if end <= start or add_calendar_months(start, months).date() != end.date():
        raise ValueError("تاریخ پایان با مدت اشتراک هم‌خوانی ندارد.")
    review = db.execute(
        "SELECT reason,blocks_access,resolved_at FROM vip_migration_review WHERE user_id=?",
        (user_id,)
    ).fetchone()
    if not review or review["resolved_at"]:
        raise ValueError("پرونده وجود ندارد یا قبلاً تعیین‌تکلیف شده است.")
    if review["reason"] != "ambiguous_legacy_subscription_history" or not int(review["blocks_access"] or 0):
        raise ValueError("این پرونده از نوع مسدودکننده و قابل اصلاح با این روش نیست.")
    sub = db.execute(
        "SELECT status,start_date,end_date FROM subscriptions WHERE user_id=?",
        (user_id,)
    ).fetchone()
    if not sub or sub["status"] != "active":
        raise ValueError("اشتراک کاربر فعال نیست؛ رفع مسدودسازی از این مسیر مجاز نیست.")
    sub_start, sub_end = parse_date(sub["start_date"]), parse_date(sub["end_date"])
    if start < sub_start or end > sub_end or sub_end <= now():
        raise ValueError("بازه واردشده باید داخل بازه اشتراک فعال و هنوز معتبر کاربر باشد.")
    existing_periods = db.execute(
        "SELECT start_date,end_date FROM vip_subscription_periods WHERE user_id=?",
        (user_id,)
    ).fetchall()
    for existing in existing_periods:
        old_start, old_end = parse_date(existing["start_date"]), parse_date(existing["end_date"])
        if start < old_end and old_start < end:
            raise ValueError("بازه با یک دوره ثبت‌شده هم‌پوشانی دارد؛ اصلاح متوقف شد.")
    legacy = db.execute(
        """SELECT id,series_id,selected_at FROM vip_series_selections
           WHERE user_id=? AND COALESCE(period_id,0)=0 ORDER BY selected_at,id""",
        (user_id,)
    ).fetchall()
    eligible = [row for row in legacy if start <= parse_date(row["selected_at"]) < end]
    series_ids = [int(row["series_id"]) for row in eligible]
    selection_ids = [int(row["id"]) for row in eligible]
    selection_snapshot = [
        {"id": int(row["id"]), "series_id": int(row["series_id"]), "selected_at": str(row["selected_at"])}
        for row in eligible
    ]
    if len(series_ids) != len(set(series_ids)):
        raise ValueError("برای یک سریال چند انتخاب قدیمی در این بازه وجود دارد؛ نیازمند بررسی دستی جداگانه است.")
    if len(series_ids) > months * 3:
        raise ValueError("تعداد انتخاب‌های قدیمی از سهمیه این دوره بیشتر است؛ هیچ تغییری انجام نمی‌شود.")
    return {"mapped": len(eligible), "quota": months * 3,
            "remaining": months * 3 - len(eligible), "series_ids": series_ids,
            "selection_ids": selection_ids, "selection_snapshot": selection_snapshot}


def resolve_vip_migration_review(db, user_id, admin_id, start_date, end_date, months, note, expected_selection_ids=None, expected_selection_snapshot=None):
    """Resolve one ambiguous legacy VIP case using explicit admin-supplied dates.

    Only unassigned legacy selections inside the declared half-open period are
    mapped. All writes, the audit record, and review clearance share one transaction.
    """
    user_id, admin_id, months = int(user_id), int(admin_id), int(months)
    note = str(note or "").strip()
    if not note:
        raise ValueError("برای ثبت اصلاح، توضیح مستند مدیر الزامی است.")
    if not 1 <= months <= 12:
        raise ValueError("مدت اشتراک باید بین ۱ تا ۱۲ ماه باشد.")
    start, end = parse_date(str(start_date)), parse_date(str(end_date))
    if end <= start or add_calendar_months(start, months).date() != end.date():
        raise ValueError("تاریخ پایان با مدت اشتراک هم‌خوانی ندارد.")

    db.execute("BEGIN IMMEDIATE")
    try:
        review = db.execute(
            "SELECT reason,blocks_access,resolved_at FROM vip_migration_review WHERE user_id=?",
            (user_id,)
        ).fetchone()
        if not review:
            raise ValueError("پرونده بررسی برای این کاربر وجود ندارد.")
        if review["resolved_at"]:
            db.rollback()
            return {"status": "already_resolved", "period_id": None, "mapped": 0}
        if review["reason"] != "ambiguous_legacy_subscription_history" or not int(review["blocks_access"] or 0):
            raise ValueError("این پرونده از نوع مسدودکننده و قابل اصلاح با این روش نیست.")
        subscription = db.execute(
            "SELECT status,start_date,end_date FROM subscriptions WHERE user_id=?",
            (user_id,)
        ).fetchone()
        if not subscription or subscription["status"] != "active":
            raise ValueError("اشتراک کاربر فعال نیست؛ رفع مسدودسازی مجاز نیست.")
        subscription_start = parse_date(subscription["start_date"])
        subscription_end = parse_date(subscription["end_date"])
        if start < subscription_start or end > subscription_end or subscription_end <= now():
            raise ValueError("بازه اصلاح باید داخل محدوده اشتراک فعال و هنوز معتبر باشد.")

        existing_periods = db.execute(
            "SELECT start_date,end_date FROM vip_subscription_periods WHERE user_id=?",
            (user_id,)
        ).fetchall()
        for existing in existing_periods:
            old_start, old_end = parse_date(existing["start_date"]), parse_date(existing["end_date"])
            if start < old_end and old_start < end:
                raise ValueError("بازه با یک دوره ثبت‌شده هم‌پوشانی دارد؛ اصلاح متوقف شد.")

        legacy = db.execute(
            """SELECT id,series_id,selected_at FROM vip_series_selections
               WHERE user_id=? AND COALESCE(period_id,0)=0
               ORDER BY selected_at,id""",
            (user_id,)
        ).fetchall()
        eligible = []
        for row in legacy:
            selected_at = parse_date(row["selected_at"])
            if start <= selected_at < end:
                eligible.append(row)

        series_ids = [int(row["series_id"]) for row in eligible]
        selection_ids = [int(row["id"]) for row in eligible]
        selection_snapshot = [
            {"id": int(row["id"]), "series_id": int(row["series_id"]), "selected_at": str(row["selected_at"])}
            for row in eligible
        ]
        if len(series_ids) != len(set(series_ids)):
            raise ValueError("برای یک سریال چند انتخاب قدیمی در این بازه وجود دارد؛ نیازمند بررسی دستی جداگانه است.")
        if expected_selection_ids is not None and sorted(selection_ids) != sorted(int(x) for x in expected_selection_ids):
            raise ValueError("سوابق انتخاب سریال پس از پیش‌نمایش تغییر کرده است؛ پیش‌نمایش را دوباره انجام دهید.")
        if expected_selection_snapshot is not None:
            expected_snapshot = sorted(
                (int(item["id"]), int(item["series_id"]), str(item["selected_at"]))
                for item in expected_selection_snapshot
            )
            actual_snapshot = sorted(
                (item["id"], item["series_id"], item["selected_at"])
                for item in selection_snapshot
            )
            if actual_snapshot != expected_snapshot:
                raise ValueError("جزئیات انتخاب سریال پس از پیش‌نمایش تغییر کرده است؛ پیش‌نمایش را دوباره انجام دهید.")
        if len(series_ids) > months * 3:
            raise ValueError("تعداد انتخاب‌های قدیمی از سهمیه این دوره بیشتر است؛ هیچ تغییری انجام نشد.")

        cur = db.execute(
            """INSERT INTO vip_subscription_periods
               (user_id,start_date,end_date,quota_total,created_at,source,order_id)
               VALUES(?,?,?,?,?,'manual_migration_review',NULL)""",
            (user_id, stamp(start), stamp(end), months * 3, stamp())
        )
        period_id = int(cur.lastrowid)
        for row in eligible:
            conflict = db.execute(
                "SELECT 1 FROM vip_period_selections WHERE period_id=? AND series_id=?",
                (period_id, int(row["series_id"]))
            ).fetchone()
            if conflict:
                raise ValueError("تعارض در ثبت انتخاب سریال؛ اصلاح لغو شد.")
            db.execute(
                """INSERT INTO vip_period_selections(period_id,user_id,series_id,selected_at)
                   VALUES(?,?,?,?)""",
                (period_id, user_id, int(row["series_id"]), row["selected_at"])
            )
            selection_update = db.execute(
                "UPDATE vip_series_selections SET period_id=? WHERE id=? AND COALESCE(period_id,0)=0",
                (period_id, int(row["id"]))
            )
            if selection_update.rowcount != 1:
                raise RuntimeError("یکی از انتخاب‌های قدیمی هنگام ثبت تغییر کرده است؛ کل اصلاح لغو شد.")

        resolved_at = stamp()
        audit_note = f"{note} | period_id={period_id} | months={months} | mapped={len(eligible)}"
        db.execute(
            """INSERT INTO admin_logs(admin_id,action,details,created)
               VALUES(?,?,?,?)""",
            (admin_id, "vip_legacy_migration_resolved",
             f"user={user_id}, {audit_note}", resolved_at)
        )
        review_update = db.execute(
            """UPDATE vip_migration_review
               SET blocks_access=0,resolved_at=?,resolved_by=?,resolution_note=?
               WHERE user_id=? AND resolved_at IS NULL""",
            (resolved_at, admin_id, audit_note, user_id)
        )
        if review_update.rowcount != 1:
            raise RuntimeError("ثبت رفع بررسی انجام نشد.")
        db.commit()
        return {"status": "resolved", "period_id": period_id, "mapped": len(eligible)}
    except Exception:
        db.rollback()
        raise


def subscription_is_valid(user_id, at_time=None):
    at_time = at_time or now()
    unresolved_migration = db.execute(
        "SELECT 1 FROM vip_migration_review WHERE user_id=? AND blocks_access=1 AND resolved_at IS NULL",
        (int(user_id),)
    ).fetchone()
    if unresolved_migration:
        return False
    row = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone()
    if not row or row["status"] != "active":
        return False
    # Once a period ledger exists, it is authoritative. The aggregate
    # subscriptions.start_date may point to a future renewal period even while
    # the previous period is still active, so do not gate ledger checks on it.
    has_period_ledger = db.execute(
        "SELECT 1 FROM vip_subscription_periods WHERE user_id=? LIMIT 1",
        (int(user_id),)
    ).fetchone()
    if has_period_ledger:
        return current_vip_period(user_id, at_time) is not None
    return parse_date(row["start_date"]) <= at_time < parse_date(row["end_date"])


def is_subscription_suspended(user_id):
    row = db.execute("SELECT status FROM subscriptions WHERE user_id=?", (int(user_id),)).fetchone()
    return bool(row and row["status"] == "suspended")


def current_vip_user_ids(at_time=None):
    """Return currently entitled VIP users, excluding gaps in a multi-period ledger."""
    at_time = at_time or now()
    current_stamp = stamp(at_time)
    rows = db.execute(
        """SELECT s.user_id FROM subscriptions s
           WHERE s.status='active'
             AND NOT EXISTS (
                 SELECT 1 FROM vip_migration_review mr
                 WHERE mr.user_id=s.user_id AND mr.blocks_access=1 AND mr.resolved_at IS NULL
             )
             AND (
               EXISTS (
                   SELECT 1 FROM vip_subscription_periods p
                   WHERE p.user_id=s.user_id AND p.start_date<=? AND p.end_date>?
               )
               OR (
                   NOT EXISTS (SELECT 1 FROM vip_subscription_periods p WHERE p.user_id=s.user_id)
                   AND s.start_date<=? AND s.end_date>?
               )
           )""",
        (current_stamp, current_stamp, current_stamp, current_stamp)
    ).fetchall()
    return [int(row["user_id"]) for row in rows]


def resend_keyboard(product_id, access_type="vip"):
    prefix = "resend_purchase_" if access_type == "purchase" else "resend_"
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 دریافت مجدد محتوا", callback_data=f"{prefix}{product_id}")]])


def record_delivery_acknowledgement(user_id, product_id, message_id):
    """Record explicit customer receipt acknowledgement, not proof of viewing."""
    db.execute("INSERT OR IGNORE INTO delivery_acknowledgements(user_id,product_id,message_id,acknowledged_at) VALUES(?,?,?,?)", (int(user_id), int(product_id), int(message_id), stamp()))
    db.commit()


def record_delivery_attempt(user_id, product, access_type, event_type, status, message=None, error=None):
    """Append one immutable per-attempt delivery event for later support and retry."""
    file_id = None
    try:
        file_id = product["file_id"]
    except Exception:
        pass
    message_id = getattr(message, "message_id", None) if message else None
    db.execute(
        "INSERT INTO delivery_attempts(user_id,product_id,access_type,event_type,status,telegram_message_id,telegram_file_id,error_text,attempted_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (int(user_id), int(product["id"]), str(access_type), str(event_type), str(status), message_id, file_id, str(error)[:1000] if error else None, stamp())
    )
    db.commit()


def log_content_delivery(user_id, product_id, access_type, event_type):
    db.execute("INSERT INTO content_delivery_logs(user_id,product_id,access_type,event_type,created_at) VALUES(?,?,?,?,?)",
               (user_id, product_id, access_type, event_type, stamp()))
    db.commit()



def get_series_delivery_summary(user_id, series_id):
    """Count per-episode delivery outcomes without treating a send as customer confirmation."""
    uid, sid = int(user_id), int(series_id)
    rows = db.execute(
        "SELECT e.id,COALESCE(d.status,'') AS ledger_status,"
        "EXISTS(SELECT 1 FROM delivery_attempts a WHERE a.user_id=? AND a.product_id=e.id "
        "AND a.status IN ('sent','confirmed')) AS historical_sent,"
        "EXISTS(SELECT 1 FROM content_delivery_messages m WHERE m.user_id=? AND m.product_id=e.id) AS message_sent,"
        "EXISTS(SELECT 1 FROM delivery_attempts a WHERE a.user_id=? AND a.product_id=e.id "
        "AND a.status='failed') AS historical_failed "
        "FROM products e LEFT JOIN vip_episode_deliveries d "
        "ON d.user_id=? AND d.episode_id=e.id "
        "WHERE e.parent_id=? AND e.category='episode' AND e.active=1 "
        "AND e.deleted_at IS NULL AND e.file_id IS NOT NULL",
        (uid, uid, uid, uid, sid)
    ).fetchall()
    result = {"total": len(rows), "sent": 0, "failed": 0, "pending": 0, "unknown": 0}
    for row in rows:
        status = str(row["ledger_status"] or "")
        if status == "sent" or row["historical_sent"] or row["message_sent"]:
            result["sent"] += 1
        elif status == "unknown" or status == "sending":
            result["unknown"] += 1
        elif status == "failed" or row["historical_failed"]:
            result["failed"] += 1
        elif status == "pending":
            result["pending"] += 1
    result["remaining"] = max(0, result["total"] - result["sent"])
    result["unattempted"] = max(
        0, result["total"] - result["sent"] - result["failed"] -
        result["pending"] - result["unknown"]
    )
    return result


def claim_episode_delivery(user_id, episode_id):
    """Atomically claim one user/episode across VIP and permanent-purchase paths."""
    uid, eid = int(user_id), int(episode_id)
    db.execute(
        "INSERT OR IGNORE INTO vip_episode_deliveries(user_id,episode_id,status,created_at) "
        "VALUES(?,?,'pending',?)", (uid, eid, stamp())
    )
    historical = db.execute(
        "SELECT 1 FROM delivery_attempts WHERE user_id=? AND product_id=? "
        "AND status IN ('sent','confirmed') LIMIT 1", (uid, eid)
    ).fetchone()
    if not historical:
        historical = db.execute(
            "SELECT 1 FROM content_delivery_messages WHERE user_id=? AND product_id=? LIMIT 1", (uid, eid)
        ).fetchone()
    if historical:
        db.execute(
            "UPDATE vip_episode_deliveries SET status='sent',sent_at=COALESCE(sent_at,?),error=NULL "
            "WHERE user_id=? AND episode_id=?", (stamp(), uid, eid)
        )
        db.commit()
        return False
    row = db.execute(
        "SELECT status FROM vip_episode_deliveries WHERE user_id=? AND episode_id=?", (uid, eid)
    ).fetchone()
    if row and row["status"] in ("sent", "sending", "unknown"):
        return False
    cur = db.execute(
        "UPDATE vip_episode_deliveries SET status='sending',last_attempt_at=?,error=NULL "
        "WHERE user_id=? AND episode_id=? AND status NOT IN ('sent','sending')",
        (stamp(), uid, eid)
    )
    db.commit()
    return cur.rowcount == 1


def delivery_error_is_ambiguous(error):
    """Distinguish definite Telegram rejection from a transport result that may be unknown."""
    name = type(error).__name__.casefold()
    message = str(error).casefold()
    markers = (
        "timeout", "timed out", "timedout", "network", "connection reset",
        "connection aborted", "connection lost", "server disconnected",
        "gateway timeout", "temporarily unavailable", "remote protocol error"
    )
    return any(marker in name or marker in message for marker in markers)


def finish_episode_delivery(user_id, episode_id, status, error=None):
    """Close a claimed episode delivery while retaining immutable attempt history."""
    if status not in ("sent", "failed", "pending", "unknown"):
        raise ValueError("invalid episode delivery status")
    db.execute(
        "UPDATE vip_episode_deliveries SET status=?,"
        "sent_at=CASE WHEN ?='sent' THEN ? ELSE sent_at END,error=?,last_attempt_at=? "
        "WHERE user_id=? AND episode_id=?",
        (status, status, stamp(), str(error)[:500] if error else None, stamp(),
         int(user_id), int(episode_id))
    )
    db.commit()


def has_purchase_access(user_id, product):
    """Permanent purchase entitlement; the administrator is always exempt from checkout."""
    if not product or product["category"] not in ("series", "episode"):
        return False
    try:
        if not product["active"] or product["deleted_at"]:
            return False
    except (KeyError, IndexError):
        pass
    if is_admin(int(user_id)):
        return True
    pid = int(product["id"])
    entitlement_id = int(product["parent_id"]) if product["category"] == "episode" and product["parent_id"] else pid
    row = db.execute(
        "SELECT 1 FROM orders WHERE user_id=? AND product_id=? AND status='approved' LIMIT 1",
        (int(user_id), entitlement_id)
    ).fetchone()
    return bool(row)


def series_is_completed(series_id):
    return bool(db.execute("SELECT 1 FROM series_completion WHERE series_id=?", (int(series_id),)).fetchone())


def record_vip_series_start(user_id, series_id, episode_id=None, at_time=None):
    """Persist a series entitlement earned during an active VIP period.

    Admin marking a series complete only stops new-episode publication; it must
    never revoke access already earned by a subscriber.
    """
    at_time = at_time or now()
    period = current_vip_period(user_id, at_time)
    # Period ledger remains authoritative for historical publication times,
    # even if a cleanup task has since changed subscriptions.status to expired.
    if not period and not subscription_is_valid(user_id, at_time):
        return False
    if period:
        db.execute("""INSERT INTO vip_series_period_progress(user_id,series_id,period_id,started_at,last_episode_id)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id,series_id,period_id) DO UPDATE SET
            last_episode_id=COALESCE(excluded.last_episode_id,vip_series_period_progress.last_episode_id)""",
            (int(user_id), int(series_id), int(period["id"]), stamp(at_time), int(episode_id) if episode_id else None))
    else:
        # Preserve compatibility for legacy accounts that have no migrated period row.
        db.execute("""INSERT INTO vip_series_progress(user_id,series_id,started_at,last_episode_id)
            VALUES(?,?,?,?) ON CONFLICT(user_id,series_id) DO UPDATE SET
            last_episode_id=COALESCE(excluded.last_episode_id,vip_series_progress.last_episode_id)""",
            (int(user_id), int(series_id), stamp(at_time), int(episode_id) if episode_id else None))
    db.commit()
    return True


def vip_series_earned_in_active_period(user_id, series_id, at_time=None):
    """Check when the series itself (or, for migrated legacy contracts, an episode) was published.

    Periods migrated from the previous subscription system retain their former
    publication rule. New-policy periods earn automatic access only when the
    series itself is published during that period; a new episode of an older
    series does not create a new automatic series entitlement.
    """
    at_time = at_time or now()
    period = current_vip_period(user_id, at_time)
    sub = db.execute(
        "SELECT start_date FROM subscriptions WHERE user_id=? AND status='active'",
        (int(user_id),)
    ).fetchone()
    if not period and not subscription_is_valid(user_id, at_time):
        return False
    if period:
        start = period["start_date"]
        # The migration and manual-review sources represent contracts created
        # under the previous program; do not silently change their entitlement rules.
        preserve_legacy_rule = str(period["source"] or "migration") not in ("purchase_v2", "manual_v2")
    elif sub:
        # Accounts without a period ledger are also legacy contracts.
        start = sub["start_date"]
        preserve_legacy_rule = True
    else:
        return False

    end = stamp(at_time)
    if preserve_legacy_rule:
        row = db.execute("""SELECT 1 FROM products s
            WHERE s.id=? AND s.category='series' AND s.active=1 AND s.deleted_at IS NULL
            AND s.published_at IS NOT NULL AND s.published_at>=? AND s.published_at<=?
            UNION ALL
            SELECT 1 FROM products e WHERE e.parent_id=? AND e.category='episode'
            AND e.active=1 AND e.deleted_at IS NULL AND e.file_id IS NOT NULL
            AND e.published_at IS NOT NULL AND e.published_at>=? AND e.published_at<=?
            LIMIT 1""", (int(series_id), start, end, int(series_id), start, end)).fetchone()
    else:
        row = db.execute("""SELECT 1 FROM products s
            WHERE s.id=? AND s.category='series' AND s.active=1 AND s.deleted_at IS NULL
            AND s.published_at IS NOT NULL AND s.published_at>=? AND s.published_at<=?
            LIMIT 1""", (int(series_id), start, end)).fetchone()
    return bool(row)


def vip_series_auto_eligible(user_id, series_id, at_time=None):
    """Apply the publication rule belonging to this user's active subscription period."""
    return vip_series_earned_in_active_period(user_id, series_id, at_time)


def has_vip_series_grace(user_id, series_id):
    """Continue only period-scoped entitlements that were recorded while access was valid.

    A period-progress row is written only after a quota selection or a qualifying
    automatic entitlement. Requiring the parent period (rather than a selection
    row) also preserves automatic entitlements earned by new series during a
    subscription, including after that subscription expires.
    """
    return bool(db.execute(
        "SELECT 1 FROM vip_series_period_progress v "
        "JOIN vip_subscription_periods p ON p.id=v.period_id AND p.user_id=v.user_id "
        "WHERE v.user_id=? AND v.series_id=? LIMIT 1",
        (int(user_id), int(series_id))
    ).fetchone())


def get_series_status(series_id):
    """Return explicit status; None means a legacy title needs admin review."""
    if series_is_completed(series_id):
        return "completed"
    row = db.execute("SELECT status FROM series_status WHERE series_id=?", (int(series_id),)).fetchone()
    return str(row["status"]) if row else None


def set_series_ongoing(series_id, admin_id=None):
    db.execute("DELETE FROM series_completion WHERE series_id=?", (int(series_id),))
    db.execute("INSERT OR REPLACE INTO series_status(series_id,status,updated_at,updated_by) VALUES(?,'ongoing',?,?)",
               (int(series_id), stamp(), int(admin_id) if admin_id is not None else None))
    db.commit()


def set_series_waiting(series_id, admin_id):
    """Mark a not-yet-completed series as waiting for its next episode."""
    db.execute("DELETE FROM series_completion WHERE series_id=?", (int(series_id),))
    db.execute("INSERT OR REPLACE INTO series_status(series_id,status,updated_at,updated_by) VALUES(?,'waiting',?,?)",
               (int(series_id), stamp(), int(admin_id)))
    db.commit()


def unknown_series_for_review(limit=100):
    return db.execute("""SELECT s.id,s.name FROM products s
        WHERE s.category='series' AND s.deleted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM series_completion c WHERE c.series_id=s.id)
          AND NOT EXISTS (SELECT 1 FROM series_status st WHERE st.series_id=s.id)
        ORDER BY s.id LIMIT ?""", (int(limit),)).fetchall()


def incomplete_series_uploads(limit=50):
    """Return planned series with remaining received episode uploads, including queued files."""
    return db.execute("""SELECT * FROM (
        SELECT s.id,s.name,s.planned_episode_count AS planned_count,
            COALESCE((
                SELECT COUNT(*) FROM products e
                WHERE e.parent_id=s.id AND e.category='episode'
                  AND e.deleted_at IS NULL AND e.file_id IS NOT NULL
            ),0) + COALESCE((
                SELECT COUNT(*) FROM episode_batch_items i
                JOIN episode_batch_sessions b ON b.id=i.session_id
                WHERE b.parent_id=s.id AND b.status='collecting'
                  AND NOT EXISTS (
                      SELECT 1 FROM products p
                      WHERE p.parent_id=s.id AND p.category='episode'
                        AND p.deleted_at IS NULL
                        AND p.source_chat_id=i.source_chat_id
                        AND p.source_message_id=i.source_message_id
                  )
            ),0) AS received_count
        FROM products s
        WHERE s.category='series' AND s.active=1 AND s.deleted_at IS NULL
          AND COALESCE(s.planned_episode_count,0)>0
          AND NOT EXISTS (SELECT 1 FROM series_completion c WHERE c.series_id=s.id)
    ) progress
    WHERE received_count < planned_count
    ORDER BY id DESC LIMIT ?""", (int(limit),)).fetchall()


def series_ready_to_complete(limit=50):
    """Return planned series whose full episode count is active and uploaded but not declared complete."""
    return db.execute("""SELECT * FROM (
        SELECT s.id,s.name,s.planned_episode_count AS planned_count,
            (SELECT COUNT(*) FROM products e
             WHERE e.parent_id=s.id AND e.category='episode'
               AND e.active=1 AND e.deleted_at IS NULL AND e.file_id IS NOT NULL) AS received_count
        FROM products s
        WHERE s.category='series' AND s.active=1 AND s.deleted_at IS NULL
          AND COALESCE(s.planned_episode_count,0)>0
          AND NOT EXISTS (SELECT 1 FROM series_completion c WHERE c.series_id=s.id)
    ) progress
    WHERE received_count >= planned_count
    ORDER BY id DESC LIMIT ?""", (int(limit),)).fetchall()


def mark_series_completed(series_id, admin_id):
    actual_count = db.execute(
        "SELECT COUNT(*) FROM products WHERE parent_id=? AND category='episode' "
        "AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL",
        (int(series_id),)
    ).fetchone()[0]
    db.execute(
        "INSERT OR REPLACE INTO series_completion(series_id,completed_at,completed_by,actual_episode_count) "
        "VALUES(?,?,?,?)",
        (int(series_id), stamp(), int(admin_id), int(actual_count))
    )
    db.execute("INSERT OR REPLACE INTO series_status(series_id,status,updated_at,updated_by) VALUES(?,'completed',?,?)",
               (int(series_id), stamp(), int(admin_id)))
    db.commit()
    return int(actual_count)

async def deliver_completed_series_to_active_vips(context, series_id):
    """Backfill a series completed during an active VIP period to its eligible subscribers."""
    product = db.execute(
        "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
        (int(series_id),)
    ).fetchone()
    completed_row = db.execute(
        "SELECT completed_at FROM series_completion WHERE series_id=?",
        (int(series_id),)
    ).fetchone()
    if not product or not completed_row or not completed_row["completed_at"]:
        return 0, 0
    completed_at = parse_date(completed_row["completed_at"])
    completed_stamp = stamp(completed_at)
    eligible_rows = db.execute(
        """SELECT DISTINCT p.user_id FROM vip_subscription_periods p
           WHERE p.start_date<=? AND p.end_date>?
             AND NOT EXISTS (
                 SELECT 1 FROM vip_migration_review mr
                 WHERE mr.user_id=p.user_id AND mr.blocks_access=1 AND mr.resolved_at IS NULL
             )
           UNION
           SELECT s.user_id FROM subscriptions s
           WHERE s.status='active' AND s.start_date<=? AND s.end_date>?
             AND NOT EXISTS (SELECT 1 FROM vip_subscription_periods p WHERE p.user_id=s.user_id)
             AND NOT EXISTS (
                 SELECT 1 FROM vip_migration_review mr
                 WHERE mr.user_id=s.user_id AND mr.blocks_access=1 AND mr.resolved_at IS NULL
             )""",
        (completed_stamp, completed_stamp, completed_stamp, completed_stamp)
    ).fetchall()
    sent = failed = 0
    for eligible_row in eligible_rows:
        user_id = int(eligible_row["user_id"])
        if has_purchase_access(user_id, product) or is_subscription_suspended(user_id):
            continue
        if not vip_series_auto_eligible(user_id, int(series_id), completed_at):
            continue
        # Persist the entitlement at the completion instant before attempting Telegram
        # delivery, so a retry remains valid even if the subscription expires meanwhile.
        if not record_vip_series_start(user_id, int(series_id), at_time=completed_at):
            continue
        db.execute(
            "INSERT OR IGNORE INTO vip_deliveries(user_id,product_id,status,created_at) "
            "VALUES(?,?,'pending',?)",
            (int(user_id), int(series_id), stamp(completed_at))
        )
        db.commit()
        result = await process_vip_delivery(context, int(user_id), int(series_id))
        sent += result == "sent"
        failed += result == "failed"
    return sent, failed


def reopen_series(series_id, admin_id=None):
    db.execute("DELETE FROM series_completion WHERE series_id=?", (int(series_id),))
    db.execute("INSERT OR REPLACE INTO series_status(series_id,status,updated_at,updated_by) VALUES(?,'ongoing',?,?)",
               (int(series_id), stamp(), int(admin_id) if admin_id is not None else None))
    db.commit()


async def notify_series_completion(bot, series_id, series_name):
    """Notify approved series/episode buyers and currently active VIP subscribers."""
    buyers = db.execute("""SELECT DISTINCT o.user_id FROM orders o
        LEFT JOIN products p ON p.id=o.product_id
        WHERE o.status='approved' AND (o.product_id=? OR p.parent_id=?)""",
        (int(series_id), int(series_id))).fetchall()
    active_vips = current_vip_user_ids()
    recipients = sorted({int(r['user_id']) for r in buyers} | set(active_vips))
    sent = failed = 0
    message = f"🏁 اطلاعیه پایان سریال\n\nسریال «{series_name}» به پایان رسیده و انتشار تمام قسمت‌های آن تکمیل شده است.\n\nاز همراهی شما سپاسگزاریم."
    for user_id in recipients:
        try:
            await bot.send_message(chat_id=user_id, text=message)
            sent += 1
        except Exception as exc:
            failed += 1
            log.warning("Series completion notice failed user=%s series=%s: %s", user_id, series_id, exc)
    return sent, failed


def vip_migration_access_blocked(user_id):
    """Fail closed while an ambiguous legacy VIP history still requires review."""
    return bool(db.execute(
        "SELECT 1 FROM vip_migration_review WHERE user_id=? AND blocks_access=1 AND resolved_at IS NULL",
        (int(user_id),)
    ).fetchone())


def current_vip_period(user_id, at_time=None):
    at_time = at_time or now()
    if vip_migration_access_blocked(user_id):
        return None
    rows = db.execute("SELECT * FROM vip_subscription_periods WHERE user_id=? ORDER BY start_date DESC,id DESC", (int(user_id),)).fetchall()
    for row in rows:
        if parse_date(row["start_date"]) <= at_time < parse_date(row["end_date"]):
            return row
    return None


def vip_selection_quota(user_id, at_time=None):
    period = current_vip_period(user_id, at_time)
    if not period: return 0
    used = db.execute("SELECT COUNT(*) FROM vip_period_selections WHERE period_id=?", (int(period["id"]),)).fetchone()[0]
    return max(0, int(period["quota_total"]) - int(used))


def vip_selected_series(user_id, at_time=None):
    period = current_vip_period(user_id, at_time)
    if not period: return set()
    return {int(r["series_id"]) for r in db.execute("SELECT series_id FROM vip_period_selections WHERE period_id=?", (int(period["id"]),)).fetchall()}


def vip_previously_selected_series(user_id, current_period_id):
    """Return series selected in an earlier VIP period, excluding this period."""
    rows = db.execute(
        """
        SELECT series_id FROM vip_period_selections
        WHERE user_id=? AND period_id<>?
        UNION
        SELECT series_id FROM vip_series_selections
        WHERE user_id=? AND (period_id<>? OR period_id=0)
        """,
        (int(user_id), int(current_period_id), int(user_id), int(current_period_id))
    ).fetchall()
    return {int(row["series_id"]) for row in rows}


def vip_series_is_selected(user_id, series_id, at_time=None):
    period = current_vip_period(user_id, at_time)
    if not period: return False
    return bool(db.execute("SELECT 1 FROM vip_period_selections WHERE period_id=? AND series_id=?", (int(period["id"]), int(series_id))).fetchone())

def vip_catalog_requires_selection():
    return True


async def show_vip_series_choices(bot, user_id, message=None, notice=None, user_data=None, page=0):
    """Render the VIP series catalog; each tap is committed immediately."""
    if not subscription_is_valid(user_id, now()):
        if message:
            try:
                await message.edit_text("اشتراک VIP شما فعال نیست.")
            except Exception:
                await bot.send_message(user_id, "اشتراک VIP شما فعال نیست.")
        else:
            await bot.send_message(user_id, "اشتراک VIP شما فعال نیست.")
        return
    # Previously completed archive series and currently/previously ongoing
    # series are eligible. A series that was unfinished when VIP began must
    # deliver its available episodes from episode one; later episodes are added
    # through the existing per-episode VIP delivery ledger.
    rows = db.execute(
        "SELECT p.id,p.name FROM products p "
        "LEFT JOIN series_status st ON st.series_id=p.id "
        "LEFT JOIN series_completion sc ON sc.series_id=p.id "
        "WHERE p.category='series' AND p.active=1 AND p.deleted_at IS NULL "
        "AND (st.status IN ('ongoing','completed') OR sc.series_id IS NOT NULL) "
        "ORDER BY p.name COLLATE NOCASE"
    ).fetchall()
    period = current_vip_period(user_id, now())
    if not period:
        text = "برای این اشتراک سهمیه فعالی ثبت نشده است. لطفاً با پشتیبانی تماس بگیرید."
        if message:
            await message.edit_text(text)
        else:
            await bot.send_message(user_id, text)
        return
    period_id = int(period["id"])
    persisted_rows = db.execute(
        "SELECT series_id FROM vip_period_selections WHERE period_id=? ORDER BY selected_at,rowid",
        (period_id,)
    ).fetchall()
    selected_order = {int(item["series_id"]): index + 1 for index, item in enumerate(persisted_rows)}
    selected = set(selected_order)
    previous_selected = vip_previously_selected_series(user_id, period_id)
    quota_total = int(period["quota_total"])
    used = len(selected)
    quota = max(0, quota_total - used)

    # Each selection is committed immediately by its callback transaction.
    if user_data is not None:
        user_data.pop("_vip_series_staging", None)

    page_size = 12
    total_pages = max(1, (len(rows) + page_size - 1) // page_size)
    page = max(0, min(int(page or 0), total_pages - 1))
    start = page * page_size
    visible_rows = rows[start:start + page_size]
    buttons = []
    for row in visible_rows:
        sid = int(row["id"])
        if sid in selected_order:
            mark = f"🟦【{selected_order[sid]}】"
            suffix = " ✓ ثبت‌شده"
        elif sid in previous_selected:
            mark = "🟨【↻】"
            suffix = " قبلاً در اشتراک قبلی انتخاب شده"
        else:
            mark = "⬜【□】"
            suffix = ""
        callback = f"vip_toggle_{sid}"
        buttons.append([InlineKeyboardButton(f"{mark} {row['name'][:38]}{suffix}", callback_data=callback)])

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"vip_page_{page-1}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"vip_page_{page+1}"))
        if nav:
            buttons.append(nav)
    buttons.append([InlineKeyboardButton("🔄 به‌روزرسانی فهرست", callback_data=f"vip_page_{page}")])

    text = (
        f"📚 انتخاب سریال‌های VIP\n"
        f"سهمیه این اشتراک: {quota_total} | ثبت نهایی: {used} | باقی‌مانده: {quota}\n"
        "با انتخاب هر سریال، سهمیه همان لحظه کسر و انتخاب قطعی می‌شود؛ امکان تعویض یا لغو وجود ندارد.\n"
        "🟦 ثبت‌شده در این اشتراک | 🟨 انتخاب‌شده در اشتراک قبلی | ⬜ انتخاب‌نشده.\n"
        "انتخاب دوباره سریالی از اشتراک قبلی نیز یک سهمیه از اشتراک فعلی مصرف می‌کند.\n"
        "سریال انتخاب‌شده از قسمت اول تا آخرین قسمت و قسمت‌های آینده در دسترس خواهد بود."
    )
    if notice:
        text = f"{notice}\n\n{text}"
    markup = TelegramInlineKeyboardMarkup(buttons)
    if message:
        try:
            await message.edit_text(text, reply_markup=markup)
            return
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
    await bot.send_message(user_id, text, reply_markup=markup, protect_content=int(user_id) != int(ADMIN_ID))


def has_vip_access(user_id, product, at_time=None):
    """An active VIP subscription grants access to active series and their episodes.

    Entitlement is time-bound and checked again when a secure link is opened. This
    deliberately does not depend on a vip_deliveries row: that table is a delivery
    history/notification queue, not the source of authorization.
    """
    if not product or product["category"] not in ("series", "episode"):
        return False
    try:
        if not product["active"] or product["deleted_at"]:
            return False
    except (KeyError, IndexError):
        pass
    if is_admin(int(user_id)):
        return True
    # Suspension blocks both current VIP access and post-expiry series grace.
    if is_subscription_suspended(user_id) or vip_migration_access_blocked(user_id):
        return False
    at_time = at_time or now()
    series_id = int(product["parent_id"]) if product["category"] == "episode" and product["parent_id"] else int(product["id"])
    active_subscription = subscription_is_valid(user_id, at_time)
    active_selected = active_subscription and vip_series_is_selected(user_id, series_id, at_time)
    # Backfill a missed notification/selection path when the series or one of its
    # episodes was published during the currently active subscription.
    earned_now = (
        active_subscription
        and vip_series_earned_in_active_period(user_id, series_id, at_time)
        and vip_series_auto_eligible(user_id, series_id, at_time)
    )
    if earned_now:
        record_vip_series_start(user_id, series_id, at_time=at_time)
    return active_selected or earned_now or has_vip_series_grace(user_id, series_id)


async def deliver_purchased_product(bot, user_id, product, event_type="initial"):
    """Deliver all currently published episodes as one persistent customer-confirmed round."""
    if product["category"] != "series":
        raise RuntimeError("فقط خرید کامل سریال در ربات پشتیبانی می‌شود.")
    episodes = db.execute(
        """SELECT * FROM products WHERE parent_id=? AND category='episode'
           AND file_id IS NOT NULL AND active=1 AND deleted_at IS NULL""",
        (product["id"],)
    ).fetchall()
    episodes = sorted(episodes, key=_episode_sort_key)
    if not episodes:
        raise RuntimeError("برای این سریال هنوز قسمتی ثبت نشده است.")
    uid = int(user_id)
    round_id = create_delivery_round(uid, int(product["id"]), "purchase",
                                     [int(episode["id"]) for episode in episodes])
    status_message = await bot.send_message(
        chat_id=uid,
        text=(f"✅ خرید دائمی سریال «{product['name']}» ثبت شد.\n"
              f"ارسال {len(episodes)} قسمت منتشرشده آغاز می‌شود. قسمت‌های آینده نیز پس از انتشار ارسال خواهند شد."),
        protect_content=uid != int(ADMIN_ID)
    )
    sent_count = 0
    for episode in episodes:
        try:
            sent = await send_stored_media(
                bot, uid, episode,
                f"{product['name']} - قسمت {_episode_display_number(episode):02d} - {episode['name']}"
            )
            log_delivery_message(uid, int(episode["id"]), sent)
            record_delivery_attempt(uid, episode, "purchase", "initial_episode_delivery", "sent", message=sent)
            log_content_delivery(uid, episode["id"], "purchase", "initial_episode_delivery")
            set_delivery_round_episode(round_id, int(episode["id"]), "sent", sent.message_id)
            sent_count += 1
            await asyncio.sleep(0.35)
        except Exception as delivery_error:
            delivery_status = "unknown" if delivery_error_is_ambiguous(delivery_error) else "failed"
            set_delivery_round_episode(round_id, int(episode["id"]), delivery_status, error=delivery_error)
            record_delivery_attempt(uid, episode, "purchase", "initial_episode_delivery", delivery_status, error=delivery_error)
            log.exception("Initial permanent-purchase episode delivery failed user=%s episode=%s",
                          user_id, episode["id"])
            db.execute("UPDATE delivery_rounds SET status='incomplete' WHERE id=?", (round_id,))
            db.commit()
            await refresh_delivery_round_admin_report(bot, round_id)
            try:
                await status_message.edit_text(
                    f"⚠️ ارسال در قسمت {_episode_display_number(episode)} متوقف شد.\n"
                    f"ارسال موفق: {sent_count} از {len(episodes)}. "
                    "دریافت کامل هنوز قابل تأیید نیست؛ قسمت‌های باقی‌مانده نیازمند پیگیری هستند."
                )
            except Exception:
                log.exception("Could not update purchase delivery status message round=%s", round_id)
            break
    log_content_delivery(uid, product["id"], "purchase", event_type)
    if sent_count == len(episodes):
        await finalize_delivery_round(bot, round_id)
        final_text = (
            f"📦 ارسال همهٔ {sent_count} قسمت سریال «{product['name']}» کامل شد.\n"
            "برای تأیید دریافت کامل، دکمهٔ زیر آخرین فایل را بزنید."
        )
    else:
        final_text = (
            f"📦 وضعیت ارسال: {sent_count} از {len(episodes)} قسمت موفق بود.\n"
            "دریافت کامل هنوز تأییدپذیر نیست و نیاز به پیگیری دارد."
        )
    try:
        await status_message.edit_text(final_text)
    except Exception:
        log.exception("Could not edit purchase delivery status message round=%s", round_id)



async def deliver_series_batch(update, context, series_id, start_index=0, round_id=None):
    """Deliver a series as one durable round, even when the user must continue in batches."""
    uid = int(update.effective_user.id)
    query = update.callback_query
    series = db.execute(
        "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
        (int(series_id),)
    ).fetchone()
    if not series:
        await query.answer("این سریال دیگر در دسترس نیست.", show_alert=True)
        return
    purchased = has_purchase_access(uid, series)
    vip = has_vip_access(uid, series)
    if not (purchased or vip):
        await query.answer("دسترسی معتبر برای دریافت این سریال ندارید.", show_alert=True)
        return
    access_type = "purchase" if purchased else "vip"
    episodes = db.execute(
        """SELECT * FROM products WHERE parent_id=? AND category='episode'
           AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL""",
        (int(series_id),)
    ).fetchall()
    episodes = sorted(episodes, key=_episode_sort_key)
    if not episodes:
        await query.answer("هنوز قسمتی برای دریافت وجود ندارد.", show_alert=True)
        return
    start_index = max(0, int(start_index))
    if round_id is None:
        round_id = create_delivery_round(uid, int(series_id), access_type,
                                         [int(ep["id"]) for ep in episodes])
    else:
        round_row = db.execute(
            "SELECT * FROM delivery_rounds WHERE id=? AND user_id=? AND series_id=?",
            (int(round_id), uid, int(series_id))
        ).fetchone()
        if not round_row or round_row["access_type"] != access_type or round_row["status"] == "acknowledged":
            await query.answer("نوبت تحویل معتبر نیست.", show_alert=True)
            return
        # Keep the episode set frozen for this round; newly published episodes
        # belong to a later round and must not invalidate an in-progress batch.
        round_episodes = db.execute(
            """SELECT p.* FROM delivery_round_episodes r
               JOIN products p ON p.id=r.episode_id
               WHERE r.round_id=? ORDER BY p.episode_number,p.id""",
            (int(round_id),)
        ).fetchall()
        if len(round_episodes) != int(round_row["expected_count"]):
            await query.answer("فهرست آرشیو این نوبت تغییر کرده است؛ برای ادامه به مدیر اطلاع دهید.", show_alert=True)
            return
        episodes = list(round_episodes)
    round_id = int(round_id)
    end_index = min(len(episodes), start_index + 8)
    sent_count = 0
    last_message_id = None
    for index in range(start_index, end_index):
        episode = episodes[index]
        round_episode = db.execute(
            "SELECT * FROM delivery_round_episodes WHERE round_id=? AND episode_id=?",
            (round_id, int(episode["id"]))
        ).fetchone()
        if not round_episode:
            await query.answer("فهرست قسمت‌های این نوبت تغییر کرده است؛ ارسال را از نو آغاز کنید.", show_alert=True)
            return
        if round_episode["status"] == "sent" and round_episode["customer_message_id"]:
            last_message_id = int(round_episode["customer_message_id"])
            continue
        try:
            sent = await send_stored_media(
                context.bot, uid, episode,
                f"{series['name']} - قسمت {_episode_display_number(episode):02d} - {episode['name']}"
            )
            log_delivery_message(uid, episode["id"], sent)
            record_delivery_attempt(uid, episode, access_type, "series_batch_download", "sent", message=sent)
            if access_type == "vip":
                record_vip_series_start(uid, int(series_id), episode["id"])
            log_content_delivery(uid, episode["id"], access_type, "series_batch_download")
            set_delivery_round_episode(round_id, int(episode["id"]), "sent", sent.message_id)
            last_message_id = int(sent.message_id)
            sent_count += 1
        except Exception as delivery_error:
            delivery_status = "unknown" if delivery_error_is_ambiguous(delivery_error) else "failed"
            set_delivery_round_episode(round_id, int(episode["id"]), delivery_status, error=delivery_error)
            record_delivery_attempt(uid, episode, access_type, "series_batch_download", delivery_status, error=delivery_error)
            log.exception("Series batch delivery failed user=%s episode=%s", uid, episode["id"])
            db.execute("UPDATE delivery_rounds SET status='incomplete' WHERE id=?", (round_id,))
            db.commit()
            await refresh_delivery_round_admin_report(context.bot, round_id)
            if delivery_status == "unknown":
                await query.edit_message_text(
                    f"⚠️ نتیجه ارسال قسمت {_episode_display_number(episode)} نامشخص است. "
                    "برای جلوگیری از ارسال تکراری، تلاش دوباره خودکار ارائه نمی‌شود؛ "
                    "این مورد در گزارش مدیر ثبت شد."
                )
            else:
                await query.edit_message_text(
                    f"⚠️ ارسال قسمت {_episode_display_number(episode)} ناموفق بود. "
                    "می‌توانید ادامه همین نوبت را دوباره امتحان کنید.",
                    reply_markup=TelegramInlineKeyboardMarkup([[
                        InlineKeyboardButton("🔄 تلاش دوباره برای ادامه",
                                             callback_data=f"download_all_{int(series_id)}_{index}_{round_id}")
                    ]])
                )
            return
        await asyncio.sleep(0.35)
    if end_index < len(episodes):
        await refresh_delivery_round_admin_report(context.bot, round_id)
        await query.edit_message_text(
            f"✅ {sent_count} قسمت در این مرحله ارسال شد. برای ادامهٔ همین نوبت، دکمه را بزنید.\n"
            f"پیشرفت: {end_index} از {len(episodes)}",
            reply_markup=TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton(
                    f"▶️ ادامه دریافت ({end_index + 1} تا {len(episodes)})",
                    callback_data=f"download_all_{int(series_id)}_{end_index}_{round_id}"
                )
            ]])
        )
        return
    finalized = await finalize_delivery_round(context.bot, round_id)
    if finalized:
        await query.edit_message_text(
            f"✅ ارسال همه {len(episodes)} قسمت سریال «{series['name']}» کامل شد.\n"
            "برای ثبت دریافت کامل، دکمهٔ زیر آخرین فایل را بزنید."
        )
    else:
        await query.edit_message_text(
            "⚠️ ارسال این نوبت هنوز کامل یا قابل تأیید نیست. لطفاً وضعیت ارسال را بررسی کنید."
        )




def queue_vip_series_entry(user_id, series_id):
    """Queue a fresh secure-link notification for a series newly selected in this VIP period."""
    db.execute(
        """INSERT INTO vip_deliveries(user_id,product_id,status,created_at)
           VALUES(?,?,'pending',?)
           ON CONFLICT(user_id,product_id) DO UPDATE SET
               status='pending',sent_at=NULL,error=NULL,retry_count=0,
               retry_at=NULL,created_at=excluded.created_at""",
        (int(user_id), int(series_id), stamp())
    )
    db.commit()


async def process_vip_delivery(context, user_id, product_id, allow_retry=True):
    """Process one persistent delivery record, rechecking entitlement before every attempt."""
    product = db.execute("SELECT * FROM products WHERE id=? AND active=1 AND category='series' AND deleted_at IS NULL", (product_id,)).fetchone()
    delivery = db.execute("SELECT * FROM vip_deliveries WHERE user_id=? AND product_id=?", (user_id, product_id)).fetchone()
    if not product or not delivery or delivery["status"] == "sent":
        return "skipped"
    # Keep pending/failed entries retryable, but never send while an admin suspension is active.
    if is_subscription_suspended(user_id) or vip_migration_access_blocked(user_id):
        return "skipped"

    # Existing catalog items are also included when a VIP subscription is activated.
    # A link is issued only while the subscription is currently valid; it is rechecked
    # again on every link open, so it stops working at expiry.
    active_selected = subscription_is_valid(user_id, now()) and vip_series_is_selected(user_id, product_id, now())
    earned_during_vip = has_vip_series_grace(user_id, product_id)
    if not active_selected and not earned_during_vip:
        db.execute("UPDATE vip_deliveries SET status='skipped',error=? WHERE user_id=? AND product_id=?",
                   ("اشتراک معتبر نیست یا سریال واجد شرایط نشده است", user_id, product_id))
        db.commit()
        return "skipped"

    db.execute("UPDATE vip_deliveries SET status='sending',last_attempt_at=? WHERE user_id=? AND product_id=?",
               (stamp(), user_id, product_id))
    db.commit()
    try:
        await send_secure_access_link(
            context.bot, user_id, product,
            f"💎 محتوای جدید ویژه مشترکان VIP\n{product['name']}", "vip"
        )
        # The series is earned when its VIP entry is delivered, not only when
        # the subscriber later opens the link. Its remaining episodes therefore
        # stay entitled after subscription expiry.
        record_vip_series_start(user_id, product_id)
        db.execute("UPDATE vip_deliveries SET status='sent',sent_at=?,error=NULL,retry_at=NULL WHERE user_id=? AND product_id=?",
                   (stamp(), user_id, product_id))
        db.commit()
        # Deliver every currently available episode for this selected VIP series
        # as one customer-confirmed round, rather than separate per-episode acknowledgements.
        existing_episodes = db.execute(
            "SELECT * FROM products WHERE parent_id=? AND category='episode' "
            "AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL",
            (int(product_id),)
        ).fetchall()
        ordered_episodes = sorted(existing_episodes, key=_episode_sort_key)
        if ordered_episodes:
            round_id = create_delivery_round(
                int(user_id), int(product_id), "vip",
                [int(episode["id"]) for episode in ordered_episodes]
            )
            for episode in ordered_episodes:
                episode_id = int(episode["id"])
                db.execute(
                    "INSERT OR IGNORE INTO vip_episode_deliveries(user_id,episode_id,status,created_at) "
                    "VALUES(?,?,'pending',?)", (int(user_id), episode_id, stamp())
                )
                db.commit()
                if not claim_episode_delivery(int(user_id), episode_id):
                    prior = db.execute(
                        "SELECT message_id FROM content_delivery_messages "
                        "WHERE user_id=? AND product_id=? AND deleted_at IS NULL "
                        "ORDER BY id DESC LIMIT 1", (int(user_id), episode_id)
                    ).fetchone()
                    if prior and prior["message_id"]:
                        set_delivery_round_episode(round_id, episode_id, "sent", int(prior["message_id"]))
                    else:
                        set_delivery_round_episode(
                            round_id, episode_id, "failed",
                            error="قسمت قبلاً در حال ارسال بوده و پیام تحویل قابل بازیابی نیست"
                        )
                    continue
                try:
                    sent_message = await send_stored_media(
                        context.bot, int(user_id), episode,
                        f"{product['name']} - قسمت {_episode_display_number(episode):02d} - {episode['name']}"
                    )
                    log_delivery_message(int(user_id), episode_id, sent_message)
                    record_delivery_attempt(
                        int(user_id), episode, "vip", "vip_series_selection", "sent", message=sent_message
                    )
                    finish_episode_delivery(int(user_id), episode_id, "sent")
                    record_vip_series_start(int(user_id), int(product_id), episode_id)
                    log_content_delivery(int(user_id), episode_id, "vip", "vip_series_selection")
                    set_delivery_round_episode(round_id, episode_id, "sent", sent_message.message_id)
                    db.execute(
                        "UPDATE vip_episode_deliveries SET status='sent',sent_at=?,error=NULL "
                        "WHERE user_id=? AND episode_id=?",
                        (stamp(), int(user_id), episode_id)
                    )
                    db.commit()
                    await asyncio.sleep(0.35)
                except Exception as episode_error:
                    episode_status = "unknown" if delivery_error_is_ambiguous(episode_error) else "failed"
                    finish_episode_delivery(int(user_id), episode_id, episode_status, episode_error)
                    set_delivery_round_episode(round_id, episode_id, episode_status, error=episode_error)
                    record_delivery_attempt(
                        int(user_id), episode, "vip", "vip_series_selection",
                        episode_status, error=episode_error
                    )
                    db.execute(
                        "UPDATE vip_episode_deliveries SET status=?,error=? "
                        "WHERE user_id=? AND episode_id=?",
                        (episode_status, str(episode_error)[:500], int(user_id), episode_id)
                    )
                    db.commit()
                    log.exception(
                        "Initial VIP series episode delivery failed user=%s episode=%s",
                        user_id, episode_id
                    )
            await finalize_delivery_round(context.bot, round_id)
        return "sent"
    except Exception as exc:
        retry_count = int(delivery["retry_count"] or 0) + 1
        retry_at = stamp(now() + timedelta(minutes=min(60, 2 ** min(retry_count, 5))))
        db.execute("UPDATE vip_deliveries SET status='failed',error=?,retry_count=?,retry_at=? WHERE user_id=? AND product_id=?",
                   (str(exc)[:500], retry_count, retry_at, user_id, product_id))
        db.commit()
        log.warning("VIP delivery failed user=%s product=%s: %s", user_id, product_id, exc)
        return "failed"


async def deliver_catalog_to_vip(context, user_id):
    """Show eligible completed and unfinished series; deliver selected series
    from episode one, with future episodes handled by the delivery ledger.
    """
    if not subscription_is_valid(user_id, now()):
        return 0, 0
    await show_vip_series_choices(context.bot, user_id)
    eligible_series = db.execute("""SELECT s.* FROM products s
        LEFT JOIN series_status st ON st.series_id=s.id
        LEFT JOIN series_completion c ON c.series_id=s.id
        WHERE s.category='series' AND s.active=1 AND s.deleted_at IS NULL
          AND (st.status IN ('ongoing','completed') OR c.series_id IS NOT NULL)
          AND EXISTS (SELECT 1 FROM products e WHERE e.parent_id=s.id
              AND e.category='episode' AND e.active=1 AND e.deleted_at IS NULL
              AND e.file_id IS NOT NULL)
        ORDER BY s.id""").fetchall()
    sent = failed = 0
    for product in eligible_series:
        if not subscription_is_valid(user_id, now()):
            break
        # Catalog reconciliation may deliver only series explicitly selected in this period.
        if not vip_series_is_selected(user_id, int(product["id"]), now()):
            continue
        record_vip_series_start(user_id, int(product["id"]), at_time=now())
        db.execute("""INSERT OR IGNORE INTO vip_deliveries
            (user_id,product_id,status,created_at) VALUES(?,?,'pending',?)""",
            (int(user_id), int(product["id"]), stamp()))
        db.commit()
        result = await process_vip_delivery(context, int(user_id), int(product["id"]))
        sent += result == "sent"
        failed += result == "failed"
    return sent, failed


async def notify_purchased_series_episode(context, user_id, series, episode):
    """Deliver one newly published episode to a permanent buyer as a confirmed round."""
    uid = int(user_id)
    if not claim_episode_delivery(uid, int(episode["id"])):
        return "skipped"
    try:
        await send_episode_delivery_round(
            context.bot, uid, series, episode, "purchase", "new_episode_notification",
            caption=(f"🔔 قسمت جدید سریال خریداری‌شده شما منتشر شد.\n"
                     f"سریال: {series['name']}\n"
                     f"قسمت جدید: {_episode_display_number(episode):02d} - {episode['name']}")
        )
        finish_episode_delivery(uid, int(episode["id"]), "sent")
        return "sent"
    except Exception as exc:
        finish_episode_delivery(
            uid, int(episode["id"]),
            "unknown" if delivery_error_is_ambiguous(exc) else "failed", exc
        )
        log.exception("Permanent-purchase episode notification failed user=%s episode=%s",
                      user_id, episode["id"])
        return "unknown" if delivery_error_is_ambiguous(exc) else "failed"




async def deliver_new_content_to_active_vips(context, product_id, notify_admin=True, target_user_id=None):
    """Grant active VIP users access to a newly published series or episode."""
    published = db.execute(
        "SELECT * FROM products WHERE id=? AND active=1 AND deleted_at IS NULL",
        (product_id,)
    ).fetchone()
    if not published:
        return
    # Legacy series with no explicit status are never auto-entitled by inference.
    parent_for_status = (db.execute("SELECT id FROM products WHERE id=? AND category='series'", (published["parent_id"],)).fetchone()
                         if published["category"] == "episode" else published)
    # A newly published episode proves that an unclassified legacy series is
    # ongoing now. Classify it before eligibility checks so active VIP users
    # can earn the whole series and receive a backfill from episode one.
    # Explicitly completed series are never reopened by this inference.
    if (published["category"] == "episode" and published["file_id"] and parent_for_status
            and get_series_status(int(parent_for_status["id"])) is None):
        reopen_series(int(parent_for_status["id"]))
    parent_status = get_series_status(int(parent_for_status["id"])) if parent_for_status else None
    # Publishing a new episode resumes a title that was waiting for continuation.
    if (published["category"] == "episode" and published["file_id"] and parent_for_status
            and parent_status == "waiting"):
        set_series_ongoing(int(parent_for_status["id"]))
        parent_status = "ongoing"
    explicit_ongoing = bool(parent_for_status and parent_status == "ongoing")
    published_at = parse_date(published["published_at"]) if published["published_at"] else now()
    if published["category"] == "episode":
        product = db.execute(
            "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (published["parent_id"],)
        ).fetchone()
        if not published["file_id"]:
            log.warning("VIP episode publication has no file_id: %s", product_id)
            return
        if not product:
            log.warning("VIP episode publication has no active parent series: %s", product_id)
            return
        notice_name = f"{product['name']} - {published['name']}"
    else:
        product = published
        if product["category"] != "series":
            return
        notice_name = product["name"]

    active_subscribers = db.execute(
        "SELECT user_id FROM vip_subscription_periods WHERE start_date<=? AND end_date>? "
        "UNION SELECT user_id FROM subscriptions WHERE status='active' AND start_date<=? AND end_date>?",
        (stamp(published_at), stamp(published_at), stamp(published_at), stamp(published_at))
    ).fetchall()
    eligible_set = {int(row["user_id"]) for row in active_subscribers}
    # Permanent series buyers receive a fresh catalog link whenever a new
    # episode is published, even if they have no active VIP subscription.
    if published["category"] == "episode":
        eligible_set.update(int(row["user_id"]) for row in db.execute(
            "SELECT DISTINCT user_id FROM orders WHERE product_id=? AND status='approved'",
            (int(product["id"]),)
        ).fetchall())
    # A series earned during a valid subscription must continue to its final
    # episode even if that subscription has since expired.
    if published["category"] == "episode":
        eligible_set.update(int(row["user_id"]) for row in db.execute(
            "SELECT user_id FROM vip_series_progress WHERE series_id=? "
            "UNION SELECT user_id FROM vip_series_period_progress WHERE series_id=?",
            (int(product["id"]), int(product["id"]))
        ).fetchall())
    if target_user_id is not None:
        eligible_set.intersection_update({int(target_user_id)})
    eligible_ids = sorted(eligible_set)
    subscribers = [{"user_id": uid} for uid in eligible_ids]
    sent = failed = 0
    for row in subscribers:
        user_id = row["user_id"]
        # Permanent purchases are independent of VIP migration review.
        if has_purchase_access(user_id, product):
            if published["category"] == "episode":
                result = await notify_purchased_series_episode(
                    context, user_id, product, published
                )
                sent += result == "sent"
                failed += result == "failed"
            continue
        # Raw period and grace ledgers must not bypass a review that blocks VIP access.
        if vip_migration_access_blocked(user_id):
            continue
        currently_vip = subscription_is_valid(user_id, now())
        # Determine entitlement at the content's publication time, not at retry
        # time. A delayed callback/retry must not erase an entitlement earned
        # while the subscriber's VIP period was active.
        eligible_at_publish = (current_vip_period(user_id, published_at) is not None
                               or subscription_is_valid(user_id, published_at))
        grace_entitled = has_vip_series_grace(user_id, product["id"])
        earned_in_period = eligible_at_publish and vip_series_earned_in_active_period(
            user_id, product["id"], published_at
        )
        selected_now = currently_vip and vip_series_is_selected(user_id, product["id"], now())
        auto_eligible_at_publish = bool(
            eligible_at_publish and parent_for_status
            and vip_series_auto_eligible(user_id, int(parent_for_status["id"]), published_at)
        )
        auto_new_series = published["category"] == "series" and auto_eligible_at_publish
        if published["category"] == "episode" and not auto_eligible_at_publish:
            earned_in_period = False
        if not auto_new_series and not selected_now and not grace_entitled and not earned_in_period:
            continue
        if is_subscription_suspended(user_id):
            # Preserve content earned during a valid period, but never send a
            # link or media while the administrator's suspension is active.
            if published["category"] == "series" and auto_new_series:
                record_vip_series_start(user_id, product["id"], at_time=published_at)
                db.execute(
                    "INSERT OR IGNORE INTO vip_deliveries(user_id,product_id,status,created_at) "
                    "VALUES(?,?,'pending',?)",
                    (user_id, int(product["id"]), stamp(published_at))
                )
                db.commit()
            elif published["category"] == "episode":
                if earned_in_period:
                    record_vip_series_start(
                        user_id, product["id"], published["id"], at_time=published_at
                    )
                db.execute(
                    "INSERT OR IGNORE INTO vip_episode_deliveries(user_id,episode_id,status,created_at) "
                    "VALUES(?,?,'pending',?)",
                    (user_id, int(published["id"]), stamp())
                )
                db.commit()
            continue
        # The first qualifying episode of an older ongoing series earns the
        # whole series: backfill every available episode from episode one,
        # then future episodes continue through the post-expiry grace ledger.
        if published["category"] == "episode" and earned_in_period and not grace_entitled:
            record_vip_series_start(user_id, product["id"], published["id"], at_time=published_at)
            db.execute("""INSERT OR IGNORE INTO vip_deliveries
                (user_id,product_id,status,created_at) VALUES(?,?,'pending',?)""",
                (int(user_id), int(product["id"]), stamp(published_at)))
            db.commit()
            result = await process_vip_delivery(context, int(user_id), int(product["id"]))
            sent += result == "sent"
            failed += result == "failed"
            continue
        if earned_in_period:
            record_vip_series_start(user_id, product["id"],
                                    published["id"] if published["category"] == "episode" else None,
                                    at_time=published_at)
        if auto_new_series and published["category"] == "series":
            record_vip_series_start(user_id, product["id"], at_time=published_at)
        existing = db.execute("SELECT * FROM vip_deliveries WHERE user_id=? AND product_id=?",
                              (user_id, product["id"])).fetchone()
        if published["category"] == "episode":
            # Per-user/per-episode ledger prevents duplicate sends when upload
            # callbacks, retries, or webhook handling run more than once.
            episode_delivery = db.execute(
                "SELECT status FROM vip_episode_deliveries WHERE user_id=? AND episode_id=?",
                (user_id, int(published["id"]))
            ).fetchone()
            if episode_delivery and episode_delivery["status"] in ("sent", "sending"):
                continue
            db.execute(
                "INSERT OR IGNORE INTO vip_episode_deliveries(user_id,episode_id,status,created_at) VALUES(?,?,'pending',?)",
                (user_id, int(published["id"]), stamp())
            )
            db.execute(
                "UPDATE vip_episode_deliveries SET status='sending',last_attempt_at=?,error=NULL WHERE user_id=? AND episode_id=?",
                (stamp(), user_id, int(published["id"]))
            )
            db.commit()
            access_type = "purchase" if has_purchase_access(user_id, product) else "vip"
            try:
                delivered = await send_episode_delivery_round(
                    context.bot, user_id, product, published, access_type,
                    "new_episode_auto_delivery",
                    caption=f"💎 قسمت جدید سریال | {product['name']} - قسمت {_episode_display_number(published):02d} - {published['name']}"
                )
                db.execute(
                    "UPDATE vip_episode_deliveries SET status='sent',sent_at=?,error=NULL WHERE user_id=? AND episode_id=?",
                    (stamp(), user_id, int(published["id"]))
                )
                db.commit()
                sent += 1
            except Exception as exc:
                db.execute(
                    "UPDATE vip_episode_deliveries SET status='failed',error=? WHERE user_id=? AND episode_id=?",
                    (str(exc)[:500], user_id, int(published["id"]))
                )
                db.commit()
                log.exception("VIP/grace new episode auto-delivery failed user=%s episode=%s", user_id, published["id"])
                failed += 1
            continue
        if existing and existing["status"] == "sent":
            continue
        db.execute("""INSERT OR IGNORE INTO vip_deliveries
            (user_id,product_id,status,created_at) VALUES(?,?, 'pending', ?)""",
            (user_id, product["id"], stamp(published_at)))
        db.commit()
        result = await process_vip_delivery(context, user_id, product["id"])
        sent += result == "sent"
        failed += result == "failed"
    log.info("VIP delivery queued product=%s eligible=%s sent=%s failed=%s", product["id"], len(subscribers), sent, failed)
    if notify_admin:
        try:
            await context.bot.send_message(ADMIN_ID,
                f"گزارش انتشار VIP: {notice_name}\nواجد شرایط: {len(subscribers)}\nارسال موفق: {sent}\nناموفق/در صف تلاش مجدد: {failed}")
        except Exception:
            log.warning("Could not send VIP delivery summary to admin")
    return {"eligible": len(subscribers), "sent": sent, "failed": failed}


async def retry_vip_deliveries(context: ContextTypes.DEFAULT_TYPE):
    """Retry pending deliveries; expired users may receive only series already earned during VIP."""
    rows = db.execute("""SELECT user_id,product_id FROM vip_deliveries
        WHERE status IN ('pending','failed') AND retry_count < 8
        AND (retry_at IS NULL OR retry_at<=?) ORDER BY created_at LIMIT 50""", (stamp(),)).fetchall()
    for row in rows:
        await process_vip_delivery(context, row["user_id"], row["product_id"])
    episode_rows = db.execute(
        "SELECT user_id,episode_id FROM vip_episode_deliveries WHERE status IN ('pending','failed') "
        "ORDER BY created_at LIMIT 50"
    ).fetchall()
    for row in episode_rows:
        await deliver_new_content_to_active_vips(
            context, int(row["episode_id"]), notify_admin=False, target_user_id=int(row["user_id"])
        )


async def resend_vip_content(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, product_id: int):
    """Recover a VIP link for an active series while the subscription is valid."""
    product = db.execute("SELECT * FROM products WHERE id=? AND active=1 AND deleted_at IS NULL AND category='series'",
                         (product_id,)).fetchone()
    if is_subscription_suspended(user_id) or vip_migration_access_blocked(user_id) or not product or not ((subscription_is_valid(user_id, now()) and vip_series_is_selected(user_id, product_id, now())) or has_vip_series_grace(user_id, product_id)):
        await update.callback_query.message.reply_text("برای دریافت این محتوا، اشتراک VIP معتبر یا حق ادامه سریالِ واجد شرایط لازم است.")
        return
    if product["category"] == "series":
        has_episodes = db.execute("SELECT 1 FROM products WHERE parent_id=? AND category='episode' AND active=1 AND deleted_at IS NULL AND file_id IS NOT NULL LIMIT 1",
                                  (product_id,)).fetchone()
        if not has_episodes:
            await update.callback_query.message.reply_text("هنوز قسمتی برای این سریال ثبت نشده است.")
            return
    try:
        await send_secure_access_link(context.bot, user_id, product,
            f"🔄 لینک اختصاصی VIP\n{product['name']}", "vip")
        db.execute("""INSERT INTO vip_deliveries(user_id,product_id,status,created_at,sent_at)
            VALUES(?,?,'sent',?,?) ON CONFLICT(user_id,product_id) DO UPDATE SET
            status='sent',sent_at=excluded.sent_at,error=NULL,retry_at=NULL,
            resend_count=vip_deliveries.resend_count+1""",
            (user_id, product_id, stamp(), stamp()))
        db.commit()
        log_content_delivery(user_id, product_id, "vip", "resend_link")
        await update.callback_query.message.reply_text("✅ لینک اختصاصی دوباره ارسال شد؛ دسترسی این سریال طبق شرایط اشتراک تا پایان قسمت‌های واجد شرایط ادامه دارد.")
    except Exception as exc:
        log.exception("VIP link resend failed user=%s product=%s", user_id, product_id)
        await update.callback_query.message.reply_text("ارسال لینک مجدد فعلاً ناموفق بود؛ کمی بعد دوباره تلاش کنید.")


def _norm_search_text(value):
    """Normalize Persian/Arabic variants and digits so customer search is forgiving."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("\u064a", "\u06cc").replace("\u0643", "\u06a9").replace("\u200c", " ")
    text = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    return " ".join(text.lower().split())


def customer_search_users(query, limit=10):
    """Read-only partial search over username and first/last name. Returns (rows, total)."""
    needle = _norm_search_text(str(query or "").lstrip("@"))
    if len(needle) < 2:
        return [], 0
    matches = []
    for row in db.execute("SELECT id,username,created,first_name,last_name FROM users ORDER BY id").fetchall():
        first, last = row["first_name"] or "", row["last_name"] or ""
        haystacks = (
            _norm_search_text(row["username"]),
            _norm_search_text(f"{first} {last}"),
            _norm_search_text(f"{last} {first}"),
        )
        if any(needle in h for h in haystacks if h):
            matches.append(row)
    return matches[:limit], len(matches)


def customer_user_row_from_ledgers(user_id):
    """Build a read-only customer row for someone who has records but no users-table row."""
    uid = int(user_id)
    stamps = []
    for sql in (
        "SELECT MIN(created) FROM orders WHERE user_id=?",
        "SELECT MIN(created) FROM payment_receipts WHERE user_id=?",
        "SELECT MIN(created_at) FROM vip_subscription_periods WHERE user_id=?",
        "SELECT MIN(start_date) FROM subscriptions WHERE user_id=?",
    ):
        value = db.execute(sql, (uid,)).fetchone()[0]
        if value:
            stamps.append(value)
    if not stamps:
        return None
    return {"id": uid, "username": None, "created": min(stamps), "first_name": None, "last_name": None}


def _format_customer_candidates(rows, total):
    lines = []
    for r in rows:
        name = " ".join(x for x in (r["first_name"], r["last_name"]) if x) or "بدون نام"
        lines.append(f"{name} | @{r['username'] or 'بدون نام کاربری'} | شناسه {r['id']}")
    text = "\n".join(lines)
    if total > len(rows):
        text += f"\n… و {total - len(rows)} مورد دیگر؛ عبارت جست‌وجو را دقیق‌تر کنید."
    return text


async def render_customer_history(message, user_id, offset=0):
    """Render a complete, paginated timeline from the canonical customer ledgers."""
    uid = int(user_id)
    page_size = 12
    event_sql = """
        SELECT event_at,event_kind,item_id,status,detail,amount FROM (
            SELECT o.created AS event_at,'سفارش' AS event_kind,o.id AS item_id,
                   o.status AS status,
                   CASE WHEN o.product_id<0
                        THEN 'اشتراک VIP ' || ABS(o.product_id) || ' ماه'
                        ELSE COALESCE(p.name,'سریال حذف‌شده') END AS detail,
                   o.amount AS amount
            FROM orders o LEFT JOIN products p ON p.id=o.product_id WHERE o.user_id=?
            UNION ALL
            SELECT r.created,'رسید',r.id,r.status,
                   COALESCE(r.receipt_type,'نوع نامشخص') || ' | سفارش #' || r.order_id,
                   r.amount
            FROM payment_receipts r WHERE r.user_id=?
            UNION ALL
            SELECT v.created_at,'دوره VIP',v.id,'ثبت‌شده',
                   v.start_date || ' تا ' || v.end_date || ' | سهمیه ' || v.quota_total,
                   NULL
            FROM vip_subscription_periods v WHERE v.user_id=?
            UNION ALL
            SELECT x.selected_at,'انتخاب VIP',x.id,'قطعی',
                   COALESCE(p.name,'سریال حذف‌شده') || ' | دوره #' || x.period_id,
                   NULL
            FROM vip_period_selections x LEFT JOIN products p ON p.id=x.series_id WHERE x.user_id=?
            UNION ALL
            SELECT x.selected_at,'انتخاب VIP قدیمی',x.id,'قطعی',
                   COALESCE(p.name,'سریال حذف‌شده') || ' | دوره #' || x.period_id,
                   NULL
            FROM vip_series_selections x LEFT JOIN products p ON p.id=x.series_id
            WHERE x.user_id=? AND NOT EXISTS (
                SELECT 1 FROM vip_period_selections y
                WHERE y.user_id=x.user_id AND y.series_id=x.series_id AND y.period_id=x.period_id)
            UNION ALL
            SELECT d.attempted_at,'تلاش تحویل',d.id,d.status,
                   COALESCE(p.name,'قسمت حذف‌شده') || ' | ' || d.access_type || ' | ' ||
                   d.event_type || ' | ' || COALESCE(d.error_text,''),
                   NULL
            FROM delivery_attempts d LEFT JOIN products p ON p.id=d.product_id WHERE d.user_id=?
            UNION ALL
            SELECT COALESCE(d.last_attempt_at,d.created_at),'وضعیت فعلی تحویل قسمت',d.episode_id,d.status,
                   COALESCE(p.name,'قسمت حذف‌شده') || ' | سریال #' || COALESCE(p.parent_id,0) ||
                   ' | ' || COALESCE(d.error,''),
                   NULL
            FROM vip_episode_deliveries d LEFT JOIN products p ON p.id=d.episode_id WHERE d.user_id=?
            UNION ALL
            SELECT COALESCE(d.last_attempt_at,d.sent_at,d.created_at),'وضعیت دسترسی سریال VIP',d.product_id,d.status,
                   COALESCE(p.name,'سریال حذف‌شده') || ' | ' || COALESCE(d.error,''),
                   NULL
            FROM vip_deliveries d LEFT JOIN products p ON p.id=d.product_id WHERE d.user_id=?
            UNION ALL
            SELECT a.acknowledged_at,'تأیید دریافت',a.id,'تأیید مشتری',
                   COALESCE(p.name,'قسمت حذف‌شده') || ' | پیام #' || a.message_id,
                   NULL
            FROM delivery_acknowledgements a LEFT JOIN products p ON p.id=a.product_id WHERE a.user_id=?
            UNION ALL
            SELECT l.created,'رویداد مدیریتی',l.id,l.action,COALESCE(l.details,''),
                   NULL
            FROM admin_logs l WHERE l.details LIKE ?
        ) AS customer_events
    """
    params = (uid, uid, uid, uid, uid, uid, uid, uid, uid, f"%user={uid}%")
    total = int(db.execute("SELECT COUNT(*) FROM (" + event_sql + ")", params).fetchone()[0])
    rows = db.execute(
        event_sql + " ORDER BY event_at DESC,item_id DESC LIMIT ? OFFSET ?",
        (*params, page_size, max(0, int(offset)))
    ).fetchall()
    page = max(1, max(0, int(offset)) // page_size + 1)
    pages = max(1, (total + page_size - 1) // page_size)
    lines = [
        f"📚 تاریخچه کامل مشتری {uid}",
        f"صفحه {page} از {pages} | مجموع رویدادها: {total}",
        "ترتیب: جدیدترین رویداد در ابتدا",
        ""
    ]
    for row in rows:
        amount = f" | مبلغ: {money(row['amount'])}" if row["amount"] is not None else ""
        detail = " ".join(str(row["detail"] or "").split())
        lines.append(
            f"{format_jalali_datetime(row['event_at'])} | {row['event_kind']} #{row['item_id']} | "
            f"{row['status']}{amount}\n{detail[:220]}"
        )
    if not rows:
        lines.append("برای این مشتری رویدادی در دفترهای ثبت‌شده پیدا نشد.")
    buttons = []
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"customer_history_{uid}_{max(0, offset-page_size)}"))
    if offset + page_size < total:
        nav.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"customer_history_{uid}_{offset+page_size}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("🔎 بازگشت به جست‌وجوی مشتری", callback_data="customer_lookup")])
    buttons.append([
        InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
        InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
        InlineKeyboardButton("🔙 بازگشت", callback_data="back")
    ])
    text_value = "\n".join(lines)
    try:
        await message.edit_text(text_value, reply_markup=TelegramInlineKeyboardMarkup(buttons))
    except Exception as exc:
        if "message is not modified" not in str(exc).lower():
            await message.reply_text(text_value, reply_markup=TelegramInlineKeyboardMarkup(buttons))


def mark_stale_episode_deliveries_unknown(minutes=15):
    """Reconcile known successes; mark only unverifiable interrupted sends unknown."""
    cutoff = stamp(now() - timedelta(minutes=max(1, int(minutes))))
    db.execute(
        "UPDATE vip_episode_deliveries SET status='sent',sent_at=COALESCE(sent_at,?),error=NULL "
        "WHERE status='sending' AND ("
        "EXISTS(SELECT 1 FROM delivery_attempts a WHERE a.user_id=vip_episode_deliveries.user_id "
        "AND a.product_id=vip_episode_deliveries.episode_id AND a.status IN ('sent','confirmed')) "
        "OR EXISTS(SELECT 1 FROM content_delivery_messages m WHERE m.user_id=vip_episode_deliveries.user_id "
        "AND m.product_id=vip_episode_deliveries.episode_id))",
        (stamp(),)
    )
    cur = db.execute(
        "UPDATE vip_episode_deliveries SET status='unknown',"
        "error=COALESCE(error,'نتیجه ارسال تلگرام پس از توقف فرایند قابل احراز نیست؛ بررسی دستی لازم است') "
        "WHERE status='sending' AND last_attempt_at IS NOT NULL AND last_attempt_at<=? "
        "AND NOT EXISTS(SELECT 1 FROM delivery_attempts a WHERE a.user_id=vip_episode_deliveries.user_id "
        "AND a.product_id=vip_episode_deliveries.episode_id AND a.status IN ('sent','confirmed')) "
        "AND NOT EXISTS(SELECT 1 FROM content_delivery_messages m WHERE m.user_id=vip_episode_deliveries.user_id "
        "AND m.product_id=vip_episode_deliveries.episode_id)",
        (cutoff,)
    )
    db.commit()
    return max(0, int(cur.rowcount or 0))




async def show_failed_deliveries(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    rows = db.execute("""SELECT * FROM (
        SELECT d.user_id,d.product_id AS content_id,d.error,d.retry_count,p.name,
               'سریال' AS kind,d.status,d.created_at
        FROM vip_deliveries d JOIN products p ON p.id=d.product_id
        WHERE d.status IN ('failed','pending','unknown')
        UNION ALL
        SELECT d.user_id,d.episode_id AS content_id,d.error,0 AS retry_count,p.name,
               'قسمت' AS kind,d.status,d.created_at
        FROM vip_episode_deliveries d JOIN products p ON p.id=d.episode_id
        WHERE d.status IN ('failed','pending','unknown')
    ) ORDER BY created_at DESC LIMIT 50""").fetchall()
    attempts = db.execute(
        "SELECT id,user_id,product_id,access_type,error_text FROM delivery_attempts "
        "WHERE status='failed' ORDER BY attempted_at DESC LIMIT 25"
    ).fetchall()
    if not rows and not attempts:
        await update.callback_query.edit_message_text(
            "کنترل ارسال\n\nدر حال حاضر موردی برای بررسی یا ارسال مجدد وجود ندارد.",
            reply_markup=TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
                InlineKeyboardButton("🔙 بازگشت", callback_data="back")
            ]])
        )
        return
    status_labels = {
        "failed": "ناموفق",
        "pending": "در انتظار",
        "unknown": "نامشخص؛ نیازمند بررسی دستی",
    }
    lines = [
        "کنترل ارسال",
        "موارد زیر به بررسی نیاز دارند.",
        "برای هر مورد، دکمه ارسال مجدد همان ردیف را انتخاب کنید.",
        "",
        f"تعداد موارد: {len(rows) + len(attempts)}",
        "",
    ]
    buttons = []
    for r in rows:
        status = str(r["status"] or "pending")
        lines.append(
            f"کاربر {r['user_id']} | {r['kind']} {r['name']} | "
            f"وضعیت: {status_labels.get(status, status)} | "
            f"{str(r['error'] or 'بدون شرح خطا')[:100]}"
        )
        if r["kind"] == "قسمت" and status in ("unknown", "failed"):
            buttons.append([InlineKeyboardButton(
                f"🔁 ارسال مجدد قسمت برای کاربر {r['user_id']} (#{r['content_id']})",
                callback_data=f"retry_unknown_episode_{int(r['user_id'])}_{int(r['content_id'])}"
            )])
    for attempt in attempts:
        product = db.execute("SELECT name FROM products WHERE id=?", (int(attempt["product_id"]),)).fetchone()
        name = product["name"] if product else f"محتوا #{attempt['product_id']}"
        lines.append(
            f"❌ تلاش #{attempt['id']} | کاربر {attempt['user_id']} | "
            f"{name} | {str(attempt['error_text'] or 'خطا')[:80]}"
        )
        buttons.append([InlineKeyboardButton(
            f"🔁 تلاش مجدد #{attempt['id']}", callback_data=f"retry_delivery_attempt_{int(attempt['id'])}"
        )])
    buttons.append([
        InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
        InlineKeyboardButton("🔙 بازگشت", callback_data="back")
    ])
    await update.callback_query.edit_message_text(
        clean_user_message_text("\n".join(lines)),
        reply_markup=TelegramInlineKeyboardMarkup(buttons)
    )


async def retry_all_failed(context: ContextTypes.DEFAULT_TYPE):
    # Interrupted Telegram sends become unknown and are never retried automatically.
    mark_stale_episode_deliveries_unknown()
    rows = db.execute("SELECT user_id,product_id FROM vip_deliveries WHERE status IN ('pending','failed') AND retry_count<8 ORDER BY created_at LIMIT 100").fetchall()
    for row in rows:
        await process_vip_delivery(context, row["user_id"], row["product_id"])
    episode_rows = db.execute(
        "SELECT user_id,episode_id FROM vip_episode_deliveries WHERE status IN ('pending','failed') ORDER BY created_at LIMIT 100"
    ).fetchall()
    for row in episode_rows:
        await deliver_new_content_to_active_vips(
            context, int(row["episode_id"]), notify_admin=False, target_user_id=int(row["user_id"])
        )


def _jalali_to_gregorian(jy, jm, jd):
    jy += 1595
    days = -355668 + 365 * jy + (jy // 33) * 8 + ((jy % 33 + 3) // 4) + jd
    if jm < 7:
        days += (jm - 1) * 31
    else:
        days += (jm - 7) * 30 + 186
    gy = 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        gy += 100 * ((days - 1) // 36524)
        days = (days - 1) % 36524
        if days >= 365: days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    import calendar
    leap = calendar.isleap(gy)
    month_days = [31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    gm = 1
    while gm <= 12 and gd > month_days[gm-1]:
        gd -= month_days[gm-1]; gm += 1
    return datetime(gy, gm, gd, tzinfo=timezone.utc)


def _gregorian_to_jalali(gy, gm, gd):
    """Convert a Gregorian date to Jalali without changing the stored timestamp."""
    g_days = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 - 80 + gd + g_days[gm - 1])
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def _as_datetime(value):
    if isinstance(value, datetime):
        # Treat naive timestamps as UTC so display output never depends on the host timezone.
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if value is None or str(value).strip() == "":
        return None
    try:
        return parse_date(str(value))
    except (TypeError, ValueError):
        return None


def _persian_digits(value):
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def format_jalali_date(value):
    """Format a UTC timestamp as a Persian-digit Jalali date in Iran local time."""
    dt = _as_datetime(value)
    if dt is None:
        return "—"
    # Iran has observed UTC+03:30 year-round since 2023. Use an explicit
    # offset so display dates do not depend on the hosting server timezone.
    dt = dt.astimezone(timezone(timedelta(hours=3, minutes=30)))
    jy, jm, jd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    return _persian_digits(f"{jy:04d}/{jm:02d}/{jd:02d}")


def format_jalali_datetime(value):
    """Format a UTC timestamp as Jalali date and 24-hour Iran local time."""
    dt = _as_datetime(value)
    if dt is None:
        return "—"
    dt = dt.astimezone(timezone(timedelta(hours=3, minutes=30)))
    jy, jm, jd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    return _persian_digits(f"{jy:04d}/{jm:02d}/{jd:02d} {dt.hour:02d}:{dt.minute:02d}")


def _receipt_date_bound(value, end=False):
    value = str(value or '').strip().translate(str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩','01234567890123456789')).replace('-', '/').replace('.', '/')
    parts = value.split('/')
    if len(parts) != 3: raise ValueError('فرمت تاریخ باید YYYY/MM/DD باشد.')
    a, b, c = map(int, parts)
    if a >= 1300:
        dt = _jalali_to_gregorian(a, b, c)
    else:
        dt = datetime(a, b, c, tzinfo=timezone.utc)
    if end: dt = dt + timedelta(days=1) - timedelta(microseconds=1)
    return dt.isoformat()


def _receipt_filters(context):
    return context.user_data.setdefault('receipt_filters', {})


async def render_receipt_archive(message, context, edit=False):
    """Render every archived receipt in manageable pages; filters never restrict receipt type."""
    f = _receipt_filters(context)
    where = ['o.receipt_file_id IS NOT NULL', "TRIM(o.receipt_file_id) <> ''"]
    args = []
    if f.get('customer'):
        term = f['customer']
        where.append('(CAST(o.user_id AS TEXT)=? OR COALESCE(u.username,\'\') LIKE ?)')
        args.extend([term, '%' + term.lstrip('@') + '%'])
    if f.get('start'):
        where.append('o.created >= ?'); args.append(f['start'])
    if f.get('end'):
        where.append('o.created <= ?'); args.append(f['end'])
    if f.get('amount'):
        where.append('o.amount = ?'); args.append(int(f['amount']))
    if f.get('status'):
        where.append('o.status = ?'); args.append(f['status'])

    where_sql = ' AND '.join(where)
    total = db.execute(
        "SELECT COUNT(*) FROM payment_receipts o LEFT JOIN users u ON u.id=o.user_id WHERE " + where_sql,
        args
    ).fetchone()[0]
    page_size = 15
    total_pages = max(1, (int(total) + page_size - 1) // page_size)
    page = max(0, min(int(context.user_data.get('receipt_archive_page', 0)), total_pages - 1))
    context.user_data['receipt_archive_page'] = page
    sql = ("SELECT o.order_id AS id,o.user_id,o.amount,o.status,o.created,o.receipt_type,"
           "o.receipt_file_id,u.username FROM payment_receipts o "
           "LEFT JOIN users u ON u.id=o.user_id WHERE " + where_sql +
           " ORDER BY o.order_id DESC LIMIT ? OFFSET ?")
    rows = db.execute(sql, args + [page_size, page * page_size]).fetchall()
    status_names = {'pending':'در انتظار', 'approved':'تأییدشده', 'rejected':'ردشده'}
    lines = [f'🧾 آرشیو کامل رسیدهای پرداخت | صفحه {page + 1} از {total_pages}',
             f'تعداد رسیدهای منطبق با فیلتر: {total}']
    if not rows:
        lines.append('رسیدی با این فیلترها پیدا نشد.')
    buttons=[]
    for r in rows:
        who = ('@'+r['username']) if r['username'] else str(r['user_id'])
        receipt_kind = 'سند' if r['receipt_type'] == 'document' else ('تصویر' if r['receipt_type'] == 'photo' else str(r['receipt_type'] or 'نوع نامشخص'))
        lines.append(f"\n#{r['id']} | {who} | {money(r['amount'])}\n{status_names.get(r['status'],r['status'])} | {receipt_kind} | {format_jalali_datetime(r['created'])}")
        buttons.append([
            InlineKeyboardButton(f"👁 رسید #{r['id']} | {r['user_id']}", callback_data=f"receipt_view_{r['id']}"),
            InlineKeyboardButton("🗑 حذف سفارش و رسید", callback_data=f"receipt_delete_{r['id']}")
        ])
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton('⬅️ صفحه قبل', callback_data=f'receipt_page_{page - 1}'))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton('صفحه بعد ➡️', callback_data=f'receipt_page_{page + 1}'))
    if nav:
        buttons.append(nav)
    buttons += [
        [InlineKeyboardButton('🔎 فیلتر مشتری (نام کاربری/شناسه)', callback_data='receipt_filter_customer')],
        [InlineKeyboardButton('📅 بازه تاریخ شمسی', callback_data='receipt_filter_dates'), InlineKeyboardButton('💰 فیلتر مبلغ', callback_data='receipt_filter_amount')],
        [InlineKeyboardButton('📌 وضعیت', callback_data='receipt_filter_status'), InlineKeyboardButton('♻️ پاک‌کردن فیلترها', callback_data='receipt_filter_clear')],
        [
            InlineKeyboardButton('🏠 منوی اصلی', callback_data='home'),
            InlineKeyboardButton('⚙️ پنل مدیریت', callback_data='admin'),
            InlineKeyboardButton('🔙 بازگشت', callback_data='back'),
        ]
    ]
    markup=TelegramInlineKeyboardMarkup(buttons)
    if edit:
        try: await message.edit_text(clean_user_message_text('\n'.join(lines)), reply_markup=markup)
        except Exception: await message.reply_text(clean_user_message_text('\n'.join(lines)), reply_markup=markup)
    else: await message.reply_text(clean_user_message_text('\n'.join(lines)), reply_markup=markup)

def delete_archived_order_and_receipt(order_id, admin_id):
    """Atomically remove one archived receipt/order and repair its linked VIP entitlement."""
    oid = int(order_id)
    row = db.execute(
        "SELECT id,user_id,product_id,amount,status,created FROM orders WHERE id=?", (oid,)
    ).fetchone()
    receipt_row = db.execute(
        "SELECT order_id,user_id,amount,product_id,status,created FROM payment_receipts WHERE order_id=?", (oid,)
    ).fetchone()
    if not row and not receipt_row:
        return None

    source = row or receipt_row
    counted_in_sales = bool(row and row["status"] == "approved")
    sales_deduction = int(row["amount"]) if counted_in_sales else 0
    try:
        db.execute("SAVEPOINT admin_receipt_delete")
        db.execute("DELETE FROM orders WHERE id=?", (oid,))
        db.execute("DELETE FROM payment_receipts WHERE order_id=?", (oid,))
        vip_product_id = int(row["product_id"]) if row else int(receipt_row["product_id"] or 0)
        vip_order_status = row["status"] if row else receipt_row["status"]
        deleted_user = int(source["user_id"])
        period = db.execute(
            "SELECT id FROM vip_subscription_periods WHERE order_id=? AND user_id=?",
            (oid, deleted_user)
        ).fetchone()
        # A linked VIP period is definitive even for legacy orphan receipts
        # whose product_id could not be backfilled after their order was removed.
        if (vip_product_id < 0 or period) and vip_order_status == "approved":
            if period:
                period_id = int(period["id"])
                db.execute("DELETE FROM vip_period_selections WHERE period_id=?", (period_id,))
                db.execute("DELETE FROM vip_series_selections WHERE period_id=?", (period_id,))
                db.execute("DELETE FROM vip_series_period_progress WHERE period_id=?", (period_id,))
                db.execute("DELETE FROM vip_subscription_periods WHERE id=?", (period_id,))

            other_vip_orders = db.execute(
                "SELECT COUNT(*) FROM orders WHERE user_id=? AND product_id<0 AND status='approved'",
                (deleted_user,)
            ).fetchone()[0]
            manual_rows = db.execute(
                "SELECT details FROM admin_logs WHERE action='manual_vip_grant' AND details LIKE ?",
                (f"user={deleted_user},%",)
            ).fetchall()
            manual_active = False
            for manual_row in manual_rows:
                match = re.search(r"(?:^|[,; ])end=([^,; ]+)", str(manual_row["details"] or ""))
                if match:
                    try:
                        if parse_date(match.group(1)) > now():
                            manual_active = True
                            break
                    except (TypeError, ValueError):
                        continue

            if not other_vip_orders and not manual_active:
                db.execute("DELETE FROM subscriptions WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_series_progress WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_series_period_progress WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_deliveries WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_episode_deliveries WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_period_selections WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_series_selections WHERE user_id=?", (deleted_user,))
                db.execute("DELETE FROM vip_subscription_periods WHERE user_id=?", (deleted_user,))
            elif other_vip_orders:
                # Preserve every remaining purchase period exactly as recorded.
                # Never move an expired period forward or turn an old purchase
                # into fresh VIP time merely because another receipt was deleted.
                remaining_bounds = db.execute(
                    "SELECT MIN(start_date) AS first_start, MAX(end_date) AS last_end "
                    "FROM vip_subscription_periods WHERE user_id=?",
                    (deleted_user,)
                ).fetchone()
                if remaining_bounds and remaining_bounds["first_start"] and remaining_bounds["last_end"]:
                    new_status = "active" if parse_date(remaining_bounds["last_end"]) > now() else "expired"
                    db.execute(
                        "UPDATE subscriptions SET start_date=?,end_date=?,status=? WHERE user_id=?",
                        (remaining_bounds["first_start"], remaining_bounds["last_end"], new_status, deleted_user)
                    )
                elif not manual_active:
                    # Approved legacy VIP orders without a period ledger cannot
                    # safely inherit the deleted aggregate subscription dates.
                    # Block fallback access until an administrator reviews history.
                    db.execute(
                        "UPDATE subscriptions SET status='expired' WHERE user_id=?",
                        (deleted_user,)
                    )
                    db.execute(
                        """INSERT INTO vip_migration_review(user_id,reason,detected_at,blocks_access)
                           VALUES(?,?,?,1)
                           ON CONFLICT(user_id) DO UPDATE SET
                             reason=excluded.reason, detected_at=excluded.detected_at,
                             blocks_access=1, resolved_at=NULL, resolved_by=NULL, resolution_note=NULL""",
                        (deleted_user, "missing_vip_period_after_receipt_deletion", stamp())
                    )
            elif manual_active:
                manual_periods = db.execute(
                    "SELECT start_date,end_date FROM vip_subscription_periods "
                    "WHERE user_id=? AND source='manual' AND end_date>? ORDER BY start_date",
                    (deleted_user, stamp())
                ).fetchall()
                if manual_periods:
                    db.execute(
                        "UPDATE subscriptions SET start_date=?,end_date=?,status='active' WHERE user_id=?",
                        (manual_periods[0]["start_date"], manual_periods[-1]["end_date"], deleted_user)
                    )

        receipt_amount = int(receipt_row["amount"]) if receipt_row else 0
        order_amount = int(row["amount"]) if row else 0
        audit_details = (
            f"order_id={oid}; user_id={source['user_id']}; receipt_amount={receipt_amount}; "
            f"order_amount={order_amount}; previous_status={source['status']}; "
            f"sales_deducted={sales_deduction}; receipt_and_order_deleted=1; version=DVB-006"
        )
        db.execute(
            "INSERT INTO admin_logs(admin_id,action,details,created) VALUES(?,?,?,?)",
            (int(admin_id), "delete_order_and_receipt", audit_details, stamp())
        )
        db.execute("RELEASE SAVEPOINT admin_receipt_delete")
        db.commit()
    except Exception:
        try:
            db.execute("ROLLBACK TO SAVEPOINT admin_receipt_delete")
            db.execute("RELEASE SAVEPOINT admin_receipt_delete")
        except Exception:
            db.rollback()
        raise

    return {
        "order_id": oid,
        "user_id": int(source["user_id"]),
        "sales_deduction": sales_deduction,
        "previous_status": str(source["status"]),
    }


async def render_pending_orders(message, offset=0, edit=False):
    """Render a live, editable page of pending orders with per-order and bulk deletion."""
    page_size = 15
    total = db.execute("SELECT COUNT(*) FROM orders WHERE status='pending'").fetchone()[0]
    rows = db.execute(
        "SELECT o.id,o.user_id,o.product_id,o.amount,o.status,"
        "COALESCE(o.receipt_file_id,r.receipt_file_id) AS receipt_file_id,"
        "COALESCE(o.receipt_type,r.receipt_type) AS receipt_type,o.created "
        "FROM orders o LEFT JOIN payment_receipts r ON r.order_id=o.id "
        "WHERE o.status='pending' ORDER BY o.id DESC LIMIT ? OFFSET ?",
        (page_size, offset)
    ).fetchall()
    if not rows:
        text = "📋 سفارش در انتظار بررسی وجود ندارد."
        markup = TelegramInlineKeyboardMarkup([[
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
            InlineKeyboardButton("🔙 بازگشت", callback_data="back")
        ]])
    else:
        page = offset // page_size + 1
        pages = max(1, (total + page_size - 1) // page_size)
        lines = [f"📋 درخواست‌های در انتظار بررسی | صفحه {page} از {pages} | مجموع: {total}"]
        keyboard = []
        for order in rows:
            receipt = "✅ رسید دریافت شده" if order["receipt_file_id"] else "⚠️ بدون رسید"
            if int(order["product_id"] or 0) < 0:
                order_kind = f"اشتراک VIP ({abs(int(order['product_id']))} ماه)"
            else:
                order_kind = "خرید تکی سریال"
            receipt_detail = f"{receipt} | نوع رسید: {order['receipt_type'] or 'نامشخص'}"
            lines.append(
                f"\nدرخواست #{order['id']} | نوع: {order_kind} | کاربر: {order['user_id']} | "
                f"مبلغ: {money(order['amount'])}\n{receipt_detail}\nثبت: {format_jalali_datetime(order['created'])}"
            )
            if order["receipt_file_id"]:
                keyboard.append([
                    InlineKeyboardButton(f"✅ تأیید #{order['id']}", callback_data=f"approve_{order['id']}"),
                    InlineKeyboardButton(f"❌ رد #{order['id']}", callback_data=f"reject_{order['id']}"),
                ])
            keyboard.append([
                InlineKeyboardButton(f"🗑 حذف درخواست #{order['id']}", callback_data=f"purge_order_confirm_{order['id']}")
            ])
        nav = []
        if offset > 0:
            nav.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"orders_page_{max(0, offset-page_size)}"))
        if offset + page_size < total:
            nav.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"orders_page_{offset+page_size}"))
        if nav:
            keyboard.append(nav)
        keyboard.append([InlineKeyboardButton("🗑 حذف همه درخواست‌های بدون رسیدِ بیش از ۲۴ ساعت", callback_data="purge_all_orders_confirm")])
        keyboard.append([
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
            InlineKeyboardButton("🔙 بازگشت", callback_data="back")
        ])
        text = "".join(lines)
        markup = TelegramInlineKeyboardMarkup(keyboard)
    if edit:
        try:
            await message.edit_text(text, reply_markup=markup)
        except Exception as exc:
            log.warning("Could not edit pending orders message: %s", exc)
            await message.reply_text(text, reply_markup=markup)
    else:
        await message.reply_text(text, reply_markup=markup)


# Episode identity helpers: Telegram's file_unique_id is stable across re-uploads.
def _episode_filename_number(file_name):
    """Extract a clear episode number from filename or legacy archive title.

    Priority: Episode_XX / قسمت XX, then a final delimited number (e.g.
    "Series Name - 39"). A number embedded in the middle of a title is
    deliberately not guessed.
    """
    import re
    if not file_name:
        return None
    stem = str(file_name).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem = re.sub(r"\.[^.]+$", "", stem)
    digit_map = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    stem = stem.translate(digit_map).strip()
    match = re.search(r"episode[ _-]*(\d+)", stem, flags=re.IGNORECASE)
    if not match:
        match = re.search(r"قسمت\s*[_ -]*(\d+)", stem, flags=re.IGNORECASE)
    if not match:
        match = re.search(r"(?:^|[\s._-])(\d+)\s*$", stem)
    if not match:
        return None
    number = int(match.group(1))
    return number if 1 <= number <= 9999 else None

def _save_pending_episode(parent_id, file_id, file_type, file_unique_id, file_name, source_chat_id, source_message_id):
    """Persist an uploaded episode before asking the admin to assign its number.

    -1 is an intentional pending sentinel: NULL is backfilled by the legacy
    startup migration, while _episode_display_number renders negative values
    as unnumbered. The original Telegram file metadata is retained unchanged.
    """
    wanted_name = _normalize_episode_filename(file_name)
    existing_rows = db.execute(
        "SELECT id,file_id,file_unique_id,file_name,name FROM products "
        "WHERE parent_id=? AND category='episode' AND deleted_at IS NULL ORDER BY id",
        (int(parent_id),)
    ).fetchall()
    duplicate = next((row for row in existing_rows if
        (file_unique_id and row["file_unique_id"] == file_unique_id) or
        (file_id and row["file_id"] == file_id) or
        (wanted_name and _normalize_episode_filename(row["file_name"] or row["name"]) == wanted_name)
    ), None)
    if duplicate:
        return int(duplicate["id"]), False
    cur = db.execute(
        "INSERT INTO products(name,category,price,file_id,file_type,parent_id,active,published_at,source_chat_id,source_message_id,episode_number,file_unique_id,file_name) "
        "VALUES(?,?,?,?,?,?,0,NULL,?,?,?,?,?)",
        ("در انتظار تعیین شماره", "episode", 0, file_id, file_type, parent_id,
         source_chat_id, source_message_id, -1, file_unique_id, file_name),
    )
    db.commit()
    return int(cur.lastrowid), True

def _delete_pending_single_episode(pending):
    """Permanently remove only the newly-created, inactive unnumbered upload."""
    if not pending or not pending.get("can_delete"):
        return None
    try:
        product_id = int(pending.get("pending_product_id") or 0)
        parent_id = int(pending.get("parent_id") or 0)
    except (TypeError, ValueError):
        return None
    if product_id < 1 or parent_id < 1:
        return None
    row = db.execute(
        "SELECT id,source_chat_id,source_message_id FROM products "
        "WHERE id=? AND parent_id=? AND category='episode' AND deleted_at IS NULL "
        "AND active=0 AND episode_number=-1",
        (product_id, parent_id),
    ).fetchone()
    if not row:
        return None
    db.execute(
        "DELETE FROM products WHERE id=? AND parent_id=? AND category='episode' "
        "AND deleted_at IS NULL AND active=0 AND episode_number=-1",
        (product_id, parent_id),
    )
    if db.execute("SELECT changes()").fetchone()[0] != 1:
        db.rollback()
        return None
    db.commit()
    return {
        "product_id": product_id,
        "source_chat_id": row["source_chat_id"],
        "source_message_id": row["source_message_id"],
    }

def _normalize_series_name(value):
    """Normalize Persian/Arabic spelling and spacing for duplicate series checks."""
    name = unicodedata.normalize("NFKC", str(value or "")).casefold()
    name = name.translate(str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه"}))
    name = name.replace("\u200c", " ").replace("\u200f", "").replace("\u200e", "")
    name = "".join(ch for ch in unicodedata.normalize("NFKD", name)
                   if unicodedata.category(ch) != "Mn")
    return " ".join(name.split())


def _find_duplicate_series(name):
    """Return a non-deleted series with the same normalized display name."""
    normalized = _normalize_series_name(name)
    if not normalized:
        return None
    rows = db.execute(
        "SELECT id,name FROM products WHERE category='series' AND deleted_at IS NULL"
    ).fetchall()
    return next((row for row in rows if _normalize_series_name(row["name"]) == normalized), None)


def _normalize_episode_filename(value):
    """Normalize Telegram filenames for duplicate checks without changing stored names."""
    name = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = unicodedata.normalize("NFKC", name).casefold()
    # Treat common Persian/Arabic keyboard variants as the same filename.
    name = name.translate(str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه"}))
    # Strip file extension, diacritics, tatweel and invisible direction/joining marks.
    name = re.sub(r"\.[^.]+$", "", name)
    name = name.replace("ـ", "")
    name = "".join(ch for ch in unicodedata.normalize("NFKD", name)
                   if unicodedata.category(ch) != "Mn")
    name = "".join(ch for ch in name if ch not in "\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\ufeff")
    name = re.sub(r"[\W_]+", " ", name, flags=re.UNICODE)
    return " ".join(name.split())


def _find_episode_duplicate(parent_id, file_id=None, file_unique_id=None, file_name=None,
                            exclude_session_id=None):
    """Find the same upload in this series, optionally excluding the caller's own batch queue."""
    products = db.execute(
        "SELECT id,episode_number,name,file_name,active,file_id,file_unique_id "
        "FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL ORDER BY id",
        (int(parent_id),),
    ).fetchall()
    wanted_name = _normalize_episode_filename(file_name)
    for row in products:
        if ((file_unique_id and row["file_unique_id"] == file_unique_id)
                or (file_id and row["file_id"] == file_id)
                or (wanted_name and _normalize_episode_filename(row["file_name"] or row["name"]) == wanted_name)):
            return dict(row)
    queued = db.execute(
        "SELECT i.file_id,i.file_unique_id,i.file_name,i.source_chat_id,i.source_message_id "
        "FROM episode_batch_items i JOIN episode_batch_sessions s ON s.id=i.session_id "
        "WHERE s.parent_id=? AND s.status='collecting' "
        "AND (? IS NULL OR s.id<>?) ORDER BY i.id",
        (int(parent_id), exclude_session_id, exclude_session_id),
    ).fetchall()
    for row in queued:
        if ((file_unique_id and row["file_unique_id"] == file_unique_id)
                or (file_id and row["file_id"] == file_id)
                or (wanted_name and _normalize_episode_filename(row["file_name"]) == wanted_name)):
            return {"id": None, "episode_number": 0, "name": "فایل در صف آپلود",
                    "file_name": row["file_name"], "active": 0, "file_id": row["file_id"],
                    "file_unique_id": row["file_unique_id"]}
    return None


def _episode_display_number(row):
    """Use the stored episode number so an administrator's manual correction persists.

    Filename parsing is applied when new episodes are registered; the original
    filename remains metadata and is never rewritten by a manual number edit.
    """
    try:
        number = int(row["episode_number"] or 0)
        return number if 1 <= number <= 9999 else 0
    except (KeyError, IndexError, TypeError, ValueError):
        return 0

def _episode_sort_key(row):
    """Use one stable numeric order in customer lists, secure links and admin archive."""
    return (_episode_display_number(row), int(row["id"]))

# Do not overwrite stored episode_number at startup: administrators may have
# intentionally corrected a number while retaining the original filename.
# New uploads continue to derive their initial number from the uploaded filename.

def _media_identity(msg):
    media = msg.video or msg.document
    if not media:
        return None, None, None, None
    file_name = getattr(media, "file_name", None)
    unique_id = getattr(media, "file_unique_id", None)
    file_id = getattr(media, "file_id", None)
    file_type = "video" if msg.video else "document"
    return file_id, file_type, unique_id, file_name

# ---------------- Group episode upload (Telegram media albums) ----------------
def _episode_batch_preview(state):
    parent_name = state.get("parent_name", "سریال")
    items = state.get("combined", [])
    new_items = [x for x in items if x.get("kind") == "new"]
    duplicate_items = [x for x in items if x.get("kind") == "duplicate"]
    pending_items = [x for x in items if x.get("kind") == "pending_saved"]
    changed_rows = [x for x in items if x.get("kind") == "existing" and x.get("old_number") != x.get("new_number")]
    unnamed = [x for x in new_items if not str(x.get("episode_name") or "").strip()]
    lines = [f"📺 پیش‌نمایش فایل‌های سریال «{parent_name}»", "", "فهرست وضعیت فایل‌ها:"]
    for item in sorted(items, key=lambda x: int(x.get("new_number", 0))):
        if item.get("kind") == "existing":
            label = f"نام فعلی: {item.get('old_name') or 'بدون نام'}"
        elif item.get("kind") == "new":
            label = f"فایل {int(item['batch_index']) + 1} | نام قسمت: {str(item.get('episode_name') or '⚠️ شماره از نام فایل مشخص نیست').strip()}"
        else:
            continue
        lines.append(f"شماره {int(item['new_number']):02d} ← {label}")
    lines += ["", f"قسمت‌های موجود با شماره تغییرکرده: {len(changed_rows)}"]
    if duplicate_items:
        lines += ["", "⚠️ فایل‌های تکراری (ثبت مجدد نمی‌شوند):"]
        for item in duplicate_items:
            if item.get("kind") in ("invalid", "duplicate_number"):
                lines.append(f"فایل {item['batch_index'] + 1}: {item.get('invalid_reason', 'شماره نامعتبر')}؛ ثبت نمی‌شود.")
            elif item.get("existing_id") is None:
                lines.append(f"فایل {item['batch_index'] + 1}: تکراری در همین گروه؛ از ثبت مجدد صرف‌نظر شد.")
            else:
                lines.append(f"فایل {item['batch_index'] + 1}: از قبل قسمت {item['existing_number']:02d} آرشیو است؛ ثبت مجدد نمی‌شود.")
    lines += [f"فایل‌های جدید قابل ثبت: {len(new_items)}",
              f"فایل‌های نیازمند تعیین شماره: {len(pending_items)}"]
    if pending_items:
        lines.append("فایل‌های زیر شماره قابل تشخیص ندارند یا شماره‌شان اشغال است؛ پس از دریافت کامل، از آرشیو برای تعیین شماره یا حذف آن‌ها اقدام کنید:")
        for item in pending_items:
            file_label = item.get("file_name") or f"فایل شماره {int(item.get('batch_index', 0)) + 1}"
            lines.append(f"• {file_label} — {item.get('invalid_reason') or 'نیازمند بررسی مدیر'}")
    lines.append("شماره فایل‌های قابل تشخیص فقط از نام همان فایل خوانده می‌شود؛ ترتیب آپلود در شماره‌گذاری دخالتی ندارد.")
    keyboard = []
    for item in new_items:
        idx = int(item["batch_index"])
        current_name = str(item.get("episode_name") or "").strip()
        caption = f"✏️ ویرایش نام قسمت {idx + 1}: {current_name or 'وارد نشده'}"
        keyboard.append([InlineKeyboardButton(caption[:60], callback_data=f"episode_batch_name_{idx}")])
    for item in pending_items:
        # Only expose the direct-delete action for a pending row created by
        # this upload. A pre-existing archive row must never be deleted here.
        if item.get("pending_created"):
            idx = int(item.get("batch_index", 0))
            keyboard.append([InlineKeyboardButton(
                f"🗑 حذف فایل نامشخص {idx + 1}",
                callback_data=f"episode_batch_delete_pending_{idx}"
            )])
    if new_items and not unnamed:
        keyboard.append([InlineKeyboardButton("✅ تأیید و ذخیره فایل‌های جدید", callback_data="episode_batch_confirm")])
    if pending_items:
        keyboard.append([InlineKeyboardButton("🔢 باز کردن آرشیو برای تعیین شماره فایل‌های محفوظ‌شده", callback_data=f"archive_open_{int(state['parent_id'])}")])
    keyboard.append([InlineKeyboardButton("❌ لغو عملیات", callback_data="episode_batch_cancel")])
    return "\n".join(lines), TelegramInlineKeyboardMarkup(keyboard)


async def _finish_episode_batch_job(context: ContextTypes.DEFAULT_TYPE, user_id=None, chat_id=None):
    if user_id is None or chat_id is None:
        data = context.job.data or {}
        user_id, chat_id = data.get("user_id"), data.get("chat_id")
    user_data = context.application.user_data.get(user_id, context.user_data)
    collecting = user_data.get("episode_batch_collect")
    if not collecting or not collecting.get("items"):
        return
    received_count = len(collecting.get("items", []))
    expected_count = int(collecting.get("expected_count", received_count))
    if received_count < expected_count and not collecting.get("publish_received"):
        return
    status_message_id = collecting.get("status_message_id")
    status_chat_id = collecting.get("status_chat_id", chat_id)
    user_data.pop("episode_batch_collect", None)
    parent_id = collecting.get("parent_id")
    parent = db.execute(
        "SELECT id,name,planned_episode_count FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
        (parent_id,),
    ).fetchone()
    if not parent:
        await context.bot.send_message(chat_id, "سریال انتخاب‌شده دیگر فعال نیست؛ هیچ فایلی ثبت نشد.")
        return
    # Telegram sends each album member as a separate update. Message IDs preserve
    # the order selected in the gallery, regardless of update scheduling order.
    uploaded = sorted(collecting["items"], key=lambda x: x["message_id"])
    existing = db.execute(
        "SELECT id,episode_number,name,file_name FROM products WHERE parent_id=? AND category='episode' "
        "AND deleted_at IS NULL",
        (parent_id,),
    ).fetchall()
    combined = []
    seen_batch_file_ids = set()
    seen_batch_unique_ids = set()
    seen_batch_names = set()
    for row in existing:
        combined.append({"kind": "existing", "id": int(row["id"]),
                         "old_number": _episode_display_number(row),
                         "old_name": row["name"], "old_file_name": row["file_name"]})
    for index, item in enumerate(uploaded):
        normalized_name = _normalize_episode_filename(item.get("file_name"))
        if ((item.get("file_unique_id") and item["file_unique_id"] in seen_batch_unique_ids)
                or item["file_id"] in seen_batch_file_ids
                or (normalized_name and normalized_name in seen_batch_names)):
            combined.append({"kind": "duplicate", "batch_index": index, "file_id": item["file_id"],
                             "existing_id": None, "existing_number": 0,
                             "existing_name": "تکراری در همین گروه", "source_chat_id": item["source_chat_id"],
                             "message_id": item["message_id"]})
            continue
        seen_batch_file_ids.add(item["file_id"])
        if item.get("file_unique_id"):
            seen_batch_unique_ids.add(item["file_unique_id"])
        if normalized_name:
            seen_batch_names.add(normalized_name)
        duplicate = _find_episode_duplicate(
            parent_id, item.get("file_id"), item.get("file_unique_id"),
            item.get("file_name"), exclude_session_id=collecting.get("session_id")
        )
        if duplicate:
            existing_id = int(duplicate["id"]) if duplicate.get("id") is not None else None
            combined.append({"kind": "duplicate", "batch_index": index, "file_id": item["file_id"],
                             "existing_id": existing_id, "existing_number": int(duplicate.get("episode_number") or 0),
                             "existing_name": duplicate.get("name") or "فایل در صف آپلود",
                             "source_chat_id": item["source_chat_id"], "message_id": item["message_id"]})
        else:
            auto_number = int(item.get("episode_number") or 0)
            combined.append({"kind": "new", "batch_index": index,
                             "episode_name": str(auto_number) if auto_number > 0 else "", **item})
    available_slots = _episode_missing_slots(parent_id, parent["planned_episode_count"])
    occupied = {
        int(row[0]) for row in db.execute(
            "SELECT episode_number FROM products WHERE parent_id=? AND category='episode' "
            "AND deleted_at IS NULL AND episode_number BETWEEN 1 AND 9999",
            (int(parent_id),)
        ).fetchall() if row[0] is not None
    }
    for item in combined:
        if item.get("kind") == "existing":
            item["new_number"] = item["old_number"]
        elif item.get("kind") == "new":
            # Use only the number extracted from this file's own filename.
            # Upload order must never determine an episode number.
            number = int(item.get("episode_number") or 0)
            if number < 1:
                item["kind"] = "duplicate_number"
                item["invalid_reason"] = "شماره قسمت از نام این فایل قابل تشخیص نیست"
            elif number in occupied:
                item["kind"] = "duplicate_number"
                item["invalid_reason"] = f"شماره قسمت {number:02d} قبلاً اشغال شده است"
            else:
                occupied.add(number)
                item["episode_number"] = number
                item["episode_name"] = str(number)
                item["new_number"] = number
    # Files without a reliable number, and files whose suggested number is
    # occupied, are durably kept in the selected series as inactive pending rows.
    pending_saved = []
    for item in combined:
        if item.get("kind") in ("invalid", "duplicate_number"):
            source = uploaded[int(item["batch_index"])]
            pending_id, created = _save_pending_episode(
                int(parent_id), source["file_id"], source["file_type"], source.get("file_unique_id"),
                source.get("file_name"), source["source_chat_id"], source["message_id"])
            item["pending_product_id"] = pending_id
            item["kind"] = "pending_saved"
            item["pending_created"] = created
            pending_saved.append(item)
    state = {"session_id": collecting.get("session_id"), "parent_id": int(parent_id), "parent_name": parent["name"],
             "pending_saved_count": len(pending_saved),
             "received_count": len(uploaded), "expected_count": int(collecting.get("expected_count", len(uploaded))),
             "existing_ids": [int(row["id"]) for row in existing],
             "existing_snapshot": [(int(row["id"]), _episode_display_number(row), str(row["name"] or ""), str(row["file_name"] or "")) for row in existing],
             "combined": combined}
    user_data["episode_batch_state"] = state
    user_data["admin_state"] = None
    text_value, markup = _episode_batch_preview(state)
    # Preview must replace the original upload-status message. Never send a
    # fallback message: that created duplicate screens and hid edit failures.
    # Prefer editing the original status message, but never lose the preview
    # (and its confirmation button) if that message ID is unavailable or Telegram
    # refuses the edit. The batch state is already prepared above, so a new
    # preview message can safely continue through the same confirmation callback.
    preview_sent = False
    if status_message_id:
        try:
            await context.bot.edit_message_text(
                chat_id=status_chat_id, message_id=status_message_id,
                text=text_value, reply_markup=markup
            )
            preview_sent = True
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                preview_sent = True
            else:
                log.exception(
                    "Could not replace episode batch status with preview "
                    "(chat_id=%s, message_id=%s, session_id=%s)",
                    status_chat_id, status_message_id, collecting.get("session_id")
                )
    else:
        log.error("Episode batch preview has no original status message; session_id=%s",
                  collecting.get("session_id"))
    if not preview_sent:
        try:
            await context.bot.send_message(
                chat_id=status_chat_id or chat_id,
                text=text_value,
                reply_markup=markup
            )
        except Exception:
            log.exception(
                "Could not send fallback episode batch preview "
                "(chat_id=%s, session_id=%s)",
                status_chat_id or chat_id, collecting.get("session_id")
            )


def _load_episode_batch_collecting(session_id=None, include_closed=False):
    """Restore a persisted episode batch; optionally include completed/cancelled sessions."""
    try:
        if session_id is None:
            # Never guess which series queue should receive an incoming file.
            # Automatic recovery is safe only when exactly one queue is open.
            candidates = db.execute(
                "SELECT s.id FROM episode_batch_sessions s "
                "JOIN products p ON p.id=s.parent_id "
                "WHERE s.status='collecting' AND p.category='series' "
                "AND p.active=1 AND p.deleted_at IS NULL ORDER BY s.updated_at DESC,s.id DESC LIMIT 2"
            ).fetchall()
            if len(candidates) != 1:
                return None
            session = db.execute(
                "SELECT s.*,p.name AS parent_name FROM episode_batch_sessions s "
                "JOIN products p ON p.id=s.parent_id "
                "WHERE s.id=? AND s.status='collecting' AND p.category='series' "
                "AND p.active=1 AND p.deleted_at IS NULL",
                (int(candidates[0]["id"]),)
            ).fetchone()
        elif include_closed:
            session = db.execute(
                "SELECT s.*,p.name AS parent_name FROM episode_batch_sessions s "
                "JOIN products p ON p.id=s.parent_id "
                "WHERE s.id=? AND p.category='series'",
                (int(session_id),)
            ).fetchone()
        else:
            session = db.execute(
                "SELECT s.*,p.name AS parent_name FROM episode_batch_sessions s "
                "JOIN products p ON p.id=s.parent_id "
                "WHERE s.id=? AND s.status='collecting' AND p.category='series' "
                "AND p.active=1 AND p.deleted_at IS NULL",
                (int(session_id),)
            ).fetchone()
        if not session:
            return None
        sid = int(session["id"])
        saved = db.execute(
            "SELECT file_id,file_type,source_chat_id,source_message_id,file_unique_id,file_name "
            "FROM episode_batch_items WHERE session_id=? ORDER BY source_message_id,id",
            (sid,)
        ).fetchall()
        items = []
        for item in saved:
            file_name = item["file_name"] or ""
            items.append({
                "file_id": item["file_id"], "file_type": item["file_type"],
                "file_unique_id": item["file_unique_id"], "file_name": file_name,
                "episode_number": _episode_filename_number(file_name),
                "source_chat_id": item["source_chat_id"],
                "message_id": item["source_message_id"]
            })
        return {
            "session_id": sid, "parent_id": int(session["parent_id"]),
            "parent_name": session["parent_name"],
            "expected_count": int(session["expected_count"]), "items": items,
            "target_numbers": _episode_missing_slots(int(session["parent_id"])),
            "status": str(session["status"]),
            "status_chat_id": session["status_chat_id"],
            "status_message_id": session["status_message_id"]
        }
    except Exception:
        log.exception("Could not restore episode batch session from database")
        return None


def _episode_missing_slots(parent_id, planned_count=None):
    """Return planned episode numbers that do not yet have an active uploaded file."""
    parent = db.execute(
        "SELECT planned_episode_count FROM products WHERE id=? AND category='series' "
        "AND active=1 AND deleted_at IS NULL",
        (int(parent_id),)
    ).fetchone()
    if not parent:
        return []
    total = int(planned_count if planned_count is not None else parent[0] or 0)
    if total <= 0:
        total = int(db.execute(
            "SELECT COALESCE(MAX(episode_number),0) FROM products "
            "WHERE parent_id=? AND category='episode' AND deleted_at IS NULL",
            (int(parent_id),)
        ).fetchone()[0] or 0)
    if total <= 0:
        return []
    filled = {
        int(row[0])
        for row in db.execute(
            "SELECT episode_number FROM products WHERE parent_id=? AND category='episode' "
            "AND deleted_at IS NULL AND active=1 AND file_id IS NOT NULL "
            "AND episode_number BETWEEN 1 AND ?",
            (int(parent_id), total)
        ).fetchall()
        if row[0] is not None
    }
    return [number for number in range(1, total + 1) if number not in filled]


def _episode_batch_queue_view(collecting, confirming=False):
    """Build a compact live upload status using the persisted received-file count."""
    session_id = collecting.get("session_id")
    received = len(collecting.get("items", []))
    if session_id:
        try:
            received = int(db.execute(
                "SELECT COUNT(*) FROM episode_batch_items WHERE session_id=?",
                (int(session_id),)
            ).fetchone()[0] or 0)
        except Exception:
            log.exception("Could not read persisted episode batch progress session=%s", session_id)
    expected = max(1, int(collecting.get("expected_count", received or 1)))
    waiting = max(0, expected - received)
    counted = min(received, expected)

    # Episode numbers are shown before the admin starts the upload. Once
    # collection begins, keep this status message focused on live file counts.
    lines = []
    lines.extend([
        f"تعداد کل فایل‌ها: {expected}",
        f"دریافتی: {received}",
        f"باقی‌مانده: {waiting}",
    ])

    session_id = collecting.get("session_id")
    refresh_action = (f"episode_batch_queue_status_{int(session_id)}"
                      if session_id else "episode_batch_queue_status")
    if confirming:
        keyboard = [
            [InlineKeyboardButton("✅ بله، لغو فایل‌های در انتظار", callback_data="episode_batch_cancel_waiting_yes")],
            [InlineKeyboardButton("↩️ ادامه دریافت", callback_data=refresh_action)],
        ]
    else:
        keyboard = []
        if received:
            keyboard.append([InlineKeyboardButton("🏁 پایان دریافت و پیش‌نمایش فایل‌های رسیده", callback_data="episode_batch_finish_received")])
        keyboard.append([InlineKeyboardButton(f"🔄 به‌روزرسانی وضعیت ({counted} از {expected})", callback_data=refresh_action)])
        if waiting:
            keyboard.append([InlineKeyboardButton("🛑 لغو فایل‌های دریافت‌نشده", callback_data="episode_batch_cancel_waiting")])
        keyboard.append([InlineKeyboardButton("❌ لغو کل گروه", callback_data="episode_batch_cancel_all_confirm")])
    return "\n".join(lines), TelegramInlineKeyboardMarkup(keyboard)


def _save_episode_batch_status_reference(collecting, mark_received=False):
    """Persist the status message reference and optionally its successfully rendered count."""
    session_id = collecting.get("session_id")
    chat_id = collecting.get("status_chat_id")
    message_id = collecting.get("status_message_id")
    if not session_id or not chat_id or not message_id:
        return
    try:
        if mark_received:
            db.execute(
                "UPDATE episode_batch_sessions SET status_chat_id=?,status_message_id=?,"
                "status_received_count=MAX(COALESCE(status_received_count,-1),?),updated_at=? "
                "WHERE id=? AND status='collecting'",
                (int(chat_id), int(message_id), len(collecting.get("items", [])),
                 stamp(), int(session_id))
            )
        else:
            db.execute(
                "UPDATE episode_batch_sessions SET status_chat_id=?,status_message_id=?,updated_at=? "
                "WHERE id=? AND status='collecting'",
                (int(chat_id), int(message_id), stamp(), int(session_id))
            )
        db.commit()
    except Exception:
        log.exception("Could not persist episode batch status message reference (session_id=%s)", session_id)


async def _edit_episode_batch_status(bot, collecting, chat_id, text_value, markup=None):
    """Edit only the recorded progress message; never create replacement messages."""
    message_id = collecting.get("status_message_id")
    target_chat_id = collecting.get("status_chat_id") or chat_id
    safe_text = clean_user_message_text(text_value)

    if not message_id:
        log.warning(
            "Episode batch status message ID is missing (chat_id=%s); no replacement was sent",
            target_chat_id
        )
        return None

    for attempt in range(4):
        try:
            result = await bot.edit_message_text(
                chat_id=target_chat_id, message_id=message_id,
                text=safe_text, reply_markup=markup
            )
            collecting["status_chat_id"] = target_chat_id
            collecting["status_message_id"] = message_id
            _save_episode_batch_status_reference(collecting, mark_received=True)
            log.debug(
                "Episode batch status updated successfully "
                "(chat_id=%s, message_id=%s, attempt=%s)",
                target_chat_id, message_id, attempt + 1
            )
            return result
        except RetryAfter as exc:
            delay = getattr(exc, "retry_after", 1)
            if hasattr(delay, "total_seconds"):
                delay = delay.total_seconds()
            log.warning(
                "Episode batch status rate-limited "
                "(chat_id=%s, message_id=%s, attempt=%s/4, retry_after=%s)",
                target_chat_id, message_id, attempt + 1, delay
            )
            if attempt < 3:
                await asyncio.sleep(max(1, float(delay)) + 0.25)
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                collecting["status_chat_id"] = target_chat_id
                collecting["status_message_id"] = message_id
                _save_episode_batch_status_reference(collecting, mark_received=True)
                log.debug(
                    "Episode batch status already had the requested content "
                    "(chat_id=%s, message_id=%s)",
                    target_chat_id, message_id
                )
                return None
            transient = any(token in str(exc).lower() for token in
                            ("timed out", "timeout", "network", "temporarily unavailable"))
            if transient and attempt < 3:
                await asyncio.sleep(1.0 + attempt)
                continue
            log.warning(
                "Could not update episode batch status (chat_id=%s, message_id=%s): %s",
                target_chat_id, message_id, exc
            )
            return None
    log.error(
        "Episode batch status update failed after 4 rate-limited attempts "
        "(chat_id=%s, message_id=%s)",
        target_chat_id, message_id
    )
    return None


async def refresh_episode_batch_statuses(context: ContextTypes.DEFAULT_TYPE):
    """Retry status edits from SQLite when the persisted received count has advanced."""
    try:
        rows = db.execute(
            "SELECT s.id FROM episode_batch_sessions s "
            "JOIN products p ON p.id=s.parent_id "
            "LEFT JOIN episode_batch_items i ON i.session_id=s.id "
            "WHERE s.status='collecting' AND p.category='series' "
            "AND p.active=1 AND p.deleted_at IS NULL "
            "AND s.status_chat_id IS NOT NULL AND s.status_message_id IS NOT NULL "
            "GROUP BY s.id,s.status_received_count "
            "HAVING COUNT(i.id)>COALESCE(s.status_received_count,-1) "
            "ORDER BY s.updated_at,s.id LIMIT 20"
        ).fetchall()
    except Exception:
        log.exception("Could not find episode batch sessions needing a status refresh")
        return

    for row in rows:
        collecting = _load_episode_batch_collecting(int(row["id"]))
        if not collecting:
            continue
        text_value, markup = _episode_batch_queue_view(collecting)
        await _edit_episode_batch_status(
            context.bot, collecting, collecting.get("status_chat_id"),
            text_value, markup
        )



def _ind_upload_parse_numbers(value):
    """Parse the comma-separated episode slots stored by the independent uploader."""
    result = []
    for part in str(value or "").split(","):
        try:
            number = int(part)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= 9999 and number not in result:
            result.append(number)
    return result


def _ind_upload_classify_number(filename, selected_numbers, used_numbers, expected_count, accepted_count):
    """Return (number, status, reason); never infer a slot from receive order."""
    number = _episode_filename_number(filename)
    selected = {int(value) for value in selected_numbers}
    used = {int(value) for value in used_numbers}
    if number is None:
        return None, "pending_number", "شماره قسمت از نام فایل مشخص نشد."
    if number not in selected:
        return None, "pending_number", f"شماره {number:02d} جزو قسمت‌های انتخاب‌شده نیست."
    if number in used:
        return None, "pending_number", f"قسمت {number:02d} قبلاً در همین صف دریافت شده است."
    if int(accepted_count) >= int(expected_count):
        return None, "pending_number", "تعداد فایل‌های مورد انتظار کامل شده است."
    return number, "accepted", None


def _ind_upload_recover_stale_duplicates(session_id):
    """Promote legacy filename-only duplicate rows when their selected slot is truly free."""
    session = db.execute(
        "SELECT parent_id,selected_numbers,expected_count FROM independent_upload_sessions "
        "WHERE id=? AND status='collecting'",
        (int(session_id),),
    ).fetchone()
    if not session:
        return
    selected = set(_ind_upload_parse_numbers(session["selected_numbers"]))
    accepted_rows = db.execute(
        "SELECT episode_number FROM independent_upload_items WHERE session_id=? AND status='accepted'",
        (int(session_id),),
    ).fetchall()
    used = {int(row[0]) for row in accepted_rows if row[0] is not None}
    accepted_count = len(used)
    pending = db.execute(
        "SELECT id,file_id,file_unique_id,file_name FROM independent_upload_items "
        "WHERE session_id=? AND status='duplicate' ORDER BY id",
        (int(session_id),),
    ).fetchall()
    for item in pending:
        if accepted_count >= int(session["expected_count"]):
            break
        number = _episode_filename_number(item["file_name"])
        if number is None or number not in selected or number in used:
            continue
        same_session_file = db.execute(
            "SELECT 1 FROM independent_upload_items WHERE session_id=? AND status='accepted' "
            "AND ((? IS NOT NULL AND file_unique_id=?) OR (? IS NOT NULL AND file_id=?)) LIMIT 1",
            (int(session_id), item["file_unique_id"], item["file_unique_id"],
             item["file_id"], item["file_id"]),
        ).fetchone()
        if same_session_file:
            continue
        occupied = db.execute(
            "SELECT 1 FROM products WHERE parent_id=? AND category='episode' "
            "AND deleted_at IS NULL AND active=1 AND file_id IS NOT NULL AND episode_number=? LIMIT 1",
            (int(session["parent_id"]), number),
        ).fetchone()
        if occupied:
            continue
        same_file = db.execute(
            "SELECT 1 FROM products WHERE parent_id=? AND category='episode' "
            "AND deleted_at IS NULL AND active=1 AND file_id IS NOT NULL AND "
            "((? IS NOT NULL AND file_unique_id=?) OR (? IS NOT NULL AND file_id=?)) LIMIT 1",
            (int(session["parent_id"]), item["file_unique_id"], item["file_unique_id"],
             item["file_id"], item["file_id"]),
        ).fetchone()
        if same_file:
            continue
        db.execute(
            "UPDATE independent_upload_items SET episode_number=?,status='accepted',note=NULL "
            "WHERE id=? AND session_id=? AND status='duplicate'",
            (number, int(item["id"]), int(session_id)),
        )
        used.add(number)
        accepted_count += 1
    db.commit()


def _ind_upload_status_data(session_id):
    session = db.execute(
        "SELECT s.*,p.name AS parent_name FROM independent_upload_sessions s "
        "JOIN products p ON p.id=s.parent_id WHERE s.id=?",
        (int(session_id),),
    ).fetchone()
    if not session:
        return None
    items = db.execute(
        "SELECT * FROM independent_upload_items WHERE session_id=? ORDER BY id",
        (int(session_id),),
    ).fetchall()
    return dict(session), [dict(row) for row in items]


async def _ind_upload_render_status(bot, session_id):
    _ind_upload_recover_stale_duplicates(session_id)
    data = _ind_upload_status_data(session_id)
    if not data:
        return
    session, items = data
    expected = int(session["expected_count"])
    accepted = [item for item in items if item["status"] == "accepted"]
    pending = [item for item in items if item["status"] != "accepted"]
    received = len(accepted)
    remaining = max(0, expected - received)
    lines = [
        f"سریال: {session['parent_name']}",
        f"تعداد کل فایل‌ها: {expected}",
        f"دریافت‌شده: {received}",
        f"باقی‌مانده: {remaining}",
    ]
    if pending:
        lines.extend(["", f"فایل‌های نیازمند تعیین تکلیف: {len(pending)}"])
        for item in pending[:8]:
            label = item.get("file_name") or f"پیام {item['source_message_id']}"
            lines.append(f"• {label}: {item.get('note') or 'شماره نامعتبر'}")
    keyboard = []
    used = {int(item["episode_number"]) for item in accepted if item.get("episode_number")}
    selected = _ind_upload_parse_numbers(session["selected_numbers"])
    free = [number for number in selected if number not in used]
    for item in pending[:8]:
        if item["status"] == "duplicate":
            keyboard.append([InlineKeyboardButton(
                f"🗑 حذف فایل تکراری: {str(item.get('file_name') or 'بدون نام')[:24]}",
                callback_data=f"ind_up_delete_{session_id}_{item['id']}"
            )])
            continue
        buttons = [
            InlineKeyboardButton(f"قسمت {number:02d}", callback_data=f"ind_up_assign_{session_id}_{item['id']}_{number}")
            for number in free[:4]
        ]
        if buttons:
            keyboard.append(buttons)
        keyboard.append([InlineKeyboardButton(
            f"🗑 حذف فایل نامعتبر: {str(item.get('file_name') or 'بدون نام')[:24]}",
            callback_data=f"ind_up_delete_{session_id}_{item['id']}"
        )])
    if received == expected and not pending:
        keyboard.append([InlineKeyboardButton(
            "✅ ثبت قسمت‌ها در آرشیو",
            callback_data=f"ind_up_finalize_{session_id}"
        )])
    keyboard.append([InlineKeyboardButton("❌ لغو این صف", callback_data=f"ind_up_cancel_{session_id}")])
    text_value = "\n".join(lines)
    chat_id = session.get("status_chat_id")
    message_id = session.get("status_message_id")
    if chat_id and message_id:
        try:
            await bot.edit_message_text(
                chat_id=int(chat_id), message_id=int(message_id),
                text=text_value, reply_markup=TelegramInlineKeyboardMarkup(keyboard)
            )
        except Exception as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning("Independent upload status edit failed session=%s: %s", session_id, exc)


async def _ind_upload_create_session(bot, chat_id, admin_id, parent_id, expected_count, selected_numbers, prompt_message=None):
    parent = db.execute(
        "SELECT id,name FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
        (int(parent_id),),
    ).fetchone()
    selected = sorted({int(value) for value in selected_numbers if 1 <= int(value) <= 9999})
    if not parent or not selected or not 1 <= int(expected_count) <= len(selected):
        if prompt_message:
            await prompt_message.reply_text("انتخاب قسمت‌ها یا تعداد فایل‌ها معتبر نیست؛ دوباره از منوی آپلود فایل شروع کنید.")
        return None
    cur = db.execute(
        "INSERT INTO independent_upload_sessions(admin_id,parent_id,expected_count,selected_numbers,status,created_at,updated_at) "
        "VALUES(?,?,?,?,'collecting',?,?)",
        (int(admin_id), int(parent_id), int(expected_count), ",".join(map(str, selected)), stamp(), stamp()),
    )
    db.commit()
    status = await bot.send_message(
        chat_id=int(chat_id),
        text=f"سریال: {parent['name']}\nتعداد کل فایل‌ها: {int(expected_count)}\nدریافت‌شده: 0\nباقی‌مانده: {int(expected_count)}",
        reply_markup=TelegramInlineKeyboardMarkup([
            [InlineKeyboardButton("❌ لغو این صف", callback_data=f"ind_up_cancel_{int(cur.lastrowid)}")]
        ]),
    )
    db.execute(
        "UPDATE independent_upload_sessions SET status_chat_id=?,status_message_id=?,updated_at=? WHERE id=?",
        (int(status.chat_id), int(status.message_id), stamp(), int(cur.lastrowid)),
    )
    db.commit()
    context_state = None
    return int(cur.lastrowid)


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user:
        _BOTTOM_NAV_ADMIN.set(is_admin(update.effective_user.id))
    raw_q = update.callback_query
    if raw_q is None:
        return
    await raw_q.answer()
    # Legacy inline messages may still exist after deployment. Convert their responses
    # into new messages so a ReplyKeyboardMarkup is never passed to editMessageText.
    from types import SimpleNamespace
    async def bottom_reply(text, *args, **kwargs):
        markup = kwargs.get("reply_markup")
        # Inline keyboards can be edited in place. Reply keyboards require a new
        # Telegram message, so replace the saved menu and delete its predecessor.
        if markup is None or isinstance(markup, _TelegramInlineKeyboardMarkup):
            try:
                edited = await raw_q.edit_message_text(
                    text=clean_user_message_text(text), *args, **kwargs
                )
                context.user_data["menu_message_chat_id"] = raw_q.message.chat_id
                context.user_data["menu_message_id"] = raw_q.message.message_id
                return edited
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return None
                log.info("Inline menu edit failed; using single-message replacement: %s", exc)
        return await _render_menu_message(
            context, raw_q.message.chat_id, clean_user_message_text(text), *args,
            _fallback_message=raw_q.message, **kwargs
        )
    q = SimpleNamespace(answer=raw_q.answer, from_user=raw_q.from_user, data=raw_q.data,
                        message=raw_q.message, edit_message_text=bottom_reply)
    uid, action = q.from_user.id, q.data

    # Independent uploader: all callback names are namespaced and do not touch
    # the legacy single/batch upload callbacks or their user_data state.
    if action == "upload_files":
        if not is_admin(uid):
            return
        active_upload = db.execute(
            "SELECT id FROM independent_upload_sessions WHERE admin_id=? AND status='collecting' ORDER BY id DESC LIMIT 1",
            (uid,),
        ).fetchone()
        if active_upload:
            context.user_data["ind_upload_session_id"] = int(active_upload["id"])
            context.user_data["admin_state"] = "ind_upload_collect"
            await _ind_upload_render_status(context.bot, int(active_upload["id"]))
            await q.message.reply_text("صف آپلود مستقل قبلی بازیابی شد؛ فایل‌های باقی‌مانده را می‌توانید ارسال کنید.")
            return
        series = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND active=1 AND deleted_at IS NULL ORDER BY name"
        ).fetchall()
        if not series:
            await q.message.reply_text("ابتدا یک سریال فعال ثبت کنید.")
            return
        buttons = [[InlineKeyboardButton(str(row["name"])[:48], callback_data=f"ind_up_series_{int(row['id'])}")]
                   for row in series]
        await q.message.reply_text("سریال موردنظر را برای آپلود فایل انتخاب کنید:", reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if action.startswith("ind_up_series_"):
        if not is_admin(uid):
            return
        try:
            parent_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            return
        parent = db.execute(
            "SELECT id,name,planned_episode_count FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,),
        ).fetchone()
        if not parent:
            await q.message.reply_text("سریال انتخاب‌شده در دسترس نیست.")
            return
        missing = _episode_missing_slots(parent_id, parent["planned_episode_count"])
        if not missing:
            await q.message.reply_text("برای این سریال قسمت خالی وجود ندارد.")
            return
        context.user_data["ind_upload_count_parent"] = parent_id
        context.user_data["ind_upload_count_selected"] = missing
        slot_text = "، ".join(f"{number:02d}" for number in missing)
        await q.message.reply_text(
            f"سریال «{parent['name']}» انتخاب شد.\\n"
            f"قسمت‌های خالی ({len(missing)}):\\n{slot_text}\\n\\n"
            "روش تعیین تعداد فایل‌ها را انتخاب کنید:",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("📥 همه", callback_data=f"ind_up_all_{parent_id}")],
                [InlineKeyboardButton("🔢 تعداد مشخص", callback_data=f"ind_up_count_{parent_id}")],
                [InlineKeyboardButton("↩️ بازگشت", callback_data="upload_files")],
            ])
        )
        return

    if action.startswith("ind_up_count_"):
        if not is_admin(uid):
            return
        try:
            parent_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            return
        parent = db.execute(
            "SELECT id,name,planned_episode_count FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,),
        ).fetchone()
        missing = _episode_missing_slots(parent_id, parent["planned_episode_count"]) if parent else []
        if not parent or not missing:
            await q.message.reply_text("برای این سریال قسمت خالی وجود ندارد.")
            return
        context.user_data["ind_upload_count_parent"] = parent_id
        context.user_data["ind_upload_count_selected"] = missing
        context.user_data["admin_state"] = "ind_upload_count"
        await q.message.reply_text(
            f"چند فایل می‌خواهید آپلود کنید؟ عددی بین ۱ تا {len(missing)} وارد کنید.",
            reply_markup=persistent_back_only_keyboard()
        )
        return

    if action.startswith("ind_up_all_"):
        if not is_admin(uid):
            return
        try:
            parent_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            return
        parent = db.execute(
            "SELECT id,planned_episode_count FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,),
        ).fetchone()
        missing = _episode_missing_slots(parent_id, parent["planned_episode_count"]) if parent else []
        if not parent or not missing:
            await q.message.reply_text("برای این سریال قسمت خالی وجود ندارد.")
            return
        session_id = await _ind_upload_create_session(
            context.bot, q.message.chat_id, uid, parent_id, len(missing), missing
        )
        if session_id:
            context.user_data["ind_upload_session_id"] = session_id
            context.user_data["admin_state"] = "ind_upload_collect"
            for key in ("ind_upload_count_parent", "ind_upload_count_selected",
                        "ind_upload_parent_id", "ind_upload_selected"):
                context.user_data.pop(key, None)
        return

    if action.startswith("ind_up_assign_"):
        if not is_admin(uid):
            return
        try:
            _, _, _, session_id, item_id, number = action.split("_", 5)
            session_id, item_id, number = int(session_id), int(item_id), int(number)
        except (TypeError, ValueError):
            return
        session = db.execute("SELECT * FROM independent_upload_sessions WHERE id=? AND admin_id=? AND status='collecting'", (session_id, uid)).fetchone()
        item = db.execute("SELECT * FROM independent_upload_items WHERE id=? AND session_id=?", (item_id, session_id)).fetchone()
        if not session or not item or item["status"] != "pending_number" or number not in _ind_upload_parse_numbers(session["selected_numbers"]):
            await q.answer("این فایل یا شماره دیگر قابل تغییر نیست.", show_alert=True)
            return
        used = db.execute("SELECT 1 FROM independent_upload_items WHERE session_id=? AND status='accepted' AND episode_number=?", (session_id, number)).fetchone()
        if used:
            await q.answer("این شماره قبلاً به فایل دیگری اختصاص یافته است.", show_alert=True)
            return
        count = db.execute("SELECT COUNT(*) FROM independent_upload_items WHERE session_id=? AND status='accepted'", (session_id,)).fetchone()[0]
        if int(count) >= int(session["expected_count"]):
            await q.answer("تعداد فایل‌های مورد انتظار کامل شده است.", show_alert=True)
            return
        db.execute("UPDATE independent_upload_items SET episode_number=?,status='accepted',note=NULL WHERE id=? AND session_id=?", (number, item_id, session_id))
        db.commit()
        await _ind_upload_render_status(context.bot, session_id)
        return

    if action.startswith("ind_up_delete_"):
        if not is_admin(uid):
            return
        try:
            _, _, _, session_id, item_id = action.split("_", 4)
            session_id, item_id = int(session_id), int(item_id)
        except (TypeError, ValueError):
            return
        db.execute(
            "DELETE FROM independent_upload_items WHERE id=? AND session_id=? AND session_id IN "
            "(SELECT id FROM independent_upload_sessions WHERE admin_id=? AND status='collecting')",
            (item_id, session_id, uid),
        )
        db.commit()
        await _ind_upload_render_status(context.bot, session_id)
        return

    if action.startswith("ind_up_finalize_"):
        if not is_admin(uid):
            return
        try:
            session_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            return
        session = db.execute(
            "SELECT s.*,p.name AS parent_name FROM independent_upload_sessions s JOIN products p ON p.id=s.parent_id "
            "WHERE s.id=? AND s.admin_id=? AND s.status='collecting' AND p.category='series' AND p.active=1 AND p.deleted_at IS NULL",
            (session_id, uid),
        ).fetchone()
        if not session:
            await q.answer("صف فعال پیدا نشد.", show_alert=True)
            return
        items = db.execute("SELECT * FROM independent_upload_items WHERE session_id=? AND status='accepted' ORDER BY episode_number", (session_id,)).fetchall()
        pending = db.execute("SELECT COUNT(*) FROM independent_upload_items WHERE session_id=? AND status<>'accepted'", (session_id,)).fetchone()[0]
        if len(items) != int(session["expected_count"]) or int(pending):
            await q.answer("ابتدا تعداد فایل‌ها را کامل و فایل‌های نامعتبر را تعیین تکلیف کنید.", show_alert=True)
            return
        created_episodes = []
        try:
            db.execute("BEGIN IMMEDIATE")
            for item in items:
                exists = db.execute(
                    "SELECT 1 FROM products WHERE parent_id=? AND category='episode' AND episode_number=? AND active=1 AND deleted_at IS NULL",
                    (int(session["parent_id"]), int(item["episode_number"])),
                ).fetchone()
                if exists:
                    raise RuntimeError(f"Episode slot {item['episode_number']} was filled before finalization")
                duplicate_now = _find_episode_duplicate(
                    int(session["parent_id"]), item["file_id"], item["file_unique_id"], item["file_name"]
                )
                if duplicate_now:
                    raise RuntimeError("Uploaded file became a duplicate before finalization")
                cur = db.execute(
                    "INSERT INTO products(name,category,price,file_id,file_type,parent_id,active,published_at,source_chat_id,source_message_id,episode_number,file_unique_id,file_name) "
                    "VALUES(?,?,?,?,?,?,1,?,?,?,?,?,?)",
                    (str(int(item["episode_number"])), "episode",
                     0, item["file_id"], item["file_type"],
                     int(session["parent_id"]), stamp(), int(item["source_chat_id"]),
                     int(item["source_message_id"]), int(item["episode_number"]),
                     item["file_unique_id"], item["file_name"]),
                )
                created_episodes.append((int(cur.lastrowid), int(item["episode_number"])))
            log_admin(uid, "independent_add_episodes",
                      f"series_id={int(session['parent_id'])}; session_id={session_id}; "
                      f"episodes={[number for _episode_id, number in created_episodes]}")
            db.execute("UPDATE independent_upload_sessions SET status='completed',updated_at=? WHERE id=?", (stamp(), session_id))
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Independent upload finalization failed session=%s", session_id)
            await q.answer("ثبت در آرشیو انجام نشد؛ اطلاعات صف حفظ شده است.", show_alert=True)
            return
        context.user_data.pop("admin_state", None)
        context.user_data.pop("ind_upload_session_id", None)
        buyer_sent = buyer_failed = vip_eligible = vip_sent = vip_failed = 0
        for episode_id, episode_number in created_episodes:
            buyers = db.execute(
                "SELECT DISTINCT user_id FROM orders WHERE product_id=? AND status='approved'",
                (int(session["parent_id"]),),
            ).fetchall()
            for buyer in buyers:
                try:
                    await context.bot.send_message(
                        chat_id=buyer["user_id"],
                        text=(f"📺 قسمت جدید سریال «{session['parent_name']}» اضافه شد: قسمت {episode_number:02d}\n"
                              "برای دریافت این قسمت، همان لینک اختصاصی کل سریال را که هنگام خرید دریافت کردید باز کنید."),
                        protect_content=int(buyer["user_id"]) != int(ADMIN_ID),
                    )
                    log_content_delivery(buyer["user_id"], episode_id, "purchase", "new_episode_notice")
                    buyer_sent += 1
                except Exception:
                    buyer_failed += 1
                    log.exception("Independent upload buyer notice failed user=%s episode=%s", buyer["user_id"], episode_id)
            vip_stats = await deliver_new_content_to_active_vips(context, episode_id, notify_admin=False)
            if vip_stats:
                vip_eligible += int(vip_stats.get("eligible", 0))
                vip_sent += int(vip_stats.get("sent", 0))
                vip_failed += int(vip_stats.get("failed", 0))
        await q.edit_message_text(
            f"✅ {len(created_episodes)} قسمت با شماره‌های مطابق نام فایل در آرشیو سریال «{session['parent_name']}» ثبت شد.\n\n"
            f"خریداران دارای خرید تأییدشده — موفق: {buyer_sent} | ناموفق: {buyer_failed}\n"
            f"مشترکان VIP واجد شرایط — {vip_eligible} | ارسال موفق: {vip_sent} | ناموفق/در صف تلاش مجدد: {vip_failed}"
        )
        return

    if action.startswith("ind_up_cancel_"):
        if not is_admin(uid):
            return
        try:
            session_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            return
        db.execute("UPDATE independent_upload_sessions SET status='cancelled',updated_at=? WHERE id=? AND admin_id=? AND status='collecting'", (stamp(), session_id, uid))
        db.commit()
        context.user_data.pop("admin_state", None)
        context.user_data.pop("ind_upload_session_id", None)
        await q.edit_message_text("صف آپلود جدید لغو شد؛ مسیرهای قدیمی تغییری نکردند.")
        return

    if action in ("movies", "archive_movies") or action.startswith("movie_"):
        await q.answer("در نسخه فعلی Diamond VIP فقط سریال‌ها و قسمت‌های آن‌ها پشتیبانی می‌شوند.", show_alert=True)
        return

    # Administrators must enter the management archive from the Series shortcut.
    # The customer catalog uses product_<id> callbacks that intentionally show
    # purchase buttons; routing an admin through that path caused the admin
    # home screen to look like a customer purchase flow. Keep customer behavior
    # unchanged, but send the administrator's Series shortcut to the series archive.
    if action == "series" and is_admin(uid):
        action = "archive_series"

    if is_admin(uid) and not admin_can_callback(uid, action):
        await q.answer("سطح دسترسی شما اجازه انجام این عملیات را نمی‌دهد.", show_alert=True)
        return

    # Handle upload-queue refresh before generic navigation/menu processing.
    # This callback must only edit the message containing the clicked button;
    # it must never emit a new status or navigation message.
    if action == "episode_batch_queue_status" or action.startswith("episode_batch_queue_status_"):
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        # Acknowledge the Telegram callback immediately so its loading spinner
        # closes while the persisted session is being refreshed.
        await q.answer()
        requested_session_id = None
        if action.startswith("episode_batch_queue_status_"):
            try:
                requested_session_id = int(action.rsplit("_", 1)[1])
            except (TypeError, ValueError):
                await _edit_episode_batch_status(
                    context.bot,
                    {"status_message_id": q.message.message_id,
                     "status_chat_id": q.message.chat_id},
                    q.message.chat_id,
                    "شناسه صف معتبر نیست.",
                    None,
                )
                return
        # Resolve the queue directly from SQLite for every manual refresh.
        # Refresh by the callback's session ID, including closed sessions. The
        # persisted rows are the source of truth, not the in-memory user_data cache.
        if requested_session_id is None:
            cached = context.user_data.get("episode_batch_collect") or {}
            requested_session_id = cached.get("session_id")
        collecting = None
        if requested_session_id is not None:
            collecting = _load_episode_batch_collecting(
                int(requested_session_id), include_closed=True
            )
        if not collecting:
            await _edit_episode_batch_status(
                context.bot,
                {"status_message_id": q.message.message_id,
                 "status_chat_id": q.message.chat_id},
                q.message.chat_id,
                "این نوبت آپلود در پایگاه داده پیدا نشد.",
                None,
            )
            return
        # Always edit the message containing the clicked button. For an active
        # session, also persist it so incoming files keep editing this same message.
        collecting["status_message_id"] = q.message.message_id
        collecting["status_chat_id"] = q.message.chat_id
        status_text, status_markup = _episode_batch_queue_view(collecting)
        if collecting.get("status") != "collecting":
            # Closed sessions are read-only: retain a refresh button, but do not
            # expose controls that could mutate an already completed/cancelled batch.
            status_markup = TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "🔄 به‌روزرسانی وضعیت",
                    callback_data=f"episode_batch_queue_status_{int(collecting['session_id'])}"
                )
            ]])
        else:
            context.user_data["episode_batch_collect"] = collecting
            context.user_data["admin_state"] = "episode_batch_collect"
            _save_episode_batch_status_reference(collecting)
        await _edit_episode_batch_status(
            context.bot, collecting, q.message.chat_id, status_text, status_markup
        )
        return

    # DVB-004: process receipt deletion confirmation before navigation and other
    # callback routing. This destructive action must never be swallowed by a
    # generic page handler.
    if action.startswith("receipt_delete_confirm_"):
        if not is_admin(uid):
            await raw_q.message.reply_text("فقط مدیر مجاز است.")
            return
        try:
            oid = int(action.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            await raw_q.message.reply_text("شناسه سفارش نامعتبر است.")
            return
        log.info("DVB-004 receipt deletion confirmation received admin=%s order_id=%s", uid, oid)
        try:
            deletion = delete_archived_order_and_receipt(oid, uid)
        except Exception as exc:
            log.exception("DVB-006 failed deleting receipt/order order_id=%s", oid)
            await raw_q.message.reply_text(f"حذف انجام نشد. خطای ثبت‌شده: {type(exc).__name__}")
            return
        if deletion is None:
            await raw_q.message.reply_text("این سفارش و رسید قبلاً حذف شده‌اند یا در آرشیو وجود ندارند.")
            await render_receipt_archive(raw_q.message, context, edit=True)
            return
        sales_deduction = int(deletion["sales_deduction"])
        # A repeated confirmation finds no rows and cannot deduct sales twice.
        if sales_deduction:
            financial_note = f"مبلغ {money(sales_deduction)} از فروش تأییدشده کسر شد."
        else:
            financial_note = "این رسید در فروش تأییدشده محاسبه نشده بود؛ مبلغ فروش تغییری نکرد."
        await raw_q.message.reply_text(
            f"✅ سفارش/رسید شماره #{oid} حذف شدند.\n{financial_note}\n"
            "آمار داشبورد و گزارش فروش از اطلاعات باقی‌مانده محاسبه می‌شود."
        )
        await render_receipt_archive(raw_q.message, context, edit=True)
        return

    # Dedicated administrator flow: choose a series, choose an episode,
    # then enter its new number. The existing safe swap logic is reused.
    if action == "episode_renumber_menu":
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        series_rows = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND deleted_at IS NULL ORDER BY name COLLATE NOCASE"
        ).fetchall()
        if not series_rows:
            await q.message.reply_text("هنوز سریالی در آرشیو ثبت نشده است.", reply_markup=persistent_admin_keyboard("admin"))
            return
        buttons = [[InlineKeyboardButton(str(row["name"])[:55], callback_data=f"episode_renumber_series_{int(row['id'])}")] for row in series_rows]
        buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="back")])
        await q.message.reply_text("🔢 تغییر شماره قسمت\nابتدا سریال را انتخاب کنید:", reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if action.startswith("episode_renumber_series_"):
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه سریال نامعتبر است.")
            return
        series = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series:
            await q.message.reply_text("سریال موردنظر پیدا نشد.")
            return
        episodes = db.execute(
            "SELECT id,name,episode_number,file_name,file_id FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL ORDER BY episode_number,id",
            (series_id,)
        ).fetchall()
        if not episodes:
            await q.message.reply_text(f"برای سریال «{series['name']}» هنوز قسمتی ثبت نشده است.", reply_markup=TelegramInlineKeyboardMarkup([[InlineKeyboardButton("🔙 انتخاب سریال", callback_data="episode_renumber_menu")]]))
            return
        rows = []
        for ep in episodes:
            num = _episode_display_number(ep)
            label = f"قسمت {num:02d}" if num > 0 else f"قسمت بدون شماره #{int(ep['id'])}"
            if not ep["file_id"]:
                label += " (بدون فایل)"
            rows.append([InlineKeyboardButton(label[:60], callback_data=f"episode_renumber_pick_{int(ep['id'])}")])
        rows.append([InlineKeyboardButton("🔙 انتخاب سریال دیگر", callback_data="episode_renumber_menu")])
        await q.message.reply_text(f"سریال: «{series['name']}»\nقسمتی را که می‌خواهید شماره‌اش تغییر کند انتخاب کنید:", reply_markup=TelegramInlineKeyboardMarkup(rows))
        return

    if action.startswith("episode_renumber_pick_"):
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        try:
            episode_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه قسمت نامعتبر است.")
            return
        episode = db.execute("SELECT id,name,parent_id,episode_number FROM products WHERE id=? AND category='episode' AND deleted_at IS NULL", (episode_id,)).fetchone()
        if not episode:
            await q.message.reply_text("قسمت موردنظر دیگر در آرشیو موجود نیست.")
            return
        context.user_data["archive_edit_episode_id"] = episode_id
        context.user_data["archive_edit_episode_parent_id"] = int(episode["parent_id"] or 0)
        context.user_data["admin_state"] = "archive_edit_episode_number"
        current = _episode_display_number(episode)
        await q.message.reply_text(
            f"سریال و قسمت انتخاب شد. شماره فعلی: {current:02d}\nشماره جدید را وارد کنید.\nاگر شماره جدید متعلق به قسمت دیگری باشد، شماره این دو قسمت جابه‌جا می‌شود؛ فایل‌ها و سوابق حفظ می‌شوند.",
            reply_markup=persistent_back_only_keyboard())
        return

    if action == "episode_single_delete_confirm":
        if not is_admin(uid):
            return
        pending = context.user_data.get("pending_single_episode") or {}
        if not pending.get("can_delete"):
            await q.message.reply_text("این فایل از قبل در آرشیو بوده یا قابل حذف امن نیست.")
            return
        await q.message.reply_text(
            "آیا فقط همین فایل تازه‌واردِ در انتظار شماره‌گذاری حذف شود؟",
            reply_markup=TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton("بله، حذف شود", callback_data="episode_single_delete_yes"),
                InlineKeyboardButton("خیر، نگه‌دار", callback_data="episode_single_delete_cancel"),
            ]]),
        )
        return

    if action == "episode_single_delete_yes":
        if not is_admin(uid):
            return
        pending = context.user_data.get("pending_single_episode") or {}
        deleted = _delete_pending_single_episode(pending)
        if not deleted:
            await q.message.reply_text("حذف انجام نشد؛ فایل پیدا نشد یا دیگر شرایط حذف امن را ندارد.")
            return
        telegram_deleted = False
        source_chat_id = deleted.get("source_chat_id") or pending.get("source_chat_id")
        source_message_id = deleted.get("source_message_id") or pending.get("source_message_id")
        if source_chat_id and source_message_id:
            try:
                await context.bot.delete_message(
                    chat_id=int(source_chat_id), message_id=int(source_message_id)
                )
                telegram_deleted = True
            except Exception as exc:
                log.info("PENDING_EPISODE_SOURCE_MESSAGE_DELETE_SKIPPED id=%s error=%s",
                         deleted["product_id"], exc)
        context.user_data.pop("pending_single_episode", None)
        context.user_data["admin_state"] = None
        result_text = "فایل از آرشیو حذف شد."
        result_text += (" پیام آپلود تلگرام نیز حذف شد." if telegram_deleted
                        else " پیام آپلود تلگرام باقی ماند؛ اما رکورد آرشیو حذف شد.")
        await q.message.reply_text(result_text, reply_markup=persistent_admin_keyboard("content"))
        return

    if action == "episode_single_delete_cancel":
        if not is_admin(uid):
            return
        await q.message.reply_text("حذف لغو شد؛ فایل محفوظ است. شماره قسمت را وارد کنید.")
        return

    if action == "episode_single_cancel":
        if not is_admin(uid):
            return
        pending = context.user_data.pop("pending_single_episode", None) or {}
        context.user_data["admin_state"] = None
        if pending.get("pending_product_id"):
            await q.message.reply_text(f"شماره‌گذاری متوقف شد؛ فایل همچنان در آرشیو سریال محفوظ و غیرفعال است (شناسه #{pending['pending_product_id']}). هر زمان خواستید از آرشیو برای آن شماره تعیین کنید.", reply_markup=persistent_admin_keyboard("content"))
        else:
            await q.message.reply_text("❌ مرحله تأیید لغو شد؛ فایل جدیدی در آرشیو ثبت نشد.", reply_markup=persistent_admin_keyboard("content"))
        return

    if action == "episode_single_confirm":
        if not is_admin(uid):
            return
        pending = context.user_data.get("pending_single_episode") or {}
        if not pending:
            await q.message.reply_text("فایل در انتظار تأیید پیدا نشد؛ دوباره آپلود کنید.")
            return
        context.user_data["admin_state"] = "episode_single_name"
        await q.message.reply_text(
            f"شماره قسمت {int(pending.get('episode_number') or 0):02d} تأیید شد. نام نمایشی قسمت را بفرستید تا ثبت نهایی انجام شود.",
            reply_markup=persistent_back_only_keyboard())
        return

    if action == "episode_single_edit_number":
        if not is_admin(uid):
            return
        pending = context.user_data.get("pending_single_episode") or {}
        if not pending:
            await q.message.reply_text("فایل در انتظار اصلاح پیدا نشد؛ دوباره آپلود کنید.")
            return
        context.user_data["admin_state"] = "episode_single_number"
        await q.message.reply_text("شماره صحیح قسمت را وارد کنید (۱ تا ۹۹۹۹). پس از بررسی، دوباره تأیید می‌گیرید.",
                                   reply_markup=persistent_back_only_keyboard())
        return

    if action.startswith("episode_batch_start_count_"):
        if not is_admin(uid):
            return
        try:
            parent_id = int(action.rsplit("_", 1)[1])
        except (TypeError, ValueError):
            return
        parent = db.execute(
            "SELECT id,name,planned_episode_count FROM products "
            "WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,)
        ).fetchone()
        missing_slots = _episode_missing_slots(parent_id, parent["planned_episode_count"]) if parent else []
        if not parent or not missing_slots:
            await q.message.reply_text("قسمت خالی برای دریافت وجود ندارد.")
            return
        context.user_data["pending_parent_series"] = int(parent_id)
        context.user_data["pending_episode_batch_slots"] = missing_slots
        context.user_data["admin_state"] = "episode_batch_count_input"
        await q.message.reply_text(
            f"چند فایل می‌خواهید برای سریال «{parent['name']}» دریافت کنید؟ "
            f"از ۱ تا {len(missing_slots)} عدد وارد کنید.",
            reply_markup=persistent_back_only_keyboard()
        )
        return

    if action.startswith("episode_batch_start_all_"):
        if not is_admin(uid):
            return
        try:
            parent_id = int(action.rsplit("_", 1)[1])
        except (TypeError, ValueError):
            return
        parent = db.execute(
            "SELECT id,name,planned_episode_count FROM products "
            "WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,)
        ).fetchone()
        if not parent:
            await q.message.reply_text("سریال انتخاب‌شده در دسترس نیست؛ دوباره انتخاب کنید.")
            return
        missing_slots = _episode_missing_slots(parent_id, parent["planned_episode_count"])
        if not missing_slots:
            await q.message.reply_text("قسمت خالی برای دریافت وجود ندارد.")
            return
        cur = db.execute(
            "INSERT INTO episode_batch_sessions(parent_id,expected_count,status,created_at,updated_at) "
            "VALUES(?,?,'collecting',?,?)",
            (parent_id, len(missing_slots), stamp(), stamp())
        )
        db.commit()
        collecting = {
            "session_id": int(cur.lastrowid), "parent_id": parent_id,
            "parent_name": parent["name"], "items": [],
            "expected_count": len(missing_slots), "target_numbers": missing_slots
        }
        context.user_data["episode_batch_collect"] = collecting
        context.user_data["admin_state"] = "episode_batch_collect"
        status_text, status_markup = _episode_batch_queue_view(collecting)
        status_message = await q.message.reply_text(status_text, reply_markup=status_markup)
        collecting["status_message_id"] = status_message.message_id
        collecting["status_chat_id"] = status_message.chat_id
        _save_episode_batch_status_reference(collecting)
        return

    if action.startswith("episode_batch_resume_"):
        if not is_admin(uid): return
        try: session_id = int(action.rsplit("_", 1)[1])
        except ValueError: return
        session = db.execute("SELECT s.*,p.name AS parent_name FROM episode_batch_sessions s JOIN products p ON p.id=s.parent_id WHERE s.id=? AND s.status='collecting' AND p.category='series' AND p.active=1 AND p.deleted_at IS NULL", (session_id,)).fetchone()
        if not session:
            await q.message.reply_text("صف ذخیره‌شده برای ادامه پیدا نشد.")
            return
        saved = db.execute("SELECT file_id,file_type,source_chat_id,source_message_id,file_unique_id,file_name FROM episode_batch_items WHERE session_id=? ORDER BY source_message_id", (session_id,)).fetchall()
        collecting = {"session_id": session_id, "parent_id": int(session["parent_id"]), "parent_name": session["parent_name"], "expected_count": int(session["expected_count"]),
                      "target_numbers": _episode_missing_slots(int(session["parent_id"])),
                      "items": [{"file_id": r["file_id"], "file_type": r["file_type"],
                                 "file_unique_id": r["file_unique_id"], "file_name": r["file_name"],
                                 "episode_number": _episode_filename_number(r["file_name"]),
                                 "source_chat_id": r["source_chat_id"], "message_id": r["source_message_id"]}
                                for r in saved]}
        context.user_data["episode_batch_collect"] = collecting
        context.user_data["admin_state"] = "episode_batch_collect"
        # Reuse the selected session message as the live queue status message.
        collecting["status_message_id"] = q.message.message_id
        collecting["status_chat_id"] = q.message.chat_id
        _save_episode_batch_status_reference(collecting)
        status_text, status_markup = _episode_batch_queue_view(collecting)
        await _edit_episode_batch_status(
            context.bot, collecting, q.message.chat_id, status_text, status_markup
        )
        return

    if action == "episode_batch_cancel_waiting":
        if not is_admin(uid): return
        collecting = context.user_data.get("episode_batch_collect")
        if not collecting:
            await q.message.reply_text("صف دریافت فعالی وجود ندارد.")
            return
        received = len(collecting.get("items", []))
        expected = int(collecting.get("expected_count", received))
        if received >= expected:
            await q.message.reply_text("فایل در انتظاری وجود ندارد.")
            return
        status_text, status_markup = _episode_batch_queue_view(collecting, confirming=True)
        await _edit_episode_batch_status(context.bot, collecting, q.message.chat_id, status_text + "\n\n⚠️ فقط جایگاه‌های دریافت‌نشده لغو می‌شوند؛ فایل‌های دریافت‌شده باقی می‌مانند و چیزی از آرشیو حذف نمی‌شود.", status_markup)
        return

    if action == "episode_batch_cancel_waiting_yes":
        if not is_admin(uid): return
        collecting = context.user_data.get("episode_batch_collect")
        if not collecting:
            await q.message.reply_text("صف دریافت فعالی وجود ندارد.")
            return
        received = len(collecting.get("items", []))
        if not received:
            session_id = collecting.get("session_id")
            if session_id:
                db.execute(
                    "UPDATE episode_batch_sessions SET status='cancelled',updated_at=? WHERE id=? AND status='collecting'",
                    (stamp(), int(session_id))
                )
                db.commit()
            context.user_data.pop("episode_batch_collect", None)
            context.user_data.pop("admin_state", None)
            await _edit_episode_batch_status(
                context.bot, collecting, q.message.chat_id,
                "✅ صف خالی لغو شد؛ هیچ فایلی ثبت یا از آرشیو حذف نشد.",
                TelegramInlineKeyboardMarkup([[InlineKeyboardButton("🗃 بازگشت به آرشیو سریال‌ها", callback_data="archive_series")],
                                              [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")]])
            )
            return
        collecting["expected_count"] = received
        if collecting.get("session_id"):
            db.execute("UPDATE episode_batch_sessions SET expected_count=?,updated_at=? WHERE id=?", (received, stamp(), collecting["session_id"]))
            db.commit()
        context.user_data["episode_batch_collect"] = collecting
        await q.message.reply_text(f"✅ دریافت‌نشده‌ها لغو شدند. {received} فایل دریافت‌شده برای پیش‌نمایش آماده است.")
        await _finish_episode_batch_job(context, uid, q.message.chat_id)
        return

    if action == "episode_batch_finish_received":
        if not is_admin(uid): return
        collecting = context.user_data.get("episode_batch_collect")
        if not collecting or not collecting.get("items"):
            await q.message.reply_text("هنوز هیچ فایلی دریافت نشده است.")
            return
        received = len(collecting.get("items", []))
        collecting["publish_received"] = True
        context.user_data["episode_batch_collect"] = collecting
        await _finish_episode_batch_job(context, uid, q.message.chat_id)
        return

    if action == "episode_batch_cancel_all_confirm":
        if not is_admin(uid): return
        collecting = context.user_data.get("episode_batch_collect")
        if not collecting:
            await q.message.reply_text("صف دریافت فعالی وجود ندارد.")
            return
        kb = TelegramInlineKeyboardMarkup([[InlineKeyboardButton("⚠️ تأیید لغو کل گروه", callback_data="episode_batch_cancel_all_yes")],
                                           [InlineKeyboardButton("↩️ ادامه دریافت", callback_data="episode_batch_queue_status")]])
        await _edit_episode_batch_status(context.bot, collecting, q.message.chat_id,
            f"آیا کل گروه دریافت لغو شود؟ {len(collecting.get('items', []))} فایل دریافت‌شده ثبت نخواهند شد. هیچ فایل قبلی آرشیو حذف نمی‌شود.", reply_markup=kb)
        return

    if action == "episode_batch_cancel_all_yes":
        if not is_admin(uid): return
        collecting = context.user_data.get("episode_batch_collect") or {}
        if collecting.get("session_id"):
            db.execute("UPDATE episode_batch_sessions SET status='cancelled',updated_at=? WHERE id=?", (stamp(), collecting["session_id"]))
            db.commit()
        context.user_data.pop("episode_batch_collect", None)
        context.user_data.pop("episode_batch_state", None)
        context.user_data.pop("episode_batch_edit_index", None)
        context.user_data.pop("episode_batch_edit_existing_id", None)
        context.user_data.pop("admin_state", None)
        await _edit_episode_batch_status(context.bot, collecting, q.message.chat_id,
            "❌ کل گروه لغو شد؛ فایل‌های موقت ثبت نشدند و آرشیو قبلی دست‌نخورده ماند.",
            TelegramInlineKeyboardMarkup([[InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
                                           InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")]]))
        return

    if action.startswith("episode_batch_move_existing_"):
        if not is_admin(uid):
            return
        state = context.user_data.get("episode_batch_state")
        try:
            existing_id = int(action.rsplit("_", 1)[1])
        except (TypeError, ValueError):
            return
        target = next((x for x in (state or {}).get("combined", [])
                       if x.get("kind") == "existing" and int(x.get("id", -1)) == existing_id), None)
        if not state or target is None:
            await q.message.reply_text("قسمت موجود در پیش‌نمایش پیدا نشد؛ هیچ تغییری انجام نشد.")
            return
        context.user_data["episode_batch_edit_existing_id"] = existing_id
        context.user_data["admin_state"] = "episode_batch_edit_existing_number"
        await q.message.reply_text(
            f"شماره جدید قسمت موجود «{target.get('old_name', '')}» را وارد کنید (۱ تا {len(state.get('combined', []))}).\n"
            "این کار فقط شماره همان فایل آرشیوشده و ترتیب قسمت‌ها را تغییر می‌دهد؛ فایل حذف یا دوباره آپلود نمی‌شود. ذخیره فقط پس از تأیید نهایی انجام می‌شود.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if action.startswith("episode_batch_name_"):
        if not is_admin(uid):
            return
        state = context.user_data.get("episode_batch_state")
        try:
            index = int(action.rsplit("_", 1)[1])
        except (TypeError, ValueError):
            return
        target = next((x for x in (state or {}).get("combined", [])
                       if x.get("kind") == "new" and int(x.get("batch_index", -1)) == index), None)
        if not target:
            await q.message.reply_text("فایل موردنظر در پیش‌نمایش پیدا نشد؛ فایل‌ها را دوباره انتخاب کنید.")
            return
        context.user_data["episode_batch_edit_name_index"] = index
        context.user_data["admin_state"] = "episode_batch_edit_name"
        await q.message.reply_text(
            f"نام دلخواه قسمت برای فایل شماره {index + 1} را بفرستید.\n"
            "نام دقیقاً همان‌طور که وارد می‌کنید ذخیره می‌شود؛ شماره قسمت استخراج‌شده از نام فایل تغییر نمی‌کند؛ فقط نام نمایشی قسمت ویرایش می‌شود.",
            reply_markup=persistent_back_only_keyboard())
        return

    if action.startswith("episode_batch_edit_"):
        if not is_admin(uid):
            return
        state = context.user_data.get("episode_batch_state")
        try:
            index = int(action.rsplit("_", 1)[1])
        except (TypeError, ValueError):
            return
        if not state or not any(x.get("kind") == "new" and x.get("batch_index") == index for x in state.get("combined", [])):
            await q.message.reply_text("فهرست آپلود منقضی شده است؛ فایل‌ها را دوباره انتخاب کنید.")
            return
        context.user_data["episode_batch_edit_index"] = index
        context.user_data["admin_state"] = "episode_batch_edit_number"
        await q.message.reply_text(
            f"شماره جدید فایل {index + 1} را وارد کنید (۱ تا ۹۹۹۹).\n"
            "پس از تغییر، شماره تمام قسمت‌های بعد از آن به‌صورت خودکار جابه‌جا می‌شود؛ هنوز چیزی در دیتابیس ثبت نمی‌شود.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if action == "episode_batch_cancel":
        if not is_admin(uid):
            return
        context.user_data.pop("episode_batch_state", None)
        context.user_data.pop("episode_batch_edit_index", None)
        context.user_data.pop("episode_batch_edit_existing_id", None)
        context.user_data.pop("episode_batch_edit_name_index", None)
        context.user_data.pop("admin_state", None)
        try:
            await raw_q.message.edit_text("❌ عملیات افزودن فایل‌ها لغو شد؛ هیچ فایلی ثبت نشد و آرشیو قبلی تغییر نکرد.")
        except Exception:
            await q.message.reply_text("❌ عملیات افزودن فایل‌ها لغو شد؛ هیچ فایلی ثبت نشد.")
        return

    if action.startswith("episode_batch_delete_pending_"):
        if not is_admin(uid):
            return
        state = context.user_data.get("episode_batch_state")
        try:
            index = int(action.rsplit("_", 1)[1])
        except (TypeError, ValueError):
            return
        item = next((x for x in (state or {}).get("combined", [])
                     if x.get("kind") == "pending_saved" and int(x.get("batch_index", -1)) == index), None)
        if not state or not item:
            await q.message.reply_text("فایل نامشخص در پیش‌نمایش پیدا نشد.")
            return
        deleted = _delete_pending_single_episode({
            "pending_product_id": item.get("pending_product_id"),
            "parent_id": state.get("parent_id"),
            "can_delete": bool(item.get("pending_created")),
        })
        if not deleted:
            await q.message.reply_text("حذف امن این فایل ممکن نشد؛ رکوردی از آرشیو حذف نشد.")
            return
        if deleted.get("source_chat_id") and deleted.get("source_message_id"):
            try:
                await context.bot.delete_message(
                    chat_id=int(deleted["source_chat_id"]),
                    message_id=int(deleted["source_message_id"])
                )
            except Exception as exc:
                log.info("Could not delete source message for removed pending batch file: %s", exc)
        item["kind"] = "deleted"
        state["pending_saved_count"] = max(0, int(state.get("pending_saved_count", 0)) - 1)
        context.user_data["episode_batch_state"] = state
        preview_text, preview_markup = _episode_batch_preview(state)
        try:
            await q.message.edit_text(preview_text, reply_markup=preview_markup)
        except Exception as exc:
            log.exception("Could not refresh batch preview after deleting unresolved file: %s", exc)
            await q.message.reply_text("فایل حذف شد؛ برای دیدن فهرست به‌روز، پیش‌نمایش را دوباره باز کنید.")
        return

    if action == "episode_batch_confirm":
        if not is_admin(uid):
            return
        state = context.user_data.get("episode_batch_state")
        if not state:
            await q.message.reply_text("پیش‌نمایش فایل‌ها پیدا نشد؛ هیچ تغییری انجام نشد.")
            return
        parent_id = state["parent_id"]
        parent = db.execute(
            "SELECT id,name FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,),
        ).fetchone()
        current_rows = db.execute(
            "SELECT id,episode_number,name,file_name FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL",
            (parent_id,),
        ).fetchall()
        current_snapshot = [(int(r["id"]), _episode_display_number(r), str(r["name"] or ""), str(r["file_name"] or "")) for r in current_rows]
        if not parent or current_snapshot != state.get("existing_snapshot", []):
            await q.message.reply_text("فهرست قسمت‌های سریال از زمان پیش‌نمایش تغییر کرده است. برای جلوگیری از جابه‌جایی اشتباه، عملیات متوقف شد؛ دوباره فایل‌ها را انتخاب کنید.")
            context.user_data.pop("episode_batch_state", None)
            context.user_data.pop("admin_state", None)
            return
        combined = state["combined"]
        new_items = sorted([x for x in combined if x.get("kind") == "new"], key=lambda x: x["batch_index"])
        unnamed = [x for x in new_items if not str(x.get("episode_name") or "").strip()]
        if unnamed:
            await q.message.reply_text("برای بعضی فایل‌ها شماره از نام فایل استخراج نشده است؛ نام قسمت را از دکمه ویرایش به‌صورت دستی وارد کنید.")
            return
        changed_existing = []
        if not new_items and not changed_existing:
            await q.message.reply_text("فایل جدید یا تغییر شماره‌ای برای ذخیره وجود ندارد.")
            return
        try:
            db.execute("BEGIN IMMEDIATE")
            # Recheck identity/name duplicates while holding the write lock.
            # The preview is not a reservation: another upload may have been
            # registered or queued before the administrator confirms this batch.
            for item in new_items:
                duplicate = _find_episode_duplicate(
                    parent_id, item.get("file_id"), item.get("file_unique_id"),
                    item.get("file_name"), exclude_session_id=state.get("session_id")
                )
                if duplicate:
                    db.rollback()
                    await q.message.reply_text(
                        "⚠️ این قسمت در همین سریال از زمان پیش‌نمایش ثبت یا در صف قرار گرفته است؛ "
                        "برای جلوگیری از ثبت تکراری، ذخیره فایل‌ها متوقف شد. لطفاً فایل‌های باقی‌مانده را دوباره بررسی کنید."
                    )
                    context.user_data.pop("episode_batch_state", None)
                    context.user_data.pop("admin_state", None)
                    return
            # Move existing numbers out of the way first, then assign final
            # contiguous positions. File IDs and all delivery metadata stay intact.
            for item in combined:
                if item.get("kind") == "new":
                    number = int(item["new_number"])
                    db.execute(
                        "INSERT INTO products(name,category,price,file_id,file_type,parent_id,published_at,source_chat_id,source_message_id,episode_number,file_unique_id,file_name) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (str(item["episode_name"]).strip(), "episode", 0, item["file_id"], item["file_type"], parent_id,
                         stamp(), item["source_chat_id"], item["message_id"], number, item.get("file_unique_id"), item.get("file_name")),
                    )
                    item["created_id"] = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            log_admin(uid, "bulk_add_episodes", f"series_id={parent_id}; new_count={len(new_items)}; numbering={[(x['batch_index'], x['new_number']) for x in new_items]}")
            session_id = state.get("session_id")
            expected_total = int(state.get("expected_count", state.get("received_count", len(new_items))))
            received_now = int(state.get("received_count", len(new_items)))
            remaining_uploads = max(0, expected_total - received_now)
            if session_id:
                if remaining_uploads:
                    db.execute("DELETE FROM episode_batch_items WHERE session_id=?", (session_id,))
                    db.execute("UPDATE episode_batch_sessions SET expected_count=?,status='collecting',updated_at=? WHERE id=?",
                               (remaining_uploads, stamp(), session_id))
                else:
                    db.execute("UPDATE episode_batch_sessions SET status='completed',updated_at=? WHERE id=?", (stamp(), session_id))
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Bulk episode insert failed series_id=%s", parent_id)
            await q.message.reply_text("ثبت فایل‌ها انجام نشد و تغییرات دیتابیس برگشت داده شد. لطفاً دوباره تلاش کنید.")
            return
        context.user_data.pop("episode_batch_state", None)
        context.user_data.pop("episode_batch_edit_index", None)
        context.user_data.pop("episode_batch_edit_existing_id", None)
        context.user_data.pop("episode_batch_edit_name_index", None)
        context.user_data.pop("admin_state", None)
        duplicate_count = (
            sum(1 for x in combined if x.get("kind") in ("duplicate", "duplicate_number", "invalid"))
            + int(state.get("pending_saved_count", 0))
        )
        success_lines = [f"✅ ثبت فایل‌های سریال «{parent['name']}» با موفقیت انجام شد.",
                         f"فایل‌های دریافت‌شده از تلگرام: {int(state.get('received_count', len(new_items) + duplicate_count))} از {int(state.get('expected_count', len(new_items) + duplicate_count))}",
                         f"فایل‌های جدید ثبت‌شده: {len(new_items)}",
                         f"فایل‌های تکراری یا دارای شماره نامعتبر/اشغال‌شده: {duplicate_count}",
                         f"قسمت‌های موجود با شماره اصلاح‌شده: {len(changed_existing)}"]
        if changed_existing:
            success_lines.append("تغییر شماره قسمت‌ها:")
            for item in sorted(changed_existing, key=lambda x: int(x.get("old_number", 0))):
                success_lines.append(f"قسمت {int(item['old_number']):02d} ← قسمت {int(item['new_number']):02d}")
        success_lines.append(f"فایل‌های تکراریِ ثبت‌نشده: {duplicate_count}")
        success_text = "\n".join(success_lines)
        # Keep all administrative feedback in the single confirmation message.
        # Customer-facing episode notices and VIP deliveries remain individual
        # and unchanged; only the extra admin chat messages are consolidated.
        buyer_sent_total = buyer_failed_total = 0
        vip_eligible_total = vip_sent_total = vip_failed_total = 0
        for item in new_items:
            episode_id = item.get("created_id")
            buyers = db.execute(
                "SELECT DISTINCT user_id FROM orders WHERE product_id=? AND status='approved'", (parent_id,)
            ).fetchall()
            for buyer in buyers:
                try:
                    await context.bot.send_message(
                        chat_id=buyer["user_id"],
                        text=(f"📺 قسمت جدید سریال «{parent['name']}» اضافه شد: قسمت {item['new_number']:02d}\n"
                              "برای دریافت این قسمت، همان لینک اختصاصی کل سریال را که هنگام خرید دریافت کردید باز کنید."),
                        protect_content=int(buyer["user_id"]) != int(ADMIN_ID),
                    )
                    log_content_delivery(buyer["user_id"], episode_id, "purchase", "new_episode_notice")
                    buyer_sent_total += 1
                except Exception:
                    buyer_failed_total += 1
                    log.exception("New episode notice failed user=%s episode=%s", buyer["user_id"], episode_id)
            vip_stats = await deliver_new_content_to_active_vips(context, episode_id, notify_admin=False)
            if vip_stats:
                vip_eligible_total += int(vip_stats.get("eligible", 0))
                vip_sent_total += int(vip_stats.get("sent", 0))
                vip_failed_total += int(vip_stats.get("failed", 0))
        success_lines.extend([
            "", "📬 گزارش یکپارچه اطلاع‌رسانی:",
            f"خریداران دارای خرید تأییدشده — موفق: {buyer_sent_total} | ناموفق: {buyer_failed_total}",
            f"مشترکان VIP واجد شرایط — {vip_eligible_total} | ارسال موفق: {vip_sent_total} | ناموفق/در صف تلاش مجدد: {vip_failed_total}",
            "گزارش‌های جداگانه هر قسمت در چت مدیر ارسال نشدند."
        ])
        final_text = "\n".join(success_lines)
        if remaining_uploads and session_id:
            collecting = {
                "session_id": int(session_id), "parent_id": int(parent_id),
                "parent_name": parent["name"], "expected_count": int(remaining_uploads),
                "items": [], "status_message_id": raw_q.message.message_id,
                "status_chat_id": raw_q.message.chat_id,
            }
            context.user_data["episode_batch_collect"] = collecting
            context.user_data["admin_state"] = "episode_batch_collect"
            queue_text, queue_markup = _episode_batch_queue_view(collecting)
            try:
                await raw_q.message.edit_text(
                    final_text + "\n\n📥 آپلود هنوز باز است؛ فایل‌های ثبت‌شده در آرشیو قرار گرفتند. "
                    "فایل‌های باقی‌مانده را هر زمان آماده شد ارسال کنید.\n\n" + queue_text,
                    reply_markup=queue_markup,
                )
            except Exception as exc:
                error_text = str(exc).lower()
                log.exception(
                    "Could not update the existing partial-upload status message "
                    "(chat_id=%s, message_id=%s, session_id=%s)",
                    raw_q.message.chat_id, raw_q.message.message_id, session_id
                )
                uneditable = any(token in error_text for token in (
                    "message can't be edited", "message to edit not found",
                    "message identifier is not specified"
                ))
                if uneditable:
                    try:
                        sent = await context.bot.send_message(
                            chat_id=raw_q.message.chat_id,
                            text=final_text + "\n\n📥 آپلود هنوز باز است؛ فایل‌های ثبت‌شده در آرشیو قرار گرفتند. "
                                 "فایل‌های باقی‌مانده را هر زمان آماده شد ارسال کنید.\n\n" + queue_text,
                            reply_markup=queue_markup,
                        )
                        collecting["status_chat_id"] = sent.chat_id
                        collecting["status_message_id"] = sent.message_id
                        _save_episode_batch_status_reference(collecting)
                    except Exception:
                        log.exception(
                            "Could not send fallback partial-upload status "
                            "(chat_id=%s, session_id=%s)",
                            raw_q.message.chat_id, session_id
                        )
        else:
            try:
                await raw_q.message.edit_text(final_text)
            except Exception as exc:
                error_text = str(exc).lower()
                if "message is not modified" not in error_text:
                    log.exception(
                        "Could not update the existing bulk episode final summary "
                        "(chat_id=%s, message_id=%s)",
                        raw_q.message.chat_id, raw_q.message.message_id
                    )
                    uneditable = any(token in error_text for token in (
                        "message can't be edited", "message to edit not found",
                        "message identifier is not specified"
                    ))
                    if uneditable:
                        try:
                            await context.bot.send_message(
                                chat_id=raw_q.message.chat_id,
                                text=final_text,
                            )
                        except Exception:
                            log.exception(
                                "Could not send fallback bulk episode final summary "
                                "(chat_id=%s, message_id=%s)",
                                raw_q.message.chat_id, raw_q.message.message_id
                            )
        return

    # Navigation history stores only page-level actions, never payment/admin mutations.
    # Every screen-changing callback must participate in the same navigation
    # history. Keep parameterized page routes here as prefixes so Back works
    # from episode lists, archive item actions, price editors and subscription
    # management sub-pages too (not only from the top-level menus).
    nav_prefixes = (
        "product_", "plan_", "episodes_", "viewseries_", "archive_",
        "series_finish_", "series_reopen_", "vip_edit_", "vip_setprice_",
        "vip_toggle_", "vip_plan_toggle_", "bulkprice_", "pickprice_", "seriesprice_",
        "sub_suspend_", "sub_resume_", "deactivate_", "activate_", "delete_",
        "receipt_delete_", "retry_delivery_attempt_", "episode_renumber_series_", "episode_renumber_pick_", "teaser_build_",
        "choose_series_", "episode_page_", "orders_page_", "receipt_page_",
        "episode_batch_count_", "episode_batch_resume_", "customer_history_",
        "history_page_", "vip_history_page_", "vip_migration_review_user_",
        "admin_sec_", "admin_section_page_",
    )
    nav_actions = {
        "home", "series", "vip", "my_subscription",
        "history", "vip_history", "vip_catalog", "view_series", "admin", "manage_products", "vip_migration_review",
        "manage_inactive", "manage_delete", "manage_subscriptions",
        "archive_admin", "archive_series", "archive_search", "series_upload_review",
        "series_status_review", "teaser_series", "episode_renumber_menu", "add_series_new",
        "archive_search_results",
        "catalog_report", "reports", "delivery_report_purchase", "delivery_report_vip", "customers", "customer_lookup", "orders", "receipt_archive", "dashboard",
        "prices", "product_prices", "series_episode_base_price", "failed_deliveries", "add_series", "admin_backup", "admin_restore_prompt",
        "add_episode", "add_series", "series_name_prompt", "series_episode_count_prompt",
        "series_price_choice", "series_price_manual", "manualsub", "finish_price_selection",
        "receipt_filter_customer", "receipt_filter_dates", "receipt_filter_amount", "receipt_filter_status",
    }
    is_back = action == "back"
    if is_back:
        current_before_back = context.user_data.get("current_page")
        if current_before_back == "admin_restore_prompt":
            context.user_data.pop("awaiting_db_restore_upload", None)
            staged_restore = context.user_data.pop("pending_db_restore_path", None)
            if staged_restore:
                try:
                    if os.path.isfile(staged_restore):
                        os.remove(staged_restore)
                except OSError:
                    log.warning("Could not remove cancelled database restore staging file")
        history_stack = context.user_data.setdefault("nav_history", [])
        current_page = str(context.user_data.get("current_page") or "")
        # Back always consumes exactly one recorded navigation level.
        # Workflow-specific cleanup above remains intact; when history is empty,
        # the inference fallback below recovers the appropriate root/section.
        if current_page.startswith("admin_section_page_"):
            section_parts = current_page.split("_")
            section_name = section_parts[3] if len(section_parts) > 3 else "series"
            action = f"admin_sec_{section_name}"
        elif history_stack:
            action = history_stack.pop()
        else:
            # Recover the nearest known admin section when session history is
            # unavailable. An admin section heading itself returns to Admin.
            admin_heading_routes = (
                ("add_episode", ("choose_series_", "episode_batch_")),
                ("add_series_new", ("series_name_prompt", "series_episode_count_prompt", "series_price_choice", "series_price_manual")),
                ("manage_delete", ("delete_",)),
                ("failed_deliveries", ("retry_delivery_attempt_",)),
                ("receipt_archive", ("receipt_delete_",)),
                ("archive_series", ("archive_open_", "archive_preview_", "archive_editname_", "archive_editnumber_", "archive_editprice_", "archive_replace_", "archive_dups_", "series_finish_", "series_reopen_")),
                ("prices", ("vip_edit_", "vip_setprice_", "vip_plan_toggle_")),
                ("vip_catalog", ("vip_toggle_",)),
                ("product_prices", ("seriesprice_", "bulkprice_", "pickprice_")),
                ("pickprice_", ("finish_price_selection",)),
                ("episode_renumber_menu", ("episode_renumber_series_", "episode_renumber_pick_")),
                ("customer_lookup", ("customer_history_",)),
                ("vip_migration_review", ("vip_migration_review_user_",)),
                ("manage_subscriptions", ("sub_suspend_", "sub_resume_")),
                ("teaser_series", ("teaser_build_",)),
                ("archive_search", ("archive_search_results",)),
                ("admin_sec_maintenance", ("admin_backup", "admin_restore_prompt")),
            )
            inferred_heading = next(
                (heading for heading, prefixes in admin_heading_routes
                 if any(current_page == prefix or current_page.startswith(prefix) for prefix in prefixes)),
                None,
            )
            admin_parent_routes = (
                ("admin_sec_series", ("add_episode", "add_series", "add_series_new", "choose_series_", "episode_", "manage_products", "manage_inactive", "manage_delete", "delete_", "archive_", "series_", "series_upload_review", "series_status_review", "teaser_")),
                ("admin_sec_finance", ("prices", "product_prices", "vip_edit_", "vip_setprice_", "vip_plan_toggle_", "seriesprice_", "bulkprice_", "pickprice_", "receipt_", "receipt_delete_")),
                ("admin_sec_customers", ("customer_", "customers", "orders", "manage_subscriptions", "manualsub", "vip_migration_review", "purge_")),
                ("admin_sec_delivery", ("failed_deliveries", "retry_delivery_attempt_", "retry_")),
                ("admin_sec_reports", ("reports", "dashboard", "catalog_report", "delivery_report_")),
                ("admin_sec_maintenance", ("admin_backup", "admin_restore")),
            )
            inferred_parent = next(
                (section for section, prefixes in admin_parent_routes
                 if any(current_page == prefix or current_page.startswith(prefix) for prefix in prefixes)),
                None,
            )
            if is_admin(uid) and inferred_heading:
                action = inferred_heading
            elif is_admin(uid) and inferred_parent:
                action = inferred_parent
            elif is_admin(uid) and current_page.startswith("admin_sec_"):
                action = "admin"
            elif is_admin(uid) and current_page == "admin":
                action = "home"
            elif is_admin(uid) and context.user_data.get("bottom_menu") == "content":
                action = "admin_sec_series"
            elif is_admin(uid) and context.user_data.get("bottom_menu") == "admin":
                action = "admin"
            else:
                action = "home"
        context.user_data["current_page"] = action
    elif action == "admin" and is_admin(uid):
        # The Admin panel is a navigation root. A direct "Admin panel" shortcut
        # from any page must not push that child page onto the stack, otherwise
        # Back from Admin can reopen the page the user just left.
        context.user_data["nav_history"] = ["home"]
        context.user_data["current_page"] = "admin"
    elif action.startswith("admin_sec_") and is_admin(uid):
        # A section is a stable menu heading. If a child explicitly navigates
        # back to an already-recorded heading, trim the stack to its parent
        # instead of recording the same heading again (which creates a loop).
        target_page = action
        history_stack = context.user_data.setdefault("nav_history", [])
        if target_page in history_stack:
            target_index = len(history_stack) - 1 - history_stack[::-1].index(target_page)
            del history_stack[target_index:]
        else:
            current_page = context.user_data.get("current_page", "admin")
            if current_page and current_page != target_page:
                history_stack.append(current_page)
        context.user_data["current_page"] = target_page
    elif action == "series":
        # The customer series catalog is a root destination. "Back to series"
        # from a product/episode page must not push that page onto the stack,
        # or the next Back would reopen the page the user just left.
        context.user_data["nav_history"] = ["home"]
        context.user_data["current_page"] = "series"
    elif action in ("archive_series", "archive_admin") and is_admin(uid):
        # Archive screens retain the actual menu that opened them. Returning
        # from an archive detail/review page trims to the existing archive
        # heading instead of adding a duplicate heading to the history.
        target_page = action
        history_stack = context.user_data.setdefault("nav_history", [])
        current_page = context.user_data.get("current_page", "admin")
        if target_page in history_stack:
            target_index = len(history_stack) - 1 - history_stack[::-1].index(target_page)
            del history_stack[target_index:]
        elif current_page and current_page != target_page:
            history_stack.append(current_page)
        context.user_data["current_page"] = target_page
    elif action == "episode_renumber_menu" and is_admin(uid):
        # Returning from a selected-series/episode screen to this chooser
        # consumes the chooser entry already on the stack. A fresh entry
        # from another menu instead records that menu as the parent.
        current_page = context.user_data.get("current_page", "admin")
        history_stack = context.user_data.setdefault("nav_history", [])
        from_child = str(current_page).startswith(("episode_renumber_series_", "episode_renumber_pick_"))
        if from_child:
            if history_stack and history_stack[-1] == "episode_renumber_menu":
                history_stack.pop()
        elif current_page and current_page != "episode_renumber_menu":
            history_stack.append(current_page)
        context.user_data["current_page"] = "episode_renumber_menu"
    else:
        current_page = context.user_data.get("current_page", "home")
        # Pagination stays inside the same menu heading; it must not add a
        # fake history level or make Back reopen the previous numbered page.
        pagination_prefixes = (
            "admin_section_page_", "episode_page_", "orders_page_", "receipt_page_",
            "history_page_", "vip_history_page_",
        )
        is_pagination = action.startswith(pagination_prefixes)
        # Archive episode pages use archive_open_<series_id>_p<page>. Treat
        # these as in-place pagination and keep the series detail as the
        # canonical Back destination instead of stacking every numbered page.
        archive_episode_page = re.fullmatch(r"archive_open_(\d+)_p(\d+)", action)
        if archive_episode_page:
            is_pagination = True
            context.user_data["current_page"] = f"archive_open_{archive_episode_page.group(1)}"
        if action.startswith("customer_history_"):
            try:
                is_pagination = int(action.rsplit("_", 1)[1]) > 0
            except (TypeError, ValueError):
                is_pagination = False
        if (action in nav_actions or action.startswith(nav_prefixes)) and action != current_page and not is_pagination:
            history_stack = context.user_data.setdefault("nav_history", [])
            # Explicit links such as "back to customer search" or "back to
            # archive" may target a page already on the stack. Trim to that
            # page's parent rather than pushing the current child and creating
            # a Back loop.
            if action in history_stack:
                target_index = len(history_stack) - 1 - history_stack[::-1].index(action)
                del history_stack[target_index:]
            elif current_page:
                history_stack.append(current_page)
            context.user_data["current_page"] = action
        elif action.startswith("admin_section_page_"):
            # A paginated section is still the same menu heading, but retain
            # the page marker so Back can restore page one of that section.
            context.user_data["current_page"] = action

    # Keep a contextual navigation bar pinned at the bottom on every non-home page.
    target_menu = None
    if action == "home":
        target_menu = "main"
    elif action == "vip" or action.startswith("plan_"):
        target_menu = "vip"
    elif action == "admin" or action in ("add_series", "add_episode") or action.startswith("choose_series_"):
        target_menu = "admin"
    elif is_admin(uid) and (action in ("manage_products", "manage_inactive", "manage_delete", "archive_admin", "archive_series", "archive_search", "series_upload_review") or action.startswith(("deactivate_", "activate_", "delete_", "confirmdelete_", "archive_open_", "archive_preview_", "archive_editname_", "archive_editnumber_", "archive_editprice_", "archive_replace_", "archive_dups_", "series_reopen_", "series_finish_"))):
        target_menu = "content"
    elif is_admin(uid) and context.user_data.get("bottom_menu") in ("admin", "content"):
        target_menu = context.user_data.get("bottom_menu")
    if action == "home":
        _clear_user_data_preserving_menu(context)
        context.user_data["nav_keyboard"] = "home"
        context.user_data["nav_history"] = []
        context.user_data["current_page"] = "home"
        context.user_data["bottom_menu"] = "main"
        if is_admin(uid):
            await _render_menu_message(context, q.message.chat_id, "💎 منوی اصلی:",
                                        reply_markup=persistent_home_keyboard(True),
                                        _fallback_message=q.message)
        else:
            context.user_data["nav_keyboard"] = "page"
            await _render_menu_message(context, q.message.chat_id,
                                       "💎 منوی اصلی؛ یکی از بخش‌ها را انتخاب کنید.",
                                       reply_markup=persistent_main_keyboard(False),
                                       _fallback_message=q.message)
        return
    elif target_menu == "vip":
        # VIP purchase is a dedicated page/flow. A single Back button is
        # sufficient; a separate Home button would duplicate the one-step
        # route back to Home and clutter this screen.
        menu_changed = context.user_data.get("bottom_menu") != "vip"
        keyboard_changed = context.user_data.get("nav_keyboard") != "vip_page"
        context.user_data["nav_keyboard"] = "vip_page"
        context.user_data["bottom_menu"] = "vip"
        if menu_changed or keyboard_changed or is_back or action == "vip" or action.startswith("plan_"):
            await q.message.reply_text(
                "👑 بخش اشتراک VIP",
                reply_markup=persistent_main_keyboard(is_admin(uid)),
            )
    elif target_menu == "admin" or target_menu == "content":
        # Admin/content destinations attach their own ReplyKeyboardMarkup while
        # rendering the destination message; never send a second navigation message.
        context.user_data["nav_keyboard"] = "page"
        if target_menu:
            context.user_data["bottom_menu"] = target_menu
    elif action != "user_panel" and context.user_data.get("nav_keyboard") != "page":
        context.user_data["nav_keyboard"] = "page"
        await q.message.reply_text("🧭 برای رفتن به بخش‌های دیگر از دکمه‌های پایین استفاده کنید.",
                                   reply_markup=persistent_main_keyboard(is_admin(uid)))

    if action == "user_panel":
        context.user_data["nav_history"] = ["home"]
        context.user_data["current_page"] = "user_panel"
        context.user_data["bottom_menu"] = "users"
        context.user_data["nav_keyboard"] = "page"
        if is_admin(uid):
            panel_text = card_message("پنل اصلی کاربران", note="بخش موردنظر را انتخاب کنید")
        else:
            panel_text = (
                f"<b>پنل اصلی کاربران</b>\n{_CARD_RULE}\n"
                "🛒 خرید تکی: هر سریال را جداگانه تهیه کنید\n"
                "💎 اشتراک VIP: دسترسی به سریال‌ها با سهمیه انتخاب\n"
                "📦 سفارش‌ها و 📅 اشتراک: پیگیری وضعیت خریدها\n\n"
                "<i>بخش موردنظر را انتخاب کنید</i>"
            )
        # One message only: the panel text carries the persistent bottom keyboard itself.
        await q.edit_message_text(
            panel_text,
            parse_mode="HTML",
            reply_markup=persistent_main_keyboard(is_admin(uid)),
        )
        return

    if action == "admin":
        if not is_admin(uid):
            return
        pending_restore = context.user_data.pop("pending_db_restore_path", None)
        context.user_data.pop("awaiting_db_restore_upload", None)
        if pending_restore:
            try:
                if os.path.exists(pending_restore):
                    os.remove(pending_restore)
            except OSError:
                log.warning("Could not remove cancelled database restore staging file")
        context.user_data["bottom_menu"] = "admin"
        context.user_data["current_page"] = "admin"
        await q.edit_message_text("💎 Diamond VIP | پنل مدیریت\n\nیکی از ۷ بخش را انتخاب کنید:",
                                  reply_markup=admin_keyboard())
        return

    if action.startswith("admin_sec_") or action.startswith("admin_section_page_"):
        if not admin_can_callback(uid, action):
            await q.answer("⛔ شما به این بخش دسترسی ندارید.", show_alert=True)
            return
        if action.startswith("admin_section_page_"):
            parts = action.split("_")
            section = parts[3]
            try:
                section_page = max(0, int(parts[4]))
            except (IndexError, ValueError):
                section_page = 0
        else:
            section = action[len("admin_sec_"):]
            section_page = 0
        if section == "buyers":
            section = "customers"  # compatibility with old keyboards
        sections = {
            "customers": ("👥 مشتریان", [
                ("🔎 پرونده مشتری", "customer_lookup"),
                ("📋 سفارش‌های منتظر", "orders"),
                ("👑 اشتراک‌های VIP", "manage_subscriptions"),
                ("➕ تمدید دستی VIP", "manualsub"),
                ("🧩 سوابق قدیمی VIP", "vip_migration_review"),
            ]),
            "finance": ("💰 امور مالی و قیمت‌گذاری", [
                ("🧾 آرشیو رسیدها", "receipt_archive"),
                ("👑 قیمت و مدیریت پلن‌های VIP", "prices"),
                ("🎬 قیمت‌گذاری سریال‌ها و قسمت‌ها", "product_prices"),
                ("💰 قیمت پایه هر قسمت", "series_episode_base_price"),
            ]),
            "series": ("🎬 سریال‌ها و قسمت‌ها", [
                ("➕ افزودن سریال", "add_series"),
                ("➕ افزودن قسمت", "add_episode"),
                ("📤 آپلود فایل", "upload_files"),
                ("🗂 مدیریت سریال‌ها", "manage_products"),
                ("🔢 شماره‌گذاری قسمت", "episode_renumber_menu"),
            ]),
            "delivery": ("📨 کنترل ارسال", [
                ("⚠️ صف ارسال‌های ناموفق", "failed_deliveries"),
            ]),
            "buyer_requests": ("🧾 پیگیری درخواست خریداران", [
                ("📋 سفارش‌های در انتظار بررسی", "orders"),
                ("🧾 آرشیو رسیدها", "receipt_archive"),
                ("📨 پیگیری تحویل خرید تکی", "delivery_report_purchase"),
                ("💎 پیگیری تحویل اشتراک VIP", "delivery_report_vip"),
                ("⚠️ ارسال‌های ناموفق", "failed_deliveries"),
            ]),
            "reports": ("📊 گزارش‌ها", [
                ("📊 گزارش فروش", "reports"),
                ("📨 تحویل خرید تکی", "delivery_report_purchase"),
                ("💎 تحویل VIP", "delivery_report_vip"),
                ("📈 داشبورد", "dashboard"),
                ("👥 آمار مشتریان", "customers"),
                ("📚 گزارش سریال‌ها", "catalog_report"),
            ]),
            "settings": ("⚙️ تنظیمات ربات", [
                ("ℹ️ وضعیت ربات", "admin_settings_status"),
                ("🛟 پشتیبان‌گیری و نگهداری", "admin_sec_maintenance"),
            ]),
            "maintenance": ("🛟 پشتیبان‌گیری و نگهداری", [
                ("🛟 ایجاد نسخه پشتیبان", "admin_backup"),
                ("♻️ بازیابی نسخه پشتیبان", "admin_restore_prompt"),
            ]),
        }
        if section not in sections:
            await q.answer("بخش نامعتبر است.", show_alert=True)
            return
        # The section title is a real navigation level. Its parent is
        # whichever page opened the section (normally the Admin dashboard).
        # Page-number changes remain within this same section title.
        if action.startswith("admin_section_page_"):
            context.user_data["current_page"] = action
        else:
            context.user_data["current_page"] = f"admin_sec_{section}"
        title, entries = sections[section]
        allowed_entries = [(label, dest) for label, dest in entries if admin_can_callback(uid, dest)]
        page_size = 8
        total_pages = max(1, (len(allowed_entries) + page_size - 1) // page_size)
        section_page = min(section_page, total_pages - 1)
        visible_entries = allowed_entries[section_page * page_size:(section_page + 1) * page_size]
        rows = [
            [InlineKeyboardButton(label, callback_data=dest)
             for label, dest in visible_entries[i:i + 2]]
            for i in range(0, len(visible_entries), 2)
        ]
        page_nav = []
        if section_page > 0:
            page_nav.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"admin_section_page_{section}_{section_page-1}"))
        if section_page + 1 < total_pages:
            page_nav.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"admin_section_page_{section}_{section_page+1}"))
        if page_nav:
            rows.append(page_nav)
        rows.append([
            InlineKeyboardButton("🔙 بازگشت", callback_data="back"),
            InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
        ])
        await q.edit_message_text(
            f"Diamond VIP\n{title}\nصفحه {section_page+1} از {total_pages}\n\nبرای ادامه، یکی از گزینه‌های زیر را انتخاب کنید:",
            reply_markup=InlineKeyboardMarkup(rows)
        )
        return

    if action.startswith(("admin_role_", "admin_roles_info")):
        await q.answer("مدیریت نقش‌ها از منوی عملیاتی حذف شده است.", show_alert=True)
        return

    if action == "admin_settings_status":
        if not is_admin(uid):
            return
        await q.edit_message_text(
            "⚙️ وضعیت ربات\\n\\n"
            "ربات در حال اجراست. قیمت پلن‌های VIP و قیمت خرید تکی سریال‌ها از بخش «امور مالی» مدیریت می‌شوند.",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 بازگشت به تنظیمات", callback_data="admin_sec_settings")],
                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
            ])
        )
        return

    if action == "admin_backup":
        if not is_admin(uid):
            return
        try:
            # Record the request before the snapshot so this audit row is included.
            log_admin(uid, "database_backup_requested", "manual")
            await _create_telegram_database_backup(context.bot, reason="manual")
            await q.answer()
        except Exception:
            log.exception("Telegram database backup failed")
            await q.answer()
        return

    if action == "admin_restore_prompt":
        if not is_admin(uid):
            return
        context.user_data["awaiting_db_restore_upload"] = True
        await q.edit_message_text(
            "♻️ بازیابی نسخه پشتیبان\n\nفایل پشتیبان معتبر SQLite با پسوند .db یا .sqlite یا .sqlite3 را ارسال کنید. "
            "پس از بررسی سلامت فایل، پیش از جایگزینی پایگاه داده تأیید نهایی از شما گرفته می‌شود. "
            "این کار اطلاعات فعلی را با اطلاعات نسخه پشتیبان جایگزین می‌کند.",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 بازگشت", callback_data="back")],
            ])
        )
        return

    if action == "admin_restore_confirm":
        if not is_admin(uid):
            return
        restore_path = context.user_data.get("pending_db_restore_path")
        if not restore_path or not os.path.isfile(restore_path):
            context.user_data.pop("pending_db_restore_path", None)
            await q.answer("فایل بازیابی پیدا نشد؛ دوباره آن را ارسال کنید.", show_alert=True)
            return
        candidate = None
        safety_fd, safety_path = _db_tempfile.mkstemp(
            prefix="diamond-pre-restore-", suffix=".sqlite3", dir="/tmp"
        )
        os.close(safety_fd)
        safety_db = None
        try:
            candidate = sqlite3.connect(restore_path)
            candidate.row_factory = sqlite3.Row
            integrity = candidate.execute("PRAGMA integrity_check").fetchone()
            tables = {row[0] for row in candidate.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"users", "products", "orders", "subscriptions", "admin_logs"}
            if not integrity or integrity[0] != "ok" or not required.issubset(tables):
                raise ValueError("فایل پشتیبان سالم یا متعلق به ساختار Diamond VIP نیست.")
            db.commit()
            safety_db = sqlite3.connect(safety_path)
            db.backup(safety_db)
            safety_db.close()
            safety_db = None
            candidate.backup(db)
            db.commit()
            restored_check = db.execute("PRAGMA integrity_check").fetchone()
            if not restored_check or restored_check[0] != "ok":
                raise RuntimeError("آزمون سلامت پس از بازیابی ناموفق بود.")
            log_admin(uid, "database_backup_restored", f"source={os.path.basename(restore_path)}; safety={os.path.basename(safety_path)}")
            context.user_data.pop("pending_db_restore_path", None)
            await q.edit_message_text(
                "✅ نسخه پشتیبان بازیابی شد. نسخه ایمنی قبلی فقط موقتاً در فضای /tmp نگهداری و سپس پاک می‌شود.",
                reply_markup=TelegramInlineKeyboardMarkup([[InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")]])
            )
        except Exception as restore_error:
            log.exception("Database restore failed")
            try:
                if safety_db is None and os.path.exists(safety_path):
                    safety_db = sqlite3.connect(safety_path)
                if safety_db is not None:
                    safety_db.backup(db)
                    db.commit()
            except Exception:
                log.exception("Automatic rollback after database restore failure failed")
            await q.answer("بازیابی انجام نشد؛ نسخه فعلی حفظ/بازیابی شد و خطا ثبت شد.", show_alert=True)
        finally:
            if candidate is not None:
                candidate.close()
            if safety_db is not None:
                safety_db.close()
            for temporary_file in (restore_path, safety_path):
                try:
                    if temporary_file and os.path.exists(temporary_file):
                        os.remove(temporary_file)
                except OSError:
                    log.warning("Could not remove temporary manual-restore file")
        return

    if action.startswith("delivery_round_ack_"):
        try:
            round_id = int(action.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            await q.answer("شناسه نوبت نامعتبر است.", show_alert=True)
            return
        await acknowledge_delivery_round(q, uid, round_id)
        return

    if action.startswith("delivery_ack_"):
        try:
            episode_id = int(action.rsplit("_", 1)[1])
            message_id = int(q.message.message_id)
        except (ValueError, AttributeError, IndexError):
            await q.answer("درخواست تأیید دریافت نامعتبر است.", show_alert=True)
            return
        sent_row = db.execute(
            "SELECT 1 FROM content_delivery_messages WHERE user_id=? AND product_id=? "
            "AND message_id=? AND deleted_at IS NULL LIMIT 1",
            (int(uid), episode_id, message_id)
        ).fetchone()
        if not sent_row:
            await q.answer("این پیام تحویل برای حساب شما ثبت نشده است.", show_alert=True)
            return
        record_delivery_acknowledgement(uid, episode_id, message_id)
        try:
            old_caption = str(getattr(q.message, "caption", "") or "")
            if "دریافت شما ثبت شد" not in old_caption:
                await q.message.edit_caption(
                    caption=(old_caption + "\n\n✅ دریافت شما ثبت شد.").strip(),
                    reply_markup=None
                )
            else:
                await q.message.edit_reply_markup(reply_markup=None)
        except Exception:
            try:
                await q.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        await q.answer("تأیید این قسمت ثبت شد.")
        return

    if action.startswith("retry_unknown_episode_"):
        if not is_admin(uid):
            return
        try:
            parts = action.split("_")
            target_uid, episode_id = int(parts[-2]), int(parts[-1])
        except (TypeError, ValueError):
            await q.answer("شناسه ارسال نامعتبر است.", show_alert=True)
            return
        episode = db.execute(
            "SELECT * FROM products WHERE id=? AND category='episode' AND active=1 "
            "AND deleted_at IS NULL AND file_id IS NOT NULL", (episode_id,)
        ).fetchone()
        parent = db.execute(
            "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (int(episode["parent_id"]),)
        ).fetchone() if episode else None
        if not episode or not parent or not (has_purchase_access(target_uid, parent) or has_vip_access(target_uid, parent)):
            await q.message.reply_text("دسترسی معتبر برای این قسمت پیدا نشد؛ ارسال مجدد انجام نشد.")
            return
        # Unknown sends are not retried by normal delivery paths. This
        # explicit admin action is the only path that can authorize another try.
        db.execute(
            "UPDATE vip_episode_deliveries SET status='failed',error='تلاش مجدد با تأیید مدیر مجاز شد' "
            "WHERE user_id=? AND episode_id=? AND status='unknown'",
            (target_uid, episode_id)
        )
        db.commit()
        if not claim_episode_delivery(target_uid, episode_id):
            await q.message.reply_text("سوابق نشان می‌دهد این قسمت قبلاً ارسال شده یا در حال ارسال است؛ ارسال مجدد متوقف شد.")
            return
        access_type = "purchase" if has_purchase_access(target_uid, parent) else "vip"
        try:
            await send_episode_delivery_round(
                context.bot, target_uid, parent, episode, access_type, "admin_retry_unknown"
            )
            finish_episode_delivery(target_uid, episode_id, "sent")
            await q.message.reply_text("ارسال مجدد ثبت شد. وضعیت قبلی نامشخص بود؛ ممکن است تلگرام ارسال قبلی را پذیرفته باشد.")
        except Exception as exc:
            finish_episode_delivery(target_uid, episode_id, "unknown" if delivery_error_is_ambiguous(exc) else "failed", exc)
            await q.message.reply_text("تلاش مجدد ناموفق بود؛ خطا ثبت شد.")
        return

    if action.startswith("retry_delivery_attempt_"):
        if not is_admin(uid):
            return
        try:
            attempt_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه تلاش نامعتبر است.")
            return
        attempt = db.execute(
            "SELECT * FROM delivery_attempts WHERE id=? AND status='failed'", (attempt_id,)
        ).fetchone()
        if not attempt:
            await q.message.reply_text("این تلاش ناموفق دیگر قابل retry نیست.")
            return
        product = db.execute(
            "SELECT * FROM products WHERE id=? AND category='episode' AND active=1 "
            "AND deleted_at IS NULL AND file_id IS NOT NULL", (int(attempt["product_id"]),)
        ).fetchone()
        if not product:
            await q.message.reply_text("فایل قسمت موجود نیست یا غیرفعال شده است.")
            return
        target = int(attempt["user_id"])
        parent = db.execute("SELECT * FROM products WHERE id=?", (int(product["parent_id"]),)).fetchone()
        allowed = bool(parent and (has_purchase_access(target, parent) or has_vip_access(target, parent)))
        if not allowed:
            await q.message.reply_text("دسترسی فعلی مشتری معتبر نیست؛ ارسال انجام نشد.")
            return
        if not claim_episode_delivery(target, int(product["id"])):
            await q.message.reply_text("این قسمت قبلاً با موفقیت ارسال شده یا ارسال دیگری در جریان است؛ ارسال تکراری انجام نشد.")
            return
        db.execute("UPDATE delivery_attempts SET status='retry_attempted' WHERE id=? AND status='failed'", (attempt_id,))
        db.commit()
        try:
            await send_episode_delivery_round(
                context.bot, target, parent, product, attempt["access_type"], "manual_retry"
            )
            finish_episode_delivery(target, int(product["id"]), "sent")
            await q.message.reply_text("ارسال مجدد انجام شد.")
        except Exception as retry_error:
            finish_episode_delivery(target, int(product["id"]), "unknown" if delivery_error_is_ambiguous(retry_error) else "failed", retry_error)
            log.exception("Manual delivery retry failed attempt=%s", attempt_id)
            await q.message.reply_text("ارسال مجدد ناموفق بود؛ خطا ثبت شد.")
        return

    if action.startswith("download_all_"):
        try:
            parts = action.split("_")
            series_id = int(parts[2])
            start_index = int(parts[3]) if len(parts) > 3 else 0
            round_id = int(parts[4]) if len(parts) > 4 else None
        except (ValueError, IndexError):
            await q.answer("درخواست دریافت نامعتبر است.", show_alert=True)
            return
        await deliver_series_batch(update, context, series_id, start_index, round_id)
        return

    if action.startswith("resend_purchase_"):
        try:
            product_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("درخواست نامعتبر است.")
            return
        product = db.execute("SELECT * FROM products WHERE id=? AND deleted_at IS NULL", (product_id,)).fetchone()
        if not product or not has_purchase_access(uid, product):
            await q.message.reply_text("برای این محتوا خرید تأییدشده‌ای در حساب شما پیدا نشد.")
            return
        try:
            await deliver_purchased_product(context.bot, uid, product, "resend")
            await q.message.reply_text("✅ محتوای خریداری‌شده دوباره برای شما ارسال شد.")
        except Exception:
            log.exception("Purchased content resend failed user=%s product=%s", uid, product_id)
            await q.message.reply_text("ارسال مجدد فعلاً ناموفق بود؛ کمی بعد دوباره تلاش کنید.")
        return

    if action.startswith("deliver_episode_"):
        try:
            episode_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("درخواست نامعتبر است.")
            return
        episode = db.execute(
            """SELECT * FROM products
               WHERE id=? AND category='episode' AND active=1
               AND deleted_at IS NULL AND file_id IS NOT NULL""",
            (episode_id,)
        ).fetchone()
        parent = db.execute(
            "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (episode["parent_id"],)
        ).fetchone() if episode else None
        if not episode or not parent or not (has_purchase_access(uid, parent) or has_vip_access(uid, parent)):
            await q.message.reply_text("برای دریافت این قسمت، خرید کل سریال یا دسترسی VIP معتبر لازم است.")
            return
        access_type = "purchase" if has_purchase_access(uid, parent) else "vip"
        if not claim_episode_delivery(uid, episode_id):
            await q.answer("این قسمت قبلاً ارسال شده یا ارسال دیگری در جریان است؛ از ارسال تکراری جلوگیری شد.", show_alert=True)
            return
        try:
            await send_episode_delivery_round(
                context.bot, uid, parent, episode, access_type, "episode_access"
            )
            finish_episode_delivery(uid, episode_id, "sent")
        except Exception as delivery_error:
            finish_episode_delivery(uid, episode_id, "unknown" if delivery_error_is_ambiguous(delivery_error) else "failed", delivery_error)
            log.exception("Purchased episode delivery failed user=%s episode=%s", uid, episode_id)
            await q.message.reply_text("ارسال این قسمت فعلاً ناموفق بود؛ کمی بعد دوباره تلاش کنید.")
        return

    if action.startswith("resend_"):
        try:
            product_id = int(action.split("_", 1)[1])
        except ValueError:
            await q.message.reply_text("درخواست نامعتبر است.")
            return
        await resend_vip_content(update, context, uid, product_id)
        return

    if action == "failed_deliveries":
        if not is_admin(uid):
            return
        await show_failed_deliveries(update, context)
        return

    if action == "retry_failed":
        if not is_admin(uid):
            return
        await retry_all_failed(context)
        await q.message.reply_text("درخواست تلاش مجدد برای موارد واجد شرایط اجرا شد.")
        return

    if action == "movies":
        await q.message.reply_text("بخش فیلم از ربات حذف شده است. محتوای قابل ارائه فقط از بخش سریال‌ها در دسترس است.")
        return
    if action == "vip_catalog" or action.startswith("vip_page_"):
        page = 0
        if action.startswith("vip_page_"):
            try:
                page = max(0, int(action.rsplit("_", 1)[1]))
            except ValueError:
                page = 0
        await show_vip_series_choices(
            context.bot, uid, message=q.message, user_data=context.user_data, page=page
        )
        return

    if action == "vip_cancel":
        context.user_data.pop("_vip_series_staging", None)
        await show_vip_series_choices(
            context.bot, uid, message=q.message, user_data=context.user_data,
            notice="انتخاب‌های تأییدنشده لغو شدند."
        )
        return

    if action.startswith("vip_toggle_") or action.startswith("vip_pick_"):
        # انتخاب قطعی با همان کلیک اول؛ ثبت سهمیه و حق ادامه سریال در یک تراکنش.
        if not subscription_is_valid(uid, now()):
            await q.answer("اشتراک VIP شما فعال نیست.", show_alert=True)
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.answer("شناسه سریال نامعتبر است.", show_alert=True)
            return
        series = db.execute(
            "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (series_id,)
        ).fetchone()
        if not series:
            await q.answer("این سریال در دسترس نیست.", show_alert=True)
            return
        if get_series_status(series_id) not in ("ongoing", "completed"):
            await q.answer("این سریال هنوز برای انتخاب VIP تأیید نشده یا پایان‌یافته است.", show_alert=True)
            return
        if has_purchase_access(uid, series):
            await q.answer("این سریال قبلاً دائمی خریداری شده؛ سهمیه VIP مصرف نشد.", show_alert=True)
            return
        try:
            db.execute("BEGIN IMMEDIATE")
            # Recheck classification under the quota transaction so a title
            # that was completed/withdrawn cannot consume a selection.
            fresh_series = db.execute(
                "SELECT id FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
                (series_id,)
            ).fetchone()
            if not fresh_series or get_series_status(series_id) not in ("ongoing", "completed"):
                db.rollback()
                await q.answer("وضعیت یا دسترسی سریال تغییر کرده است؛ سهمیه مصرف نشد.", show_alert=True)
                return
            period = current_vip_period(uid, now())
            if not period:
                db.rollback()
                await q.answer("دوره فعال VIP پیدا نشد.", show_alert=True)
                return
            period_id = int(period["id"])
            already = db.execute(
                "SELECT 1 FROM vip_period_selections WHERE period_id=? AND user_id=? AND series_id=?",
                (period_id, uid, series_id)
            ).fetchone()
            if already:
                db.rollback()
                await q.answer("این سریال قبلاً در همین دوره انتخاب شده است.", show_alert=True)
                return
            used = int(db.execute(
                "SELECT COUNT(*) FROM vip_period_selections WHERE period_id=? AND user_id=?",
                (period_id, uid)
            ).fetchone()[0])
            if used >= int(period["quota_total"]):
                db.rollback()
                await q.answer("سهمیه انتخاب سریال شما تمام شده است.", show_alert=True)
                return
            db.execute(
                "INSERT INTO vip_period_selections(period_id,user_id,series_id,selected_at) VALUES(?,?,?,?)",
                (period_id, uid, series_id, stamp())
            )
            db.execute(
                """INSERT INTO vip_series_period_progress(user_id,series_id,period_id,started_at,last_episode_id)
                   VALUES(?,?,?,?,NULL)
                   ON CONFLICT(user_id,series_id,period_id) DO NOTHING""",
                (uid, series_id, period_id, stamp())
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            await q.answer("این انتخاب قبلاً ثبت شده است؛ سهمیه دوباره کم نشد.", show_alert=True)
            return
        except Exception:
            db.rollback()
            log.exception("Atomic VIP selection failed user=%s series=%s", uid, series_id)
            await q.answer("ثبت انتخاب انجام نشد؛ دوباره تلاش کنید.", show_alert=True)
            return
        context.user_data.pop("_vip_series_staging", None)
        queue_vip_series_entry(uid, series_id)
        await process_vip_delivery(context, uid, series_id)
        await show_vip_series_choices(
            context.bot, uid, message=q.message, user_data=context.user_data,
            notice=f"✅ «{series['name']}» ثبت شد؛ یک سهمیه مصرف شد و انتخاب قابل تعویض نیست."
        )
        return

    if action in ("vip_confirm", "vip_cancel"):
        context.user_data.pop("_vip_series_staging", None)
        await show_vip_series_choices(
            context.bot, uid, message=q.message, user_data=context.user_data,
            notice="روش قدیمی تأیید گروهی دیگر فعال نیست؛ هر سریال با همان کلیک اول قطعی ثبت می‌شود."
        )
        return

    if action == "series":
        # The owner sees the same series catalogue, but episode access below
        # is a read-only preview; customer purchase and delivery rules are unchanged.
        await show_catalog(q, "series")
        return

    if action == "view_series":
        # The owner has permanent content access; the read-only catalogue is
        # available to the administrator as well as customers.
        await show_catalog(q, "view_series")
        return

    if action == "view_series_search":
        if not is_admin(uid):
            await q.answer("جستجوی این فهرست فقط از پنل مدیریت در دسترس است.", show_alert=True)
            return
        context.user_data["admin_state"] = "view_series_search"
        context.user_data["view_series_search_chat_id"] = int(q.message.chat_id)
        context.user_data["view_series_search_message_id"] = int(q.message.message_id)
        await q.edit_message_text(
            "🔎 نام کامل یا بخشی از نام سریال را برای جستجو بفرستید:",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("↩️ بازگشت به فهرست سریال‌ها", callback_data="view_series")]
            ])
        )
        return

    if action.startswith("viewseries_"):
        try:
            series_id = int(action.split("_", 1)[1])
            await show_catalog(q, "view_episode", series_id, 0)
        except (TypeError, ValueError):
            await q.answer("شناسه سریال نامعتبر است.", show_alert=True)
        return

    if action.startswith("view_episode_page_"):
        try:
            _, _, _, series_id, page = action.split("_")
            await show_catalog(q, "view_episode", int(series_id), int(page))
        except (TypeError, ValueError):
            await q.answer("صفحه درخواستی نامعتبر است.", show_alert=True)
        return

    if action.startswith("episode_page_"):
        try:
            _, _, series_id, page = action.split("_")
            await show_catalog(q, "episode", int(series_id), int(page))
        except (TypeError, ValueError):
            await q.answer("درخواست صفحه نامعتبر است.", show_alert=True)
        return

    if action.startswith("episodes_"):
        await show_catalog(q, "episode", int(action.split("_", 1)[1]), 0)
        return

    # Only numeric product IDs belong to the product-detail route.
    # Keep named actions such as "product_prices" available to their own handlers below.
    if action.startswith("product_") and action.split("_", 1)[1].isdigit():
        pid = int(action.split("_", 1)[1])
        p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            await q.edit_message_text("این محتوا در دسترس نیست.")
            return
        if is_admin(uid):
            if p["category"] == "series":
                await show_catalog(q, "view_episode", pid, 0)
                return
            if p["category"] == "episode":
                if not p["file_id"]:
                    await q.answer("فایل این قسمت در آرشیو موجود نیست.", show_alert=True)
                    return
                parent = db.execute(
                    "SELECT name FROM products WHERE id=? AND category='series'",
                    (p["parent_id"],)
                ).fetchone()
                series_name = parent["name"] if parent else "سریال"
                caption = f"🎬 پیش‌نمایش مدیریتی\n{series_name}\n{p['name']}"
                try:
                    document_fallback_sent = False
                    if p["file_type"] == "document":
                        # Telegram file_ids are media-type specific. If this MP4 was
                        # originally uploaded as a document, download and re-upload it
                        # through send_video so the admin gets an inline player.
                        try:
                            await context.bot.send_video(
                                chat_id=uid, video=p["file_id"], caption=caption,
                                supports_streaming=True, protect_content=False
                            )
                        except Exception as media_error:
                            if media_error.__class__.__name__ != "BadRequest":
                                raise
                            log.info("Document file_id rejected as video; attempting video re-upload episode=%s", pid)
                            video_buffer = io.BytesIO()
                            try:
                                telegram_file = await context.bot.get_file(p["file_id"])
                                await telegram_file.download_to_memory(out=video_buffer)
                                video_buffer.seek(0)
                                filename = str(p["file_name"] or f"episode_{pid}.mp4")
                                await context.bot.send_video(
                                    chat_id=uid,
                                    video=InputFile(video_buffer, filename=filename),
                                    caption=caption,
                                    supports_streaming=True,
                                    protect_content=False
                                )
                            except Exception:
                                log.exception("Could not re-upload archived document as inline video episode=%s", pid)
                                await context.bot.send_document(
                                    chat_id=uid, document=p["file_id"], caption=caption,
                                    protect_content=False
                                )
                                document_fallback_sent = True
                    else:
                        await context.bot.send_video(
                            chat_id=uid, video=p["file_id"], caption=caption,
                            supports_streaming=True, protect_content=False
                        )
                    if document_fallback_sent:
                        await q.answer(
                            "تلگرام پخش مستقیم این فایل را نپذیرفت؛ فایل اصلی برای حفظ دسترسی ارسال شد.",
                            show_alert=True
                        )
                    else:
                        await q.answer("ویدئو برای مشاهده مدیر ارسال شد.")
                except Exception:
                    log.exception("Admin catalogue preview failed user=%s episode=%s", uid, pid)
                    await q.answer("نمایش این قسمت ناموفق بود؛ نوع فایل یا شناسه آن را بررسی کنید.", show_alert=True)
                return
            await q.answer("فقط سریال‌ها و قسمت‌های آن‌ها در این بخش قابل مشاهده‌اند.", show_alert=True)
            return
        if p["category"] not in ("series", "episode"):
            await q.message.reply_text("بخش فیلم حذف شده است؛ فقط سریال‌ها در دسترس هستند.")
            return
        if p["category"] == "series":
            already_owned = has_purchase_access(uid, p)
            vip_owned = has_vip_access(uid, p)
            if already_owned:
                details = (f"📺 {p['name']}\n\n✅ این سریال خریداری شده است.\n"
                           "قسمت‌های منتشرشده و قسمت‌های آینده همین سریال برای شما دائماً قابل دریافت‌اند.")
                purchase_action = [InlineKeyboardButton("📥 دریافت همه قسمت‌ها", callback_data=f"download_all_{pid}")]
            elif vip_owned and subscription_is_valid(uid, now()):
                details = (f"📺 {p['name']}\n\n💎 این سریال در اشتراک VIP فعال شما قرار دارد.\n"
                           "دریافت قسمت‌ها تا پایان اعتبار اشتراک امکان‌پذیر است.")
                purchase_action = [InlineKeyboardButton("📥 دریافت همه قسمت‌ها", callback_data=f"download_all_{pid}")]
            elif vip_owned:
                details = (f"📺 {p['name']}\n\n✅ حق دسترسی این سریال در زمان اشتراک VIP برای شما ثبت شده است. "
                           "می‌توانید قسمت‌های فعلی و قسمت‌های آینده همین سریال را تا پایان آن دریافت کنید؛ "
                           "این دسترسی پس از انقضای اشتراک هم باقی می‌ماند.")
                purchase_action = [
                    InlineKeyboardButton("📥 ادامه دریافت قسمت‌ها", callback_data=f"download_all_{pid}"),
                    InlineKeyboardButton("💳 خرید دائمی سریال", callback_data=f"buy_{pid}")
                ]
            else:
                details = f"📺 {p['name']}\n\n💰 خرید کامل سریال: {money(p['price'])}"
                purchase_action = [InlineKeyboardButton("💳 خرید تمام قسمت‌های سریال", callback_data=f"buy_{pid}")]
            series_buttons = [
                [InlineKeyboardButton("🎞 دریافت تکی قسمت‌ها", callback_data=f"episodes_{pid}")],
                purchase_action,
            ]
            series_buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="series")])
            product_buttons = InlineKeyboardMarkup(series_buttons)
            await q.edit_message_text(details, reply_markup=product_buttons)
            return
        if p["category"] == "episode":
            parent = db.execute("SELECT * FROM products WHERE id=? AND category='series'", (p["parent_id"],)).fetchone()
            if not parent:
                await q.message.reply_text("اطلاعات سریال مادر پیدا نشد.")
                return
            if has_purchase_access(uid, parent) or has_vip_access(uid, parent):
                access_type = "purchase" if has_purchase_access(uid, parent) else "vip"
                if not claim_episode_delivery(uid, int(p["id"])):
                    await q.answer("این قسمت قبلاً ارسال شده یا ارسال دیگری در جریان است؛ ارسال تکراری انجام نشد.", show_alert=True)
                    return
                try:
                    await send_episode_delivery_round(
                        context.bot, uid, parent, p, access_type, "episode_access"
                    )
                    finish_episode_delivery(uid, int(p["id"]), "sent")
                except Exception as delivery_error:
                    finish_episode_delivery(uid, int(p["id"]), "unknown" if delivery_error_is_ambiguous(delivery_error) else "failed", delivery_error)
                    log.exception("Purchased episode delivery failed user=%s episode=%s", uid, p['id'])
                    await q.message.reply_text("ارسال این قسمت فعلاً ناموفق بود؛ کمی بعد دوباره تلاش کنید.")
                return
            else:
                details = (f"📺 {parent['name']}\n▶️ {p['name']}\n\n"
                           "این قسمت جداگانه فروخته نمی‌شود. با خرید یک‌باره سریال، تمام قسمت‌های موجود و قسمت‌های جدید آینده در دسترس شما قرار می‌گیرند.\n"
                           f"💰 قیمت کل سریال: {money(parent['price'])}")
                product_buttons = InlineKeyboardMarkup([
                    [InlineKeyboardButton("💳 خرید تمام قسمت‌های سریال", callback_data=f"buy_{parent['id']}")],
                    [InlineKeyboardButton("🔙 بازگشت به سریال", callback_data=f"product_{parent['id']}")]
                ])
            await q.edit_message_text(details, reply_markup=product_buttons)
            return
        return

    if action.startswith("buy_"):
        pid = int(action.split("_", 1)[1])
        p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            await q.message.reply_text("این محتوا هنوز برای خرید آماده نیست.")
            return
        if p["category"] == "episode":
            await q.message.reply_text("قسمت‌ها جداگانه فروخته نمی‌شوند؛ خرید یک‌باره سریال، همه قسمت‌ها را شامل می‌شود.")
            return
        if p["category"] != "series":
            await q.message.reply_text("خرید فیلم در ربات غیرفعال است؛ فقط خرید کامل سریال پشتیبانی می‌شود.")
            return
        # A confirmed purchase is permanent: never create a second order for the same item.
        # Instead, issue a fresh user-bound recovery link for the already-owned content.
        if has_vip_access(uid, p) and subscription_is_valid(uid, now()):
            try:
                await send_secure_access_link(context.bot, uid, p,
                    f"💎 این محتوا در اشتراک VIP فعال شما قرار دارد: {p['name']}", "vip")
                await q.message.reply_text("این محتوا تا پایان اشتراک VIP شما قابل دریافت است؛ خرید جداگانه لازم نیست و لینک اختصاصی ارسال شد.")
            except Exception:
                log.exception("VIP content link resend failed user=%s product=%s", uid, pid)
                await q.message.reply_text("دسترسی VIP شما فعال است، اما ارسال لینک فعلاً ناموفق بود. کمی بعد دوباره تلاش کنید.")
            return
        if has_purchase_access(uid, p):
            try:
                await deliver_purchased_product(context.bot, uid, p, "resend")
                await q.message.reply_text(
                    "✅ این محتوا قبلاً توسط شما خریداری شده است؛ خرید مجدد لازم نیست. "
                    "لینک اختصاصی دریافت دوباره برایتان ارسال شد."
                )
            except Exception:
                log.exception("Already-owned purchase link resend failed user=%s product=%s", uid, pid)
                await q.message.reply_text("این محتوا قبلاً خریداری شده است؛ ارسال لینک مجدد فعلاً ناموفق بود. کمی بعد دوباره تلاش کنید.")
            return
        # Avoid creating multiple simultaneous payment requests for the same item.
        pending = db.execute(
            "SELECT id FROM orders WHERE user_id=? AND product_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            (uid, pid)
        ).fetchone()
        if pending:
            await q.message.reply_text(
                f"⏳ برای این محتوا سفارش شماره {pending['id']} قبلاً ثبت شده و در انتظار بررسی است. "
                "پس از تعیین وضعیت همان سفارش، امکان اقدام بعدی مشخص می‌شود."
            )
            return
        if int(p["price"]) <= 0:
            await q.message.reply_text("قیمت این محتوا هنوز تنظیم نشده است.")
            return
        if p["category"] == "series":
            episode_count = db.execute("SELECT COUNT(*) FROM products WHERE parent_id=? AND category='episode' AND file_id IS NOT NULL AND active=1", (pid,)).fetchone()[0]
            if episode_count == 0:
                await q.message.reply_text("هنوز قسمتی برای این سریال ثبت نشده است.")
                return
        elif not p["file_id"]:
            await q.message.reply_text("فایل این محتوا هنوز ثبت نشده است.")
            return
        cur = db.execute(
            "INSERT INTO orders(user_id,product_id,amount,created) VALUES(?,?,?,?)",
            (uid, pid, p["price"], stamp())
        )
        db.commit()
        oid = cur.lastrowid
        context.user_data["waiting_receipt"] = oid
        await q.message.reply_text(
            f"💳 سفارش {oid}\nشماره کارت: {CARD_NUMBER}\nمبلغ: {money(p['price'])}\n\n"
            "پس از پرداخت، تصویر رسید را همین‌جا ارسال کنید."
        )
        return

    if action == "vip" and is_admin(uid):
        active_count = len(current_vip_user_ids())
        await q.edit_message_text(
            f"👑 بخش VIP مدیر\n\nدسترسی مدیر به همه بخش‌ها و امکانات ربات رایگان و بدون نیاز به اشتراک است.\nاشتراک فعال مشتریان: {active_count}\n\nبرای مدیریت اشتراک مشتریان از پنل مدیریت استفاده کنید.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                [InlineKeyboardButton("🔙 بازگشت", callback_data="back")]
            ], navigation=True))
        return

    if action == "vip":
        buttons = []
        row_buttons = []
        for months in range(1, 13):
            price_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_{months}",)).fetchone()
            enabled_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_enabled_{months}",)).fetchone()
            if not price_row or int(price_row["value"]) <= 0 or not enabled_row or enabled_row["value"] != "1":
                continue
            buttons.append([InlineKeyboardButton(f"{months} ماهه — {money(price_row['value'])}", callback_data=f"plan_{months}")])
        # Keep explicit Back and Home actions on the plan selector. The
        # persistent reply keyboard also includes the admin panel only for admins.
        buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="back")])
        buttons.append([InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")])
        if not any(row and getattr(row[0], "callback_data", "").startswith("plan_") for row in buttons):
            await q.edit_message_text("در حال حاضر پلن فعالی برای خرید وجود ندارد.",
                                      reply_markup=InlineKeyboardMarkup(buttons, navigation=True))
            return
        await q.edit_message_text("👑 اشتراک Diamond VIP\nمدت اشتراک را انتخاب کنید:",
                                  reply_markup=InlineKeyboardMarkup(buttons, navigation=True))
        return

    if action.startswith("plan_"):
        if is_admin(uid):
            await q.edit_message_text("مدیر برای استفاده از امکانات ربات نیازی به خرید اشتراک ندارد.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                    [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                    [InlineKeyboardButton("🔙 بازگشت", callback_data="back")]
                ], navigation=True))
            return
        months = int(action.split("_", 1)[1])
        if months not in range(1, 13):
            return
        price_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_{months}",)).fetchone()
        enabled_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_enabled_{months}",)).fetchone()
        if not price_row or int(price_row["value"]) <= 0 or not enabled_row or enabled_row["value"] != "1":
            await q.message.reply_text("این پلن در حال حاضر فعال نیست.")
            return
        price = int(price_row["value"])
        # Reuse an existing pending VIP order on repeated taps instead of
        # creating duplicate payment requests for the same user and plan.
        pending = db.execute(
            "SELECT id FROM orders WHERE user_id=? AND product_id=? AND status='pending' "
            "ORDER BY id DESC LIMIT 1",
            (uid, -months)
        ).fetchone()
        if pending:
            context.user_data["waiting_receipt"] = int(pending["id"])
            await q.message.reply_text(
                f"⏳ برای اشتراک {months} ماهه، سفارش شماره {pending['id']} قبلاً ثبت شده و هنوز در انتظار بررسی است.\n"
                f"مبلغ: {money(price)}\nشماره کارت: {CARD_NUMBER}\n\n"
                "برای ادامه، رسید همین سفارش را ارسال کنید؛ سفارش تکراری ساخته نمی‌شود."
            )
            return
        cur = db.execute(
            "INSERT INTO orders(user_id,product_id,amount,created) VALUES(?,?,?,?)",
            (uid, -months, price, stamp())
        )
        db.commit()
        context.user_data["waiting_receipt"] = cur.lastrowid
        await q.message.reply_text(
            f"👑 اشتراک {months} ماهه\nسفارش: {cur.lastrowid}\nمبلغ: {money(price)}\n"
            f"شماره کارت: {CARD_NUMBER}\n\nپس از پرداخت تصویر رسید را ارسال کنید."
        )
        return

    if action == "my_subscription":
        if is_admin(uid):
            await q.edit_message_text("💎 وضعیت حساب مدیر\n\nدسترسی کامل به تمام منوها و محتوای مدیریتی فعال است.\nبرای مدیر خرید اشتراک یا پرداخت لازم نیست.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")], [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")]], navigation=True))
            return
        sub = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (uid,)).fetchone()
        if not sub:
            await q.message.reply_text(
                "هنوز اشتراک VIP برای حساب شما ثبت نشده است.",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("👑 خرید اشتراک", callback_data="vip")]] +
                    home_menu_button_rows(is_admin(uid)), navigation=True)
            )
            return

        start_date = parse_date(sub["start_date"])
        end_date = parse_date(sub["end_date"])
        current_time = now()
        active_period = current_vip_period(uid, current_time)
        display_start = parse_date(active_period["start_date"]) if active_period else start_date
        display_end = parse_date(active_period["end_date"]) if active_period else end_date
        active = subscription_is_valid(uid, current_time)
        remaining_seconds = max(0, (display_end - current_time).total_seconds())
        remaining_days = int((remaining_seconds + 86399) // 86400)
        total_months = (display_end.year - display_start.year) * 12 + display_end.month - display_start.month
        if add_calendar_months(display_start, total_months) > display_end:
            total_months -= 1
        total_months = max(0, total_months)
        month_anchor = add_calendar_months(display_start, total_months)
        extra_days = max(0, (display_end.date() - month_anchor.date()).days)
        if total_months and extra_days:
            duration_text = f"{total_months} ماه و {extra_days} روز"
        elif total_months:
            duration_text = f"{total_months} ماه"
        else:
            duration_text = f"{max(0, (end_date.date() - start_date.date()).days)} روز"
        status_text = ("تعلیق‌شده ⛔" if sub["status"] == "suspended"
                       else ("فعال ✅" if active else "منقضی شده ⛔"))
        details = card_message("📅 وضعیت اشتراک VIP شما", [
            ("وضعیت", status_text),
            ("تاریخ شروع", format_jalali_date(display_start)),
            ("تاریخ انقضا", format_jalali_date(display_end)),
            ("مدت اشتراک", duration_text),
            ("روزهای باقی‌مانده", remaining_days if active else 0),
        ])
        await q.message.reply_text(
            details,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(
                ([[InlineKeyboardButton("📚 انتخاب سریال‌های VIP", callback_data="vip_catalog")]] if active and vip_catalog_requires_selection() else []) +
                [[InlineKeyboardButton("📚 محتوای دریافت‌شده در VIP", callback_data="vip_history")]] +
                home_menu_button_rows(is_admin(uid)), navigation=True)
        )
        return

    if action == "history" or action.startswith("history_page_"):
        # Administrators have permanent management access; their own account
        # must never be shown the customer-facing "no purchases" empty state.
        if is_admin(uid):
            await q.edit_message_text(
                "🛡️ دسترسی مدیریتی Diamond VIP\n\n"
                "این بخش برای مدیر است؛ نیازی به خرید یا ثبت سفارش ندارید.\n"
                "دسترسی شما به سریال‌ها و قسمت‌ها از طریق پنل مدیریت، دائمی و بدون پرداخت است.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🗃 ورود به آرشیو سریال‌ها", callback_data="archive_series")],
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                    [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                ])
            )
            return
        # Single-series purchases are reported separately from VIP periods.
        try:
            if q.message and q.message.reply_markup:
                await raw_q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            log.debug("Could not clear previous inline navigation keyboard", exc_info=True)
        try:
            history_offset = max(0, int(action.rsplit("_", 1)[1])) if action.startswith("history_page_") else 0
        except ValueError:
            history_offset = 0
        page_size = 10
        total_orders = int(db.execute(
            "SELECT COUNT(*) FROM orders WHERE user_id=? AND product_id>0", (uid,)
        ).fetchone()[0])
        max_offset = max(0, ((total_orders - 1) // page_size) * page_size) if total_orders else 0
        history_offset = min(history_offset, max_offset)
        orders = db.execute(
            "SELECT o.*,p.name AS series_name FROM orders o LEFT JOIN products p ON p.id=o.product_id "
            "WHERE o.user_id=? AND o.product_id>0 ORDER BY o.id DESC LIMIT ? OFFSET ?",
            (uid, page_size, history_offset)
        ).fetchall()
        total_pages = max(1, (total_orders + page_size - 1) // page_size)
        current_page = history_offset // page_size + 1
        lines = [
            "<b>گزارش خرید تکی سریال‌ها</b>",
            _CARD_RULE,
            f"صفحه {current_page} از {total_pages} | مجموع سفارش‌ها: <b>{total_orders}</b>",
            "<i>هر قسمت فقط یک‌بار ارسال موفق می‌شود؛ دریافت مجدد فقط قسمت‌های باقی‌مانده را بررسی می‌کند.</i>",
            ""
        ]
        buttons = []
        if not orders:
            lines.append("هنوز خرید تکی سریالی ثبت نکرده‌اید.")
        for order in orders:
            series_id = int(order["product_id"])
            series_name = order["series_name"] or f"سریال حذف‌شده #{series_id}"
            payment = {"pending": "در انتظار پرداخت/بررسی", "approved": "پرداخت تأییدشده", "rejected": "ردشده"}.get(order["status"], order["status"])
            lines.append(f"<b>سفارش #{order['id']}</b> | {_esc(series_name)}")
            lines.append(f"{money(order['amount'])} | وضعیت پرداخت: <b>{_esc(payment)}</b>")
            if order["status"] == "approved":
                summary = get_series_delivery_summary(uid, series_id)
                lines.append(
                    f"قسمت‌ها: کل {summary['total']} | ارسال موفق {summary['sent']} | "
                    f"باقی‌مانده {summary['remaining']} | ناموفق {summary['failed']} | "
                    f"در انتظار {summary['pending']} | نامشخص {summary['unknown']}"
                )
                if summary["remaining"] and db.execute(
                    "SELECT 1 FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
                    (series_id,)
                ).fetchone():
                    buttons.append([InlineKeyboardButton(
                        f"▶️ ادامه تحویل «{series_name[:35]}»",
                        callback_data=f"download_all_{series_id}"
                    )])
            else:
                lines.append("تا تأیید پرداخت، ارسال قسمت‌ها آغاز نمی‌شود.")
            lines.append("")
        page_nav = []
        if history_offset > 0:
            page_nav.append(InlineKeyboardButton("⬅️ صفحه قبل", callback_data=f"history_page_{max(0, history_offset-page_size)}"))
        if history_offset + page_size < total_orders:
            page_nav.append(InlineKeyboardButton("صفحه بعد ➡️", callback_data=f"history_page_{history_offset+page_size}"))
        if page_nav:
            buttons.append(page_nav)
        buttons.extend(home_menu_button_rows(is_admin(uid)))
        await q.edit_message_text(
            clean_user_message_text("\n".join(lines)),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(buttons, navigation=True)
        )
        return

    if action == "vip_history" or action.startswith("vip_history_page_"):
        try:
            vip_history_offset = max(0, int(action.rsplit("_", 1)[1])) if action.startswith("vip_history_page_") else 0
        except ValueError:
            vip_history_offset = 0
        total_periods = int(db.execute(
            "SELECT COUNT(*) FROM vip_subscription_periods WHERE user_id=?", (uid,)
        ).fetchone()[0])
        vip_history_offset = min(vip_history_offset, max(0, total_periods - 1))
        periods = db.execute(
            "SELECT v.*,o.status AS payment_status FROM vip_subscription_periods v "
            "LEFT JOIN orders o ON o.id=v.order_id WHERE v.user_id=? "
            "ORDER BY v.start_date DESC,v.id DESC LIMIT 1 OFFSET ?", (uid, vip_history_offset)
        ).fetchall()
        total_pages = max(1, total_periods)
        current_page = vip_history_offset + 1
        lines = [
            "💎 گزارش اشتراک VIP و تحویل سریال‌های انتخاب‌شده",
            f"صفحه {current_page} از {total_pages} | مجموع دوره‌ها: {total_periods}",
            ""
        ]
        buttons = []
        if not periods:
            lines.append("هنوز دوره VIP ثبت‌شده‌ای برای شما وجود ندارد.")
        for period in periods:
            used = int(db.execute(
                "SELECT COUNT(*) FROM vip_period_selections WHERE period_id=? AND user_id=?",
                (int(period["id"]), uid)
            ).fetchone()[0])
            quota = int(period["quota_total"] or 0)
            payment = period["payment_status"] or ("ثبت دستی/بدون سفارش" if period["source"] == "manual" else "سوابق پرداخت موجود نیست")
            lines.append(
                f"دوره #{period['id']} | {format_jalali_date(parse_date(period['start_date']))} تا "
                f"{format_jalali_date(parse_date(period['end_date']))} | پرداخت: {payment}"
            )
            lines.append(f"سهمیه: {quota} | انتخاب‌شده: {used} | باقی‌مانده: {max(0, quota-used)}")
            reminder_count = int(db.execute(
                "SELECT COUNT(*) FROM vip_selection_reminders WHERE period_id=? AND user_id=?",
                (int(period["id"]), uid)
            ).fetchone()[0])
            lines.append(f"یادآوری استفاده از سهمیه: {reminder_count} از ۲ پیام ارسال‌شده")
            selections = db.execute(
                "SELECT x.series_id,x.selected_at,p.name FROM vip_period_selections x "
                "LEFT JOIN products p ON p.id=x.series_id "
                "WHERE x.user_id=? AND x.period_id=? ORDER BY x.selected_at,x.rowid",
                (uid, int(period["id"]))
            ).fetchall()
            if not selections:
                lines.append("در این دوره هنوز سریالی انتخاب نشده است.")
            for selection in selections:
                series_id = int(selection["series_id"])
                series_name = selection["name"] or f"سریال حذف‌شده #{series_id}"
                summary = get_series_delivery_summary(uid, series_id)
                lines.append(
                    f"• {series_name} | انتخاب: {format_jalali_datetime(selection['selected_at'])}\n"
                    f"قسمت‌ها: کل {summary['total']} | ارسال موفق {summary['sent']} | "
                    f"باقی‌مانده {summary['remaining']} | ناموفق {summary['failed']} | "
                    f"در انتظار {summary['pending']} | نامشخص {summary['unknown']}"
                )
                series_row = db.execute(
                    "SELECT * FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
                    (series_id,)
                ).fetchone()
                if summary["remaining"] and series_row and (has_purchase_access(uid, series_row) or has_vip_access(uid, series_row)):
                    buttons.append([InlineKeyboardButton(
                        f"▶️ ادامه تحویل «{series_name[:35]}»",
                        callback_data=f"download_all_{series_id}"
                    )])
            lines.append("")
        page_nav = []
        if vip_history_offset > 0:
            page_nav.append(InlineKeyboardButton("⬅️ دوره قبلی", callback_data=f"vip_history_page_{vip_history_offset-1}"))
        if vip_history_offset + 1 < total_periods:
            page_nav.append(InlineKeyboardButton("دوره بعدی ➡️", callback_data=f"vip_history_page_{vip_history_offset+1}"))
        if page_nav:
            buttons.append(page_nav)
        buttons.append([InlineKeyboardButton("🔙 اشتراک من", callback_data="my_subscription")])
        buttons.extend(home_menu_button_rows(is_admin(uid)))
        await q.edit_message_text(
            clean_user_message_text("\n".join(lines)),
            reply_markup=InlineKeyboardMarkup(buttons, navigation=True)
        )
        return

    # Manager archive: explicit ReplyKeyboardMarkup keeps every archive control at the bottom.
    if action == "archive_admin":
        if not is_admin(uid): return
        context.user_data["bottom_menu"] = "content"
        await q.message.reply_text(
            "🗃 آرشیو سریال‌های Diamond\nسریال‌های ثبت‌شده را از گزینه‌های پایین انتخاب کنید.",
            reply_markup=archive_reply_keyboard([
                ["📺 فهرست سریال‌های آرشیو"],
                ["🎬 ساخت تیزر تبلیغاتی"],
                ["🔎 جست‌وجوی آرشیو"],
            ])
        )
        return

    # Optional admin-only teaser flow. It is deliberately isolated from the
    # existing archive/navigation routes so existing buttons keep their paths.
    if action == "teaser_series":
        if not is_admin(uid):
            return
        teaser_rows = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND active=1 AND deleted_at IS NULL ORDER BY id DESC LIMIT 30"
        ).fetchall()
        if not teaser_rows:
            await q.message.reply_text("سریال فعال برای ساخت تیزر پیدا نشد.")
            return
        teaser_buttons = [[InlineKeyboardButton(
            f"📺 {str(row['name'])[:48]}", callback_data=f"teaser_build_{int(row['id'])}"
        )] for row in teaser_rows]
        teaser_buttons.append([InlineKeyboardButton("🔙 بازگشت به آرشیو سریال‌ها", callback_data="archive_series")])
        teaser_buttons.append([
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
            InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
            InlineKeyboardButton("🔙 بازگشت", callback_data="back")
        ])
        await q.message.reply_text(
            "🎬 سریال موردنظر را انتخاب کنید. این ابزار فقط برای مدیر فعال است و دیتابیس را تغییر نمی‌دهد.",
            reply_markup=TelegramInlineKeyboardMarkup(teaser_buttons)
        )
        return

    if action.startswith("teaser_build_"):
        if not is_admin(uid):
            return
        try:
            teaser_id = int(action.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            await q.message.reply_text("شناسه سریال نامعتبر است.")
            return
        teaser_series = db.execute(
            "SELECT id,name FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (teaser_id,)
        ).fetchone()
        if not teaser_series:
            await q.message.reply_text("سریال فعال پیدا نشد؛ آرشیو را دوباره باز کنید.")
            return
        base_dir = os.path.dirname(os.path.abspath(__file__))
        script_path = os.path.join(base_dir, "teaser_from_archive.py")
        if not os.path.isfile(script_path):
            await q.message.reply_text("فایل teaser_from_archive.py کنار main.py نصب نشده است.")
            return
        env = os.environ.copy()
        env["TELEGRAM_BOT_TOKEN"] = TOKEN or ""
        env["ADMIN_ID"] = str(DIAMOND_OWNER_ID)
        env["DB_PATH"] = DB_PATH
        env["TEASER_OUTPUT_DIR"] = os.path.join(base_dir, "teaser_output")
        await q.message.reply_text(
            f"⏳ ساخت تیزر «{teaser_series['name']}» شروع شد. اگر فایل قسمت‌ها بیش از ۲۰ مگابایت باشند، محدودیت Bot API ممکن است مانع دانلود شود."
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, script_path, str(teaser_series["name"]),
                cwd=base_dir, env=env,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=1200)
            report = stdout.decode("utf-8", "replace")[-3000:]
            if proc.returncode != 0:
                await q.message.reply_text("❌ ساخت تیزر انجام نشد.\n" + (report or "خطای نامشخص"))
                return
            safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(teaser_series["name"])).strip("_")[:60] or "Diamond_VIP"
            output_path = os.path.join(env["TEASER_OUTPUT_DIR"], f"{safe_name}_Diamond_VIP_Teaser.mp4")
            if not os.path.isfile(output_path) or os.path.getsize(output_path) <= 0:
                await q.message.reply_text("فایل MP4 خروجی پیدا نشد.\n" + report)
                return
            with open(output_path, "rb") as teaser_file:
                await context.bot.send_video(
                    chat_id=uid, video=teaser_file,
                    caption=f"🎬 تیزر آزمایشی: {teaser_series['name']}\nDiamond VIP | @MyVIPMovieCenterBot",
                    supports_streaming=True
                )
            await q.message.reply_text("✅ تیزر برای مدیر ارسال شد. پیش از انتشار، تصویر و متن را بازبینی کنید.")
        except asyncio.TimeoutError:
            await q.message.reply_text("⏱ ساخت تیزر بیش از ۲۰ دقیقه طول کشید و متوقف شد.")
        except Exception as exc:
            log.exception("Admin teaser generation failed for series %s", teaser_id)
            await q.message.reply_text(f"❌ خطا در ساخت تیزر: {str(exc)[:500]}")
        return

    if action in ("archive_movies", "archive_series") or action.startswith("archive_series_page_"):
        if not is_admin(uid): return
        if action == "archive_movies":
            await q.message.reply_text("در ساختار فعلی دیتابیس، آرشیو شامل سریال‌ها و فایل‌های قسمت است؛ نوع مستقل فیلم تعریف نشده است.")
            return
        try:
            page = int(action.rsplit("_", 1)[1]) if action.startswith("archive_series_page_") else 0
        except ValueError:
            page = 0
        page = max(0, page)
        page_size = 30
        total = db.execute("SELECT COUNT(*) FROM products WHERE category='series' AND deleted_at IS NULL").fetchone()[0]
        rows = db.execute(
            "SELECT id,name,price,active,file_id FROM products WHERE category='series' AND deleted_at IS NULL ORDER BY id DESC LIMIT ? OFFSET ?",
            (page_size, page * page_size)
        ).fetchall()
        archive_buttons = []
        for row in rows:
            status = "فعال" if row["active"] else "غیرفعال"
            label = f"📺 {row['name'][:42]} | {status}"
            archive_buttons.append([InlineKeyboardButton(label, callback_data=f"archive_open_{int(row['id'])}")])
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ قبلی", callback_data=f"archive_series_page_{page-1}"))
        if (page + 1) * page_size < total:
            nav.append(InlineKeyboardButton("بعدی ➡️", callback_data=f"archive_series_page_{page+1}"))
        if nav:
            archive_buttons.append(nav)
        # The actual archive page is opened through action="archive_series".
        # Keep teaser creation here as an inline action as well; the older
        # archive_admin reply-keyboard screen is not the normal entry route.
        unfinished_count = len(incomplete_series_uploads(1000))
        ready_count = len(series_ready_to_complete(1000))
        archive_buttons.append([InlineKeyboardButton(
            f"📋 پیگیری آپلود و پایان سریال‌ها ({unfinished_count + ready_count})",
            callback_data="series_upload_review")])
        unknown_count = len(unknown_series_for_review(1000))
        archive_buttons.append([InlineKeyboardButton(f"⚠️ بررسی سریال‌های قدیمیِ نامشخص ({unknown_count})", callback_data="series_status_review")])
        archive_buttons.append([InlineKeyboardButton("🎬 ساخت تیزر تبلیغاتی", callback_data="teaser_series")])
        archive_buttons.append([InlineKeyboardButton("🔎 جست‌وجوی آرشیو", callback_data="archive_search")])
        archive_buttons.append([
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
            InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
            InlineKeyboardButton("🔙 بازگشت", callback_data="back")
        ])
        title = f"📺 آرشیو سریال‌ها\nمجموع سریال‌ها: {total} | صفحه {page+1}"
        if not rows:
            title += "\nهنوز محتوایی ثبت نشده است."
        else:
            title += "\nبرای مدیریت سریال و تمام فایل‌های قسمت آن، نام سریال را انتخاب کنید."
        await q.message.reply_text(title, reply_markup=TelegramInlineKeyboardMarkup(archive_buttons))
        return

    if action == "archive_search":
        if not is_admin(uid): return
        context.user_data["admin_state"] = "archive_search"
        await q.message.reply_text("نام کامل یا بخشی از نام سریال یا قسمت را بنویسید؛ جست‌وجو با بخشی از نام هم انجام می‌شود.",
                                   reply_markup=persistent_back_only_keyboard())
        return

    if action == "archive_search_results":
        if not is_admin(uid): return
        search_term = str(context.user_data.get("archive_search_term") or "").strip()
        def _search_key(value):
            value = unicodedata.normalize("NFKC", str(value or "")).casefold()
            value = value.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک")
            value = re.sub(r"[\u064b-\u065f\u0670\u200c\u200d\u200e\u200f\ufeff]", "", value)
            return " ".join(value.split())

        needle = _search_key(search_term)
        candidates = db.execute(
            "SELECT p.id,p.name,p.category,p.active,p.parent_id, parent.name AS series_name "
            "FROM products p LEFT JOIN products parent ON parent.id=p.parent_id "
            "WHERE p.category IN ('series','episode') AND p.deleted_at IS NULL "
            "ORDER BY p.id DESC"
        ).fetchall() if needle else []
        rows = []
        for row in candidates:
            searchable = _search_key(row["name"])
            if row["category"] == "episode":
                searchable += " " + _search_key(row["series_name"])
            if needle in searchable:
                rows.append(row)
                if len(rows) >= 40:
                    break
        buttons = [[
            (f"📺 #{row['id']} | {str(row['name'])[:32]}" if row["category"] == "series"
             else f"🎞 #{row['id']} | {str(row['series_name'] or 'سریال')[:16]} / {str(row['name'])[:24]}")
        ] for row in rows]
        result_text = (f"نتایج جست‌وجو برای «{search_term}» (سریال و قسمت):\nبرای بازکردن مورد، دکمه پایین را بزنید."
                       if rows else f"سریال یا قسمتی با نام «{search_term or '---'}» پیدا نشد.")
        await q.message.reply_text(result_text, reply_markup=archive_reply_keyboard(buttons))
        return

    if action.startswith("archive_dups_confirm_"):
        if not is_admin(uid):
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            return
        cleanup = context.user_data.get("archive_duplicate_cleanup") or {}
        if int(cleanup.get("series_id", -1)) != series_id:
            await q.message.reply_text("پیش‌نمایش پاک‌سازی منقضی شده است؛ دوباره بررسی کنید.")
            return
        remove_ids = [int(x) for x in cleanup.get("remove_ids", [])]
        if not remove_ids:
            await q.message.reply_text("موردی برای حذف باقی نمانده است.")
            return
        placeholders = ",".join("?" for _ in remove_ids)
        # Revalidate each candidate at commit time; never delete the retained row.
        candidates = db.execute(
            f"SELECT id,name,source_chat_id,source_message_id FROM products WHERE parent_id=? AND category='episode' AND id IN ({placeholders}) AND deleted_at IS NULL",
            [series_id, *remove_ids]
        ).fetchall()
        actual_ids = [int(r["id"]) for r in candidates]
        if not actual_ids:
            context.user_data.pop("archive_duplicate_cleanup", None)
            await q.message.reply_text("موارد تکراری قبلاً تغییر کرده‌اند؛ دوباره آرشیو را بررسی کنید.")
            return
        ph = ",".join("?" for _ in actual_ids)
        db.execute(f"DELETE FROM secure_access_links WHERE product_id IN ({ph})", actual_ids)
        db.execute(f"UPDATE vip_deliveries SET status='skipped',error='رکورد تکراری قسمت به درخواست مدیر حذف دائمی شد' WHERE product_id IN ({ph})", actual_ids)
        delivered = db.execute(
            f"SELECT id,user_id,message_id FROM content_delivery_messages WHERE product_id IN ({ph}) AND deleted_at IS NULL", actual_ids
        ).fetchall()
        # Preserve orders and financial history; remove bot-delivered copies on a best-effort basis.
        deleted_copies = 0
        for sent_row in delivered:
            try:
                await context.bot.delete_message(chat_id=sent_row["user_id"], message_id=sent_row["message_id"])
                db.execute("UPDATE content_delivery_messages SET deleted_at=?,delete_error=NULL WHERE id=?", (stamp(), sent_row["id"]))
                deleted_copies += 1
            except Exception as exc:
                db.execute("UPDATE content_delivery_messages SET delete_error=? WHERE id=?", (str(exc)[:300], sent_row["id"]))
        deleted_sources = 0
        for row in candidates:
            if row["source_chat_id"] is not None and row["source_message_id"] is not None:
                try:
                    await context.bot.delete_message(chat_id=row["source_chat_id"], message_id=row["source_message_id"])
                    deleted_sources += 1
                except Exception as exc:
                    log.info("Could not remove duplicate source message product=%s: %s", row["id"], exc)
        db.execute(f"DELETE FROM products WHERE id IN ({ph}) AND parent_id=? AND category='episode'", [*actual_ids, series_id])
        db.commit()
        context.user_data.pop("archive_duplicate_cleanup", None)
        log_admin(uid, "archive_duplicate_episode_permanent_delete", f"series_id={series_id}; removed_ids={actual_ids}; preserved_orders=1; delivered_messages_deleted={deleted_copies}; source_messages_deleted={deleted_sources}")
        await q.message.reply_text(
            f"✅ {len(actual_ids)} رکورد تکراری از آرشیو و دیتابیس حذف دائمی شد.\n"
            f"نسخه‌های ارسالی ربات که حذف شدند: {deleted_copies} | پیام‌های اولیه آپلود که حذف شدند: {deleted_sources}\n"
            "سوابق سفارش‌ها و مبالغ پرداختی حفظ شدند. حذف پیام‌های تلگرام ممکن است به محدودیت‌های تلگرام برخورد کند؛ نسخه‌های ذخیره‌شده خارج از ربات قابل پاک‌سازی نیستند.",
            reply_markup=persistent_admin_keyboard("content"))
        return

    if action.startswith("archive_dups_preview_") or action.startswith("archive_dups_"):
        if not is_admin(uid):
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه سریال معتبر نیست.")
            return
        series = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series:
            await q.message.reply_text("سریال پیدا نشد.")
            return
        rows = db.execute("SELECT id,name,file_name,episode_number,file_unique_id FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL ORDER BY id", (series_id,)).fetchall()
        groups = {}
        for row in rows:
            no = _episode_display_number(row)
            if no > 0:
                groups.setdefault(no, []).append(row)
        duplicate_groups = {no: group for no, group in groups.items() if len(group) > 1}
        if not duplicate_groups:
            await q.message.reply_text(f"✅ در سریال «{series['name']}» شماره قسمت تکراری پیدا نشد.", reply_markup=persistent_admin_keyboard("content"))
            return
        plan = []
        lines = [f"بررسی تکراری‌های سریال «{series['name']}»:", "", "از هر شماره قسمت، رکورد با شناسه کمتر حفظ می‌شود و بقیه رکوردها پس از تأیید شما برای همیشه از دیتابیس حذف می‌شوند.", "سوابق سفارش‌ها و پرداخت‌ها حفظ می‌شوند."]
        for no, group in sorted(duplicate_groups.items()):
            keep = group[0]
            remove = group[1:]
            plan.extend(int(r["id"]) for r in remove)
            lines.append(f"\nقسمت {no:02d}: حفظ #{keep['id']} — {keep['name'] or 'بدون نام'} | فایل: {keep['file_name'] or 'نامشخص'}")
            for r in remove:
                lines.append(f"  حذف دائمی #{r['id']} — {r['name'] or 'بدون نام'} | فایل: {r['file_name'] or 'نامشخص'} | file_unique_id: {r['file_unique_id'] or 'نامشخص'}")
        context.user_data["archive_duplicate_cleanup"] = {"series_id": series_id, "remove_ids": plan}
        buttons = [[InlineKeyboardButton("⚠️ تأیید حذف دائمی موارد تکراری", callback_data=f"archive_dups_confirm_{series_id}")],
                   [InlineKeyboardButton("لغو", callback_data=f"archive_open_{series_id}")]]
        await q.message.reply_text("\n".join(lines) + f"\n\nتعداد رکوردهای حذف دائمی: {len(plan)}", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action == "series_upload_review":
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        unfinished = incomplete_series_uploads(100)
        ready = series_ready_to_complete(100)
        buttons = []
        lines = ["📋 پیگیری وضعیت آپلود سریال‌ها", ""]
        if unfinished:
            lines.append("⏳ سریال‌های نیمه‌تمام:")
            for item in unfinished:
                planned = int(item["planned_count"] or 0)
                received = int(item["received_count"] or 0)
                remaining = max(0, planned - received)
                lines.append(f"• {item['name']}: دریافت {received} از {planned} قسمت؛ باقی‌مانده {remaining}")
                buttons.append([InlineKeyboardButton(
                    f"▶️ ادامه «{str(item['name'])[:30]}» ({remaining} باقی‌مانده)",
                    callback_data=f"choose_series_{int(item['id'])}")])
        if ready:
            lines.extend(["", "🏁 همه قسمت‌های برنامه‌ریزی‌شده آپلود شده‌اند، اما پایان سریال اعلام نشده است:"])
            for item in ready:
                received = int(item["received_count"] or 0)
                buttons.append([InlineKeyboardButton(
                    f"✅ اعلام پایان «{str(item['name'])[:30]}»",
                    callback_data=f"series_finish_{int(item['id'])}")])
                lines.append(f"• {item['name']}: {received} از {int(item['planned_count'])} قسمت؛ آماده اعلام پایان")
        if not unfinished and not ready:
            lines.append("✅ سریال نیمه‌تمام یا آماده اعلام پایان وجود ندارد.")
        buttons.append([InlineKeyboardButton("➕ ثبت سریال جدید", callback_data="add_series")])
        buttons.append([InlineKeyboardButton("🔙 بازگشت به آرشیو", callback_data="archive_series")])
        await q.edit_message_text("\n".join(lines), reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if action == "series_status_review":
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        unknown = unknown_series_for_review(100)
        buttons = [[InlineKeyboardButton(f"📺 {str(item['name'])[:35]}", callback_data=f"archive_open_{int(item['id'])}")] for item in unknown]
        buttons.append([InlineKeyboardButton("🔙 بازگشت به آرشیو", callback_data="archive_series")])
        title = f"⚠️ بررسی وضعیت سریال‌های قدیمی\nتعداد نیازمند تعیین وضعیت: {len(unknown)}\n\nهر عنوان را باز کنید و وضعیت واقعی آن را مشخص کنید. تا آن زمان تحویل خودکار VIP انجام نمی‌شود."
        if not unknown:
            title = "✅ همه سریال‌های آرشیو وضعیت مشخص دارند."
        await q.edit_message_text(title, reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if (action.startswith("series_set_ongoing_") or action.startswith("series_set_waiting_")
            or action.startswith("series_set_completed_")):
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.answer("شناسه سریال نامعتبر است.", show_alert=True)
            return
        series = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series:
            await q.answer("سریال پیدا نشد.", show_alert=True)
            return
        if action.startswith("series_set_ongoing_"):
            set_series_ongoing(series_id, uid)
            # Classification may happen after a VIP period has already started.
            # Backfill this newly-confirmed ongoing title for every currently active subscriber.
            for subscriber_id in current_vip_user_ids():
                if is_subscription_suspended(subscriber_id):
                    continue
                if not vip_series_is_selected(subscriber_id, series_id, now()):
                    continue
                record_vip_series_start(subscriber_id, series_id, at_time=now())
                db.execute("INSERT OR IGNORE INTO vip_deliveries(user_id,product_id,status,created_at) VALUES(?,?,'pending',?)",
                           (int(subscriber_id), series_id, stamp()))
                db.commit()
                try:
                    await process_vip_delivery(context, int(subscriber_id), series_id)
                except Exception:
                    log.exception("Legacy series review backfill failed user=%s series=%s", subscriber_id, series_id)
            await q.answer("وضعیت در حال انتشار ثبت شد.", show_alert=True)
            await q.edit_message_text(f"⏳ سریال «{series['name']}» در حال انتشار ثبت شد. انتشار قسمت‌های جدید برای مشترکان واجد شرایط پیگیری می‌شود.", reply_markup=TelegramInlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت به سریال", callback_data=f"archive_open_{series_id}")],[InlineKeyboardButton("📋 بررسی موارد بعدی", callback_data="series_status_review")]]))
        elif action.startswith("series_set_waiting_"):
            set_series_waiting(series_id, uid)
            await q.answer("وضعیت انتظار ادامه ثبت شد.", show_alert=True)
            await q.edit_message_text(
                f"⏸ سریال «{series['name']}» در وضعیت «در انتظار ادامه» قرار گرفت. این وضعیت به معنی پایان سریال نیست؛ با انتشار قسمت جدید، روند انتشار دوباره فعال می‌شود.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به سریال", callback_data=f"archive_open_{series_id}")],
                    [InlineKeyboardButton("📋 بررسی موارد بعدی", callback_data="series_status_review")]
                ])
            )
        else:
            count = mark_series_completed(series_id, uid)
            auto_sent, auto_failed = await deliver_completed_series_to_active_vips(context, series_id)
            await q.answer("پایان‌یافته ثبت شد.", show_alert=True)
            await q.edit_message_text(f"🏁 سریال «{series['name']}» پایان‌یافته ثبت شد. تعداد قسمت‌های موجود: {count}.\nتحویل خودکار برای مشترکان واجد شرایط: {auto_sent} موفق، {auto_failed} ناموفق.", reply_markup=TelegramInlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت به سریال", callback_data=f"archive_open_{series_id}")],[InlineKeyboardButton("📋 بررسی موارد بعدی", callback_data="series_status_review")]]))
        return

    if action.startswith("series_finish_"):
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.answer("شناسه سریال نامعتبر است.", show_alert=True)
            return
        series = db.execute("SELECT id,name,planned_episode_count FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series:
            await q.answer("سریال پیدا نشد.", show_alert=True)
            return
        if series_is_completed(series_id):
            await q.answer("این سریال قبلاً پایان‌یافته ثبت شده است.", show_alert=True)
            return
        actual_count = mark_series_completed(series_id, uid)
        auto_sent, auto_failed = await deliver_completed_series_to_active_vips(context, series_id)
        sent, failed = await notify_series_completion(context.bot, series_id, series["name"])
        planned_count = int(series["planned_episode_count"] or 0)
        planned_text = str(planned_count) if planned_count else "ثبت نشده"
        await q.answer("پایان سریال ثبت شد.", show_alert=True)
        await q.message.reply_text(
            f"✅ پایان سریال «{series['name']}» ثبت شد.\n"
            f"تعداد واقعی قسمت‌های بارگذاری‌شده: {actual_count} از {planned_text}\n"
            f"اعلان برای {sent} نفر ارسال شد؛ ناموفق: {failed} نفر.\n"
            "تعداد واقعی و تاریخ پایان در آرشیو سریال ذخیره شدند."
        )
        return

    if action.startswith("series_reopen_"):
        if not is_admin(uid):
            await q.answer("فقط مدیر مجاز است.", show_alert=True)
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.answer("شناسه سریال نامعتبر است.", show_alert=True)
            return
        series = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series:
            await q.answer("سریال پیدا نشد.", show_alert=True)
            return
        reopen_series(series_id, uid)
        await q.answer("وضعیت سریال به در حال انتشار برگشت.", show_alert=True)
        await q.message.reply_text(f"⏳ سریال «{series['name']}» دوباره در وضعیت در حال انتشار قرار گرفت.")
        return

    if action.startswith("archive_open_"):
        if not is_admin(uid): return
        match = re.fullmatch(r"archive_open_(\d+)(?:_p(\d+))?", action)
        if not match:
            await q.message.reply_text("شناسه محتوا معتبر نیست."); return
        pid = int(match.group(1))
        episode_page = int(match.group(2) or 0)
        product = db.execute("SELECT * FROM products WHERE id=? AND deleted_at IS NULL", (pid,)).fetchone()
        if not product or product["category"] not in ("series", "episode"):
            await q.message.reply_text("محتوا یا فایل موردنظر در آرشیو پیدا نشد."); return

        price_text = money(product["price"]) if product["category"] != "episode" else "جزو قیمت کل سریال"
        lines = [f"🗂 {product['name']}", f"شناسه: {pid}", f"نوع: {product['category']}",
                 f"قیمت: {price_text}", f"فایل ثبت‌شده: {'بله' if product['file_id'] else 'خیر'}"]
        inline_rows = []

        if product["category"] == "series":
            series_state = get_series_status(pid)
            completed = series_state == "completed"
            if series_state is None:
                lines.extend(["", "⚠️ وضعیت انتشار: نامشخص (سریال قدیمی؛ نیازمند بررسی مدیر)",
                              "تا تعیین وضعیت، تحویل خودکار VIP برای این سریال انجام نمی‌شود."])
                inline_rows.append([
                    InlineKeyboardButton("⏳ در حال انتشار", callback_data=f"series_set_ongoing_{pid}"),
                    InlineKeyboardButton("🏁 پایان‌یافته", callback_data=f"series_set_completed_{pid}"),
                ])
            elif series_state == "waiting":
                lines.append("⏸ وضعیت انتشار: در انتظار ادامه؛ سریال پایان‌یافته نیست.")
                inline_rows.append([
                    InlineKeyboardButton("▶️ ادامه انتشار", callback_data=f"series_set_ongoing_{pid}"),
                    InlineKeyboardButton("🏁 پایان سریال", callback_data=f"series_finish_{pid}"),
                ])
            elif completed:
                completion = db.execute(
                    "SELECT actual_episode_count,completed_at FROM series_completion WHERE series_id=?",
                    (pid,)
                ).fetchone()
                if completion:
                    lines.append(f"تعداد واقعی قسمت‌های ثبت‌شده هنگام پایان: {int(completion['actual_episode_count'])}")
                    lines.append(f"تاریخ ثبت پایان: {format_jalali_datetime(completion['completed_at'])}")
                lines.append("دسترسی تکمیل VIP برای این سریال متوقف شده است.")
                inline_rows.append([InlineKeyboardButton("↩️ بازگشایی سریال", callback_data=f"series_reopen_{pid}")])
            elif series_state == "ongoing":
                lines.append("⏳ وضعیت انتشار: در حال انتشار.")
                inline_rows.append([
                    InlineKeyboardButton("⏸ انتظار ادامه", callback_data=f"series_set_waiting_{pid}"),
                    InlineKeyboardButton("🏁 پایان سریال", callback_data=f"series_finish_{pid}"),
                ])
            inline_rows.append([InlineKeyboardButton("🔄 تازه‌سازی", callback_data=f"archive_open_{pid}_p{episode_page}")])

            episodes = db.execute(
                "SELECT id,name,active,file_id,episode_number,file_name FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL",
                (pid,)
            ).fetchall()
            episodes = sorted(episodes, key=_episode_sort_key)
            total_eps = len(episodes)
            numbered = {}
            unnumbered = []
            for ep in episodes:
                number = _episode_display_number(ep)
                if number < 1:
                    unnumbered.append(ep)
                else:
                    numbered.setdefault(number, []).append(ep)

            max_number = max(numbered.keys(), default=0)
            # Show files received by an in-progress batch directly in the series
            # archive as temporary episode slots. Files already saved as inactive
            # pending products are excluded here to avoid showing the same upload twice.
            pending_rows = db.execute(
                """SELECT s.id AS session_id,i.file_name,i.file_id,i.file_type,
                          i.source_chat_id,i.source_message_id
                   FROM episode_batch_sessions s
                   JOIN episode_batch_items i ON i.session_id=s.id
                   WHERE s.parent_id=? AND s.status='collecting'
                     AND NOT EXISTS (
                         SELECT 1 FROM products p
                         WHERE p.parent_id=s.parent_id AND p.category='episode'
                           AND p.deleted_at IS NULL
                           AND p.source_chat_id=i.source_chat_id
                           AND p.source_message_id=i.source_message_id
                     )
                   ORDER BY s.id,i.source_message_id""",
                (pid,)
            ).fetchall()
            pending_by_number = {}
            occupied_for_pending = set(numbered.keys())
            for pending in pending_rows:
                suggested = _episode_filename_number(pending["file_name"])
                if not suggested or suggested < 1 or suggested in occupied_for_pending or suggested in pending_by_number:
                    suggested = max(occupied_for_pending | set(pending_by_number.keys()), default=0) + 1
                    while suggested in occupied_for_pending or suggested in pending_by_number:
                        suggested += 1
                pending_by_number.setdefault(suggested, []).append(pending)
            planned_count = max(0, int(product["planned_episode_count"] or 0))
            expected_max = max(max_number, planned_count, max(pending_by_number.keys(), default=0))
            # Fifteen numbered slots per page keeps the archive compact while
            # showing more than ten episodes; navigation edits this same message.
            episode_page_size = 15
            # Include the planned tail as explicit empty upload slots, even when
            # no file has yet been uploaded for the final expected episode numbers.
            page_count = max(1, (expected_max + episode_page_size - 1) // episode_page_size)
            episode_page = min(episode_page, page_count - 1)
            first_number = episode_page * episode_page_size + 1
            last_number = min(expected_max, first_number + episode_page_size - 1)
            missing_numbers = [n for n in range(1, expected_max + 1) if n not in numbered and n not in pending_by_number]
            lines.extend([
                "",
                f"تعداد قسمت برنامه‌ریزی‌شده: {planned_count or 'ثبت نشده'} | فایل‌های ثبت‌شده: {total_eps} | فایل‌های موقت در صف: {len(pending_rows)}",
                f"شماره‌های خالی در بازه برنامه‌ریزی‌شده/ثبت‌شده: {len(missing_numbers)}",
                f"جدول قسمت‌ها | صفحه {episode_page + 1} از {page_count}",
                "شماره | وضعیت | نام اصلی فایل"
            ])

            if expected_max:
                for number in range(first_number, last_number + 1):
                    rows_for_number = numbered.get(number, [])
                    pending_for_number = pending_by_number.get(number, [])
                    if not rows_for_number and not pending_for_number:
                        lines.append(f"❌ قسمت {number:02d} | مفقود — باید فایل این شماره آپلود شود")
                        inline_rows.append([InlineKeyboardButton(
                            f"➕ آپلود قسمت {number:02d}", callback_data=f"choose_series_{pid}"
                        )])
                        continue
                    for pending in pending_for_number:
                        pending_name = pending["file_name"] or f"فایل تلگرام #{pending['source_message_id']}"
                        if len(pending_name) > 120:
                            pending_name = pending_name[:117] + "…"
                        lines.append(f"⏳ قسمت {number:02d} | دریافت‌شده، در انتظار تأیید نهایی | {pending_name}")
                    for ep in rows_for_number:
                        epid = int(ep["id"])
                        ep_status = "فایل موجود" if ep["file_id"] else "رکورد بدون فایل"
                        original_name = ep["file_name"] or "نام فایل ثبت نشده"
                        if len(original_name) > 160:
                            original_name = original_name[:157] + "…"
                        duplicate_mark = " | شماره تکراری" if len(rows_for_number) > 1 else ""
                        lines.append(f"{'⚠️' if len(rows_for_number) > 1 else '✅'} قسمت {number:02d} | {ep_status}{duplicate_mark} | {original_name}")
                        inline_rows.append([
                            InlineKeyboardButton(f"🎞 قسمت {number:02d} · #{epid}", callback_data=f"archive_open_{epid}"),
                            InlineKeyboardButton("🔢 تغییر شماره", callback_data=f"archive_editnumber_{epid}"),
                        ])
                        inline_rows.append([
                            InlineKeyboardButton("▶️ فایل", callback_data=f"archive_preview_{epid}"),
                            InlineKeyboardButton("🔄 جایگزینی", callback_data=f"archive_replace_{epid}"),
                            InlineKeyboardButton("🗑 حذف", callback_data=f"delete_{epid}"),
                        ])
            else:
                lines.append("هنوز هیچ شماره قسمتی در آرشیو ثبت نشده است.")
                inline_rows.append([InlineKeyboardButton("➕ افزودن قسمت به این سریال", callback_data=f"choose_series_{pid}")])

            if unnumbered:
                lines.extend(["", f"⚠️ قسمت‌های بدون شماره معتبر: {len(unnumbered)}"])
                for ep in unnumbered[:10]:
                    epid = int(ep["id"])
                    lines.append(f"• شناسه #{epid} | {ep['file_name'] or 'نام فایل ثبت نشده'} | شماره نیازمند اصلاح")
                    inline_rows.append([InlineKeyboardButton(
                        f"🔢 تعیین شماره برای #{epid}", callback_data=f"archive_editnumber_{epid}"
                    )])
                if len(unnumbered) > 10:
                    lines.append(f"… و {len(unnumbered) - 10} مورد دیگر بدون شماره معتبر")

            nav = []
            if episode_page > 0:
                nav.append(InlineKeyboardButton("⬅️ قسمت‌های قبلی", callback_data=f"archive_open_{pid}_p{episode_page-1}"))
            if episode_page + 1 < page_count:
                nav.append(InlineKeyboardButton("قسمت‌های بعدی ➡️", callback_data=f"archive_open_{pid}_p{episode_page+1}"))
            if nav:
                inline_rows.append(nav)
    
        else:
            lines.append(f"شماره قسمت: {_episode_display_number(product):02d}")
            lines.append(f"نام فایل اصلی: {product['file_name'] or 'در تلگرام دریافت نشده'}")
            parent_id = int(product["parent_id"] or 0)
            if parent_id:
                inline_rows.append([InlineKeyboardButton("🔙 بازگشت به سریال مادر", callback_data=f"archive_open_{parent_id}")])

        if product["file_id"]:
            inline_rows.append([
                InlineKeyboardButton("▶️ مشاهده فایل", callback_data=f"archive_preview_{pid}"),
                InlineKeyboardButton("🔄 جایگزینی فایل", callback_data=f"archive_replace_{pid}"),
            ])
        elif product["category"] == "episode":
            inline_rows.append([InlineKeyboardButton("📥 ثبت فایل قسمت", callback_data=f"archive_replace_{pid}")])
        # Episode labels are intentionally not editable: only their numeric order is managed.
        if product["category"] == "series":
            inline_rows.append([
                InlineKeyboardButton("✏️ تغییر نام", callback_data=f"archive_editname_{pid}"),
                InlineKeyboardButton("🗑 حذف سریال", callback_data=f"delete_{pid}"),
            ])
        elif product["category"] == "episode":
            inline_rows.append([
                InlineKeyboardButton("🔢 اصلاح شماره", callback_data=f"archive_editnumber_{pid}"),
                InlineKeyboardButton("🗑 حذف قسمت", callback_data=f"delete_{pid}"),
            ])
        inline_rows.append([InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
                            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")])

        archive_text = "\n".join(lines)
        if len(archive_text) > 3900:
            archive_text = archive_text[:3750].rsplit("\n", 1)[0] + "\n… برای دیدن سایر قسمت‌ها از دکمه صفحه بعد استفاده کنید."
        try:
            await q.edit_message_text(
                archive_text,
                reply_markup=TelegramInlineKeyboardMarkup(inline_rows),
                disable_web_page_preview=True,
            )
        except Exception as edit_exc:
            if "message is not modified" not in str(edit_exc).lower():
                log.warning("Admin archive page edit failed product=%s page=%s: %s", pid, episode_page, edit_exc)
                await q.message.reply_text(archive_text, reply_markup=TelegramInlineKeyboardMarkup(inline_rows),
                                           disable_web_page_preview=True)
        return

    if action.startswith("archive_editnumber_"):
        if not is_admin(uid):
            return
        try:
            episode_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه قسمت معتبر نیست.")
            return
        episode = db.execute("SELECT id,name,parent_id,episode_number FROM products WHERE id=? AND category='episode' AND deleted_at IS NULL", (episode_id,)).fetchone()
        if not episode:
            await q.message.reply_text("قسمت موردنظر در آرشیو پیدا نشد.")
            return
        context.user_data["archive_edit_episode_id"] = episode_id
        context.user_data["archive_edit_episode_parent_id"] = int(episode["parent_id"] or 0)
        context.user_data["admin_state"] = "archive_edit_episode_number"
        await q.message.reply_text(f"شماره فعلی قسمت: {int(episode['episode_number'] or 0)}\nفقط شماره جدید را به‌صورت عددی وارد کنید (مثلاً ۲). نام قسمت و فایل تغییر نمی‌کند. اگر شماره ۲ متعلق به قسمت دیگری باشد، شماره دو قسمت با هم جابه‌جا می‌شود.", reply_markup=persistent_back_only_keyboard())
        return

    if action.startswith("archive_preview_"):
        if not is_admin(uid): return
        try: pid = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه فایل معتبر نیست."); return
        product = db.execute("SELECT * FROM products WHERE id=? AND deleted_at IS NULL", (pid,)).fetchone()
        if not product or product["category"] != "episode" or not product["file_id"]:
            await q.message.reply_text("پیش‌نمایش فقط برای فایل قسمت‌های سریال فعال است."); return
        try:
            if product["file_type"] == "document":
                await context.bot.send_document(chat_id=uid, document=product["file_id"],
                    caption=f"پیش‌نمایش مدیریتی: {product['name']}", protect_content=False)
            else:
                await context.bot.send_video(chat_id=uid, video=product["file_id"],
                    caption=f"پیش‌نمایش مدیریتی: {product['name']}", protect_content=False)
            # Keep the media message only; do not send a duplicate admin confirmation.
        except Exception as exc:
            log.exception("Admin archive preview failed product=%s", pid)
            await q.message.reply_text(f"ارسال فایل برای مدیر ناموفق بود: {str(exc)[:250]}")
        return

    if action.startswith("archive_editname_"):
        if not is_admin(uid): return
        pid = int(action.rsplit("_", 1)[1])
        product = db.execute("SELECT category FROM products WHERE id=? AND deleted_at IS NULL", (pid,)).fetchone()
        if not product or product["category"] not in ("series", "episode"):
            await q.message.reply_text("فقط سریال‌ها و قسمت‌های آن‌ها قابل ویرایش هستند."); return
        # Preserve the exact archive context while the administrator edits a
        # series/episode name. Episode edits must return to their parent series.
        edit_row = db.execute(
            "SELECT id,category,parent_id FROM products WHERE id=? AND deleted_at IS NULL",
            (pid,),
        ).fetchone()
        return_series_id = (
            int(edit_row["parent_id"])
            if edit_row and edit_row["category"] == "episode" and edit_row["parent_id"]
            else pid
        )
        context.user_data.update(
            admin_state="archive_edit_name",
            archive_product_id=pid,
            archive_return_series_id=return_series_id,
        )
        await q.message.reply_text(
            "✏️ تغییر نام\nنام جدید را ارسال کنید. برای لغو، دکمه «🔙 بازگشت» را بزنید؛ به صفحه همین سریال برمی‌گردید.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if action.startswith("archive_editprice_"):
        if not is_admin(uid): return
        await q.message.reply_text("قیمت سریال‌ها یکسان است و فقط از بخش «مدیریت قیمت سریال‌ها» تغییر می‌کند.",
                                   reply_markup=persistent_admin_keyboard("content"))
        return

    if action.startswith("archive_replace_"):
        if not is_admin(uid):
            return
        try:
            episode_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.answer("شناسه قسمت معتبر نیست.", show_alert=True)
            return
        episode = db.execute(
            "SELECT id,name,parent_id,file_id FROM products "
            "WHERE id=? AND category='episode' AND deleted_at IS NULL",
            (episode_id,),
        ).fetchone()
        if not episode:
            await q.answer("قسمت موردنظر پیدا نشد.", show_alert=True)
            return
        context.user_data["archive_product_id"] = episode_id
        context.user_data["admin_state"] = "archive_replace_file"
        await q.message.reply_text(
            f"🔄 جایگزینی فایل قسمت «{episode['name']}»\n"
            f"فایل فعلی: {'ثبت شده' if episode['file_id'] else 'وجود ندارد'}\n"
            "فایل ویدئویی جدید را به‌صورت ویدئو یا سند ارسال کنید. "
            "پس از ثبت، فایل قبلی در سابقه نگهداری می‌شود و قسمت/خریدها دوباره ایجاد نمی‌شوند.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if action in ("add_movie", "add_series", "add_episode", "add_series_new"):
        if not is_admin(uid):
            return
        if action == "add_movie":
            await q.message.reply_text("ثبت فیلم غیرفعال است؛ فقط سریال و قسمت‌های آن قابل ثبت هستند.")
            return
        if action == "add_series":
            unfinished = incomplete_series_uploads()
            ready = series_ready_to_complete()
            if unfinished or ready:
                buttons = []
                lines = ["⚠️ قبل از ثبت سریال جدید، وضعیت سریال‌های قبلی را بررسی کنید:", ""]
                if unfinished:
                    lines.append("⏳ سریال‌های نیمه‌تمام:")
                    for item in unfinished:
                        planned = int(item["planned_count"] or 0)
                        received = int(item["received_count"] or 0)
                        remaining = max(0, planned - received)
                        lines.append(f"• {item['name']}: {received} از {planned}؛ {remaining} قسمت باقی‌مانده")
                        buttons.append([InlineKeyboardButton(
                            f"▶️ ادامه «{str(item['name'])[:30]}» | {remaining} باقی‌مانده",
                            callback_data=f"choose_series_{int(item['id'])}")])
                if ready:
                    lines.extend(["", "🏁 همه قسمت‌های برنامه‌ریزی‌شده آپلود شده‌اند، اما پایان سریال اعلام نشده است:"])
                    for item in ready:
                        buttons.append([InlineKeyboardButton(
                            f"✅ اعلام پایان «{str(item['name'])[:30]}»",
                            callback_data=f"series_finish_{int(item['id'])}")])
                buttons.append([InlineKeyboardButton("➕ ثبت سریال جدید با وجود این موارد",
                                                     callback_data="add_series_new")])
                buttons.append([InlineKeyboardButton("📋 مشاهده فهرست پیگیری", callback_data="series_upload_review")])
                buttons.append([InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")])
                await q.message.reply_text("\n".join(lines),
                    reply_markup=TelegramInlineKeyboardMarkup(buttons))
                return
        if action == "add_episode":
            series = db.execute("SELECT id,name FROM products WHERE category='series' AND deleted_at IS NULL ORDER BY id DESC").fetchall()
            if not series:
                await q.message.reply_text("ابتدا یک سریال ثبت کنید.")
                return
            series_buttons = [
                InlineKeyboardButton(s["name"], callback_data=f"choose_series_{s['id']}")
                for s in series
            ]
            buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]
            await q.message.reply_text("سریال را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(buttons))
            return
        context.user_data["admin_state"] = "new_name"
        context.user_data["new_kind"] = "series"
        prompt = await q.message.reply_text(
            "نام سریال را بفرستید. برای لغو و بازگشت به منوی سریال‌ها، از دکمه‌های نوار پایین استفاده کنید.",
            reply_markup=persistent_back_only_keyboard()
        )
        context.user_data["series_flow_chat_id"] = prompt.chat_id
        context.user_data["series_flow_message_id"] = prompt.message_id
        return

    if action.startswith("choose_series_"):
        if not is_admin(uid):
            return
        series_id = int(action.rsplit("_", 1)[1])
        context.user_data["parent_series"] = series_id
        context.user_data["pending_parent_series"] = series_id
        context.user_data.pop("pending_file_product", None)
        context.user_data.pop("episode_batch_state", None)
        context.user_data.pop("episode_batch_collect", None)
        context.user_data["pending_parent_series"] = series_id
        parent = db.execute(
            "SELECT id,name,planned_episode_count FROM products "
            "WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (series_id,)
        ).fetchone()
        if not parent:
            await q.message.reply_text("سریال انتخاب‌شده در دسترس نیست؛ دوباره انتخاب کنید.")
            return
        unfinished = db.execute(
            "SELECT id,expected_count,(SELECT COUNT(*) FROM episode_batch_items i WHERE i.session_id=s.id) AS received "
            "FROM episode_batch_sessions s WHERE parent_id=? AND status='collecting' ORDER BY id DESC",
            (series_id,)
        ).fetchall()
        buttons = []
        for pending_session in unfinished:
            buttons.append([InlineKeyboardButton(
                f"▶️ ادامه صف #{pending_session['id']} ({pending_session['received']} از {pending_session['expected_count']})",
                callback_data=f"episode_batch_resume_{pending_session['id']}"
            )])
        missing_slots = _episode_missing_slots(series_id, parent["planned_episode_count"])
        if missing_slots:
            buttons.insert(0, [InlineKeyboardButton(
                f"📥 همه قسمت‌های خالی ({len(missing_slots)})",
                callback_data=f"episode_batch_start_all_{series_id}"
            )])
            slot_text = "، ".join(f"{number:02d}" for number in missing_slots)
            prompt_text = (
                f"سریال انتخاب شد: «{parent['name']}».\n\n"
                f"قسمت‌های خالی: {slot_text}\n\n"
                "برای دریافت همه قسمت‌های خالی، گزینه «همه قسمت‌های خالی» را بزنید؛ "
                "یا تعداد دلخواه فایل را جداگانه مشخص کنید."
            )
        else:
            prompt_text = (
                f"سریال انتخاب شد: «{parent['name']}».\n\n"
                "قسمت خالیِ مشخصی برای این سریال پیدا نشد. تعداد کل قسمت‌های سریال را در تنظیمات آرشیو بررسی کنید."
            )
        if missing_slots:
            buttons.insert(1, [InlineKeyboardButton(
                "🔢 تعیین تعداد فایل دلخواه",
                callback_data=f"episode_batch_start_count_{series_id}"
            )])
            prompt_text = (
                f"سریال انتخاب شد: «{parent['name']}».\n\n"
                f"قسمت‌های خالی: {slot_text}\n\n"
                "اگر «همه قسمت‌های خالی» را انتخاب کنید، تعداد فایل‌ها خودکار محاسبه می‌شود. "
                "در غیر این صورت تعداد فایل دلخواه را وارد کنید."
            )
        buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="back")])
        context.user_data["admin_state"] = None
        await q.message.reply_text(
            prompt_text,
            reply_markup=TelegramInlineKeyboardMarkup(buttons),
        )
        return

    if action == "series_name_prompt":
        if not is_admin(uid):
            return
        context.user_data.pop("new_series_episode_count", None)
        context.user_data["admin_state"] = "new_name"
        context.user_data["new_kind"] = "series"
        await update_series_flow_prompt(
            q, context, "نام سریال را بفرستید.",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 بازگشت", callback_data="back")],
                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
            ])
        )
        return

    if action == "series_episode_count_prompt":
        if not is_admin(uid):
            return
        context.user_data["admin_state"] = "new_series_episode_count"
        await update_series_flow_prompt(
            q, context,
            f"تعداد کل قسمت‌های این سریال را وارد کنید. قیمت پیشنهادی بر اساس قیمت پایه فعلی هر قسمت ({money(get_series_episode_base_price())}) محاسبه می‌شود.",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("🔙 بازگشت به نام سریال", callback_data="series_name_prompt")],
                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
            ])
        )
        return

    if action == "series_price_choice":
        if not is_admin(uid):
            return
        name = context.user_data.get("new_product_name")
        count = int(context.user_data.get("new_series_episode_count") or 0)
        if not name or count < 1:
            await update_series_flow_prompt(
                q, context, "اطلاعات سریال ناقص است؛ تعداد قسمت را دوباره وارد کنید.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به نام سریال", callback_data="series_name_prompt")],
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                ])
            )
            context.user_data["admin_state"] = "new_series_episode_count"
            return
        context.user_data["admin_state"] = None
        await update_series_flow_prompt(
            q, context,
            f"تعداد قسمت‌ها: {count}\nقیمت پیشنهادی خودکار: {money(count * get_series_episode_base_price())} تومان\n\nقیمت خودکار تأیید می‌شود یا قیمت دستی وارد می‌کنید؟",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("✅ تأیید قیمت خودکار", callback_data="series_price_auto")],
                [InlineKeyboardButton("✏️ تعیین قیمت دستی", callback_data="series_price_manual")],
                [InlineKeyboardButton("🔙 بازگشت به تعداد قسمت‌ها", callback_data="series_episode_count_prompt")],
                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
            ])
        )
        return

    if action == "series_price_auto":
        if not is_admin(uid): return
        name = context.user_data.get("new_product_name")
        count = int(context.user_data.get("new_series_episode_count") or 0)
        if not name or count < 1:
            await q.message.reply_text("اطلاعات سریال ناقص است؛ افزودن سریال را دوباره آغاز کنید.")
            return
        duplicate = _find_duplicate_series(name)
        if duplicate:
            await update_series_flow_prompt(
                q, context,
                f"⚠️ سریال «{duplicate['name']}» قبلاً ثبت شده است؛ ثبت مجدد انجام نشد.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به نام سریال", callback_data="series_name_prompt")],
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                ])
            )
            context.user_data["admin_state"] = "new_name"
            return
        base_price = get_series_episode_base_price()
        price = count * base_price
        cur = db.execute("INSERT INTO products(name,category,price,planned_episode_count,published_at,price_mode) VALUES(?,?,?,?,?,'auto')", (name, "series", price, count, stamp()))
        set_series_ongoing(int(cur.lastrowid), uid)
        db.commit()
        await deliver_new_content_to_active_vips(context, int(cur.lastrowid))
        await update_series_flow_prompt(q, context, f"✅ سریال ثبت شد.\nتعداد قسمت برنامه‌ریزی‌شده: {count}\nقیمت ثبت‌شده: {money(price)} تومان (هر قسمت {money(base_price)}).",
                                        reply_markup=TelegramInlineKeyboardMarkup([
                                            [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                                            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                                        ]))
        clear_transient_flow_state(context)
        return

    if action == "series_price_manual":
        if not is_admin(uid): return
        context.user_data["admin_state"] = "new_series_manual_price"
        try:
            await update_series_flow_prompt(q, context, "قیمت کل سریال را به تومان و فقط با عدد مثبت وارد کنید.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به انتخاب قیمت", callback_data="series_price_choice")],
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                    [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                ]))
            context.user_data["series_flow_chat_id"] = q.message.chat_id
            context.user_data["series_flow_message_id"] = q.message.message_id
        except Exception:
            await q.message.reply_text("قیمت کل سریال را به تومان و فقط با عدد مثبت وارد کنید.",
                                       reply_markup=persistent_back_only_keyboard())
        return

    if action == "prices":
        if not is_admin(uid): return
        plan_buttons = []
        for m in range(1,13):
            pr = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_{m}",)).fetchone()
            en = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_enabled_{m}",)).fetchone()
            label = f"{m} ماه | {money(pr['value']) if pr and int(pr['value'])>0 else 'قیمت ثبت نشده'} | {'فعال' if en and en['value']=='1' else 'غیرفعال'}"
            plan_buttons.append(InlineKeyboardButton(label, callback_data=f"vip_edit_{m}"))
        buttons = [plan_buttons[i:i + 2] for i in range(0, len(plan_buttons), 2)]
        buttons.append([
            InlineKeyboardButton("🔙 بازگشت", callback_data="back"),
            InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
        ])
        base_row = db.execute("SELECT value FROM settings WHERE key='vip_base_price'").fetchone()
        base_value = int(base_row["value"]) if base_row else VIP_BASE_PRICE_INITIAL
        await q.message.reply_text(
            f"مدیریت ۱۲ پلن VIP\nقیمت پایه یک‌ماهه: {money(base_value)} تومان\n\n"
            "با تغییر قیمت پلن یک‌ماهه، قیمت تمام پلن‌ها طبق نسبت‌های قبلی خودکار محاسبه می‌شود. "
            "قیمت هر ماه دیگر را نیز می‌توانید جداگانه ویرایش کنید.",
            reply_markup=InlineKeyboardMarkup(buttons, navigation=True))
        return

    if action.startswith("vip_edit_"):
        if not is_admin(uid): return
        m=int(action.rsplit("_",1)[1])
        pr=db.execute("SELECT value FROM settings WHERE key=?",(f"vip_{m}",)).fetchone()
        en=db.execute("SELECT value FROM settings WHERE key=?",(f"vip_enabled_{m}",)).fetchone()
        buttons=[[InlineKeyboardButton("✏️ تغییر قیمت",callback_data=f"vip_setprice_{m}")],
                 [InlineKeyboardButton("🔄 فعال/غیرفعال",callback_data=f"vip_plan_toggle_{m}")],
                 [InlineKeyboardButton("🔙 بازگشت",callback_data="back")],
                 [InlineKeyboardButton("⚙️ پنل مدیریت",callback_data="admin")]]
        await q.message.reply_text(f"پلن {m} ماهه\nقیمت: {money(pr['value']) if pr else 'ثبت نشده'}\nوضعیت: {'فعال' if en and en['value']=='1' else 'غیرفعال'}",
                                   reply_markup=InlineKeyboardMarkup(buttons, navigation=True))
        return

    if action.startswith("vip_setprice_"):
        if not is_admin(uid): return
        context.user_data['admin_state']='vip_price_value'; context.user_data['vip_months']=int(action.rsplit('_',1)[1])
        await q.message.reply_text("قیمت جدید را به تومان و فقط با عدد مثبت بفرستید. برای لغو و بازگشت، دکمه‌های پایین را بزنید.",
                                   reply_markup=InlineKeyboardMarkup([
                                       [InlineKeyboardButton("🔙 بازگشت", callback_data="back")],
                                       [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                                   ], navigation=True))
        return

    if action.startswith("vip_plan_toggle_"):
        if not is_admin(uid): return
        m=int(action.rsplit('_',1)[1]); row=db.execute("SELECT value FROM settings WHERE key=?",(f"vip_enabled_{m}",)).fetchone()
        new='0' if row and row['value']=='1' else '1'
        db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(f"vip_enabled_{m}",new))
        log_admin(uid,"vip_plan_toggle",f"months={m}, enabled={new}")
        await q.message.reply_text(f"پلن {m} ماهه {'فعال' if new=='1' else 'غیرفعال'} شد.",
                                   reply_markup=InlineKeyboardMarkup([
                                       [InlineKeyboardButton("🔙 بازگشت", callback_data="back")],
                                       [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                                   ], navigation=True))
        return

    if action == "series_episode_base_price":
        if not is_admin(uid):
            return
        base_price = get_series_episode_base_price()
        auto_count = db.execute("SELECT COUNT(*) FROM products WHERE category='series' AND deleted_at IS NULL AND price_mode='auto'").fetchone()[0]
        manual_count = db.execute("SELECT COUNT(*) FROM products WHERE category='series' AND deleted_at IS NULL AND price_mode='manual'").fetchone()[0]
        context.user_data["admin_state"] = "series_episode_base_price_value"
        await q.message.reply_text(
            f"💰 قیمت پایه هر قسمت\nقیمت فعلی: {money(base_price)}\n"
            f"سریال‌های خودکار: {auto_count} | سریال‌های با قیمت دستی: {manual_count}\n\n"
            "قیمت جدید هر قسمت را به تومان و فقط به‌صورت عدد مثبت وارد کنید. "
            "قبل از اعمال، فهرست قیمت‌های پیشنهادی نمایش داده می‌شود و تأیید نهایی لازم است.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if action.startswith("series_auto_price_"):
        if not is_admin(uid):
            return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.answer("شناسه سریال نامعتبر است.", show_alert=True)
            return
        row = next((item for item in series_pricing_rows(auto_only=False) if int(item["id"]) == series_id), None)
        if not row:
            await q.answer("سریال پیدا نشد.", show_alert=True)
            return
        episode_count = series_pricing_count(row)
        if episode_count < 1:
            await q.answer("تعداد قسمت معتبر ثبت نشده است؛ قیمت دستی لغو نشد.", show_alert=True)
            return
        base_price = get_series_episode_base_price()
        new_price = episode_count * base_price
        db.execute("UPDATE products SET price=?,price_mode='auto' WHERE id=? AND category='series' AND deleted_at IS NULL",
                   (new_price, series_id))
        log_admin(uid, "series_manual_price_reset", f"series_id={series_id}; price={new_price}; episode_count={episode_count}; base={base_price}")
        await q.message.reply_text(
            f"✅ قیمت دستی سریال «{row['name']}» لغو شد.\n"
            f"مبنای محاسبه: {episode_count} قسمت × {money(base_price)} = {money(new_price)} تومان.",
            reply_markup=persistent_admin_keyboard("admin"),
        )
        return

    if action == "series_episode_base_price_confirm":
        if not is_admin(uid):
            return
        value = context.user_data.get("pending_series_episode_base_price")
        if not value or int(value) <= 0:
            await q.answer("پیش‌نمایش قیمت معتبر یا فعال نیست.", show_alert=True)
            return
        try:
            db.execute("BEGIN IMMEDIATE")
            rows = series_pricing_rows(auto_only=True)
            changed = 0
            skipped = 0
            for row in rows:
                episode_count = series_pricing_count(row)
                if episode_count < 1:
                    skipped += 1
                    continue
                new_price = episode_count * int(value)
                cursor = db.execute(
                    "UPDATE products SET price=? WHERE id=? AND category='series' "
                    "AND deleted_at IS NULL AND price_mode='auto'",
                    (new_price, int(row["id"])),
                )
                changed += max(0, int(cursor.rowcount or 0))
            db.execute(
                "INSERT INTO settings(key,value) VALUES('series_episode_base_price',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(int(value)),),
            )
            db.execute(
                "INSERT INTO admin_logs(admin_id,action,details,created) VALUES(?,?,?,?)",
                (int(uid), "series_episode_base_price_change",
                 f"base_price={int(value)}; updated_series={changed}; skipped_without_count={skipped}", stamp()),
            )
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Series episode base-price update failed")
            await q.answer("تغییر قیمت پایه انجام نشد؛ قیمت‌های قبلی حفظ شدند.", show_alert=True)
            return
        context.user_data.pop("pending_series_episode_base_price", None)
        context.user_data.pop("admin_state", None)
        await q.message.reply_text(
            f"✅ قیمت پایه هر قسمت به {money(value)} تغییر کرد.\n"
            f"قیمت {changed} سریال خودکار به‌روزرسانی شد؛ {skipped} سریال به‌دلیل نامشخص بودن تعداد قسمت تغییر نکرد.\n"
            "قیمت‌های دستی، سفارش‌های قبلی و رسیدها بدون تغییر ماندند.",
            reply_markup=persistent_admin_keyboard("admin"),
        )
        return

    if action == "series_episode_base_price_cancel":
        if not is_admin(uid):
            return
        context.user_data.pop("pending_series_episode_base_price", None)
        context.user_data.pop("admin_state", None)
        await q.message.reply_text("تغییر قیمت پایه لغو شد؛ هیچ قیمتی تغییر نکرد.",
                                   reply_markup=persistent_admin_keyboard("admin"))
        return

    if action == "product_prices":
        if not is_admin(uid): return
        rows = db.execute(
            "SELECT id,name,price FROM products "
            "WHERE category='series' AND active=1 AND deleted_at IS NULL "
            "ORDER BY id DESC LIMIT 100"
        ).fetchall()
        if not rows:
            await q.message.reply_text(
                "هنوز سریال فعالی برای قیمت‌گذاری ثبت نشده است.",
                reply_markup=persistent_back_only_keyboard(),
            )
            return
        price_buttons = [
            InlineKeyboardButton(
                f"{row['name']} | {money(row['price'])}",
                callback_data=f"seriesprice_{row['id']}"
            )
            for row in rows
        ]
        buttons = [price_buttons[i:i + 2] for i in range(0, len(price_buttons), 2)]
        buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="back")])
        await q.message.reply_text(
            "💰 مدیریت قیمت سریال‌ها\n\nنام سریال موردنظر را انتخاب کنید؛ سپس قیمت همان سریال را وارد خواهید کرد.",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if action.startswith("seriesprice_"):
        if not is_admin(uid): return
        try:
            series_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه سریال نامعتبر است.")
            return
        series = db.execute(
            "SELECT id,name,price FROM products "
            "WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (series_id,),
        ).fetchone()
        if not series:
            await q.message.reply_text("این سریال فعال پیدا نشد؛ فهرست قیمت‌ها را دوباره باز کنید.")
            return
        context.user_data["selected_series_price_id"] = series_id
        context.user_data["selected_series_price_name"] = series["name"]
        context.user_data["admin_state"] = "single_series_price_value"
        await q.message.reply_text(
            f"📺 سریال انتخاب‌شده: {series['name']}\n"
            f"قیمت فعلی: {money(series['price'])}\n\n"
            "قیمت جدید همین سریال را به تومان و فقط با عدد مثبت بفرستید. قیمت سریال‌های دیگر تغییر نمی‌کند.\nبرای لغو قیمت دستی و بازگشت به قیمت پایه، دکمه زیر را بزنید.",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("↩️ بازگشت به قیمت پایه", callback_data=f"series_auto_price_{series_id}")]
            ]),
        )
        return

    if action.startswith("bulkprice_"):
        if not is_admin(uid): return
        cat=action.split('_',1)[1]
        if cat != "series":
            await q.message.reply_text("مدیریت قیمت فقط برای سریال‌ها فعال است.")
            return
        context.user_data['admin_state']='bulk_price_value'; context.user_data['bulk_category']=cat
        await q.message.reply_text("قیمت جدید را به تومان و فقط عدد مثبت بفرستید. پیش از اعمال، تعداد موارد برای تأیید نمایش داده می‌شود. برای لغو، دکمه بازگشت را بزنید.",
                                   reply_markup=persistent_back_only_keyboard())
        return

    if action.startswith("pickprice_"):
        if not is_admin(uid): return
        cat=action.split('_',1)[1]
        if cat != "series":
            await q.message.reply_text("مدیریت قیمت فقط برای سریال‌ها فعال است.")
            return
        if cat=='episode':
            await q.message.reply_text("قسمت‌ها قیمت جداگانه ندارند؛ فقط قیمت کل سریال را از بخش مدیریت قیمت سریال‌ها تغییر دهید.")
            return
        rows=db.execute("SELECT id,name,price FROM products WHERE category=? AND active=1 ORDER BY id DESC LIMIT 50",(cat,)).fetchall()
        buttons=[[InlineKeyboardButton(f"{r['name']} | {money(r['price'])}",callback_data=f"selectprice_{cat}_{r['id']}")] for r in rows]
        if not rows: await q.message.reply_text("موردی پیدا نشد."); return
        context.user_data['price_selection']=[]; context.user_data['price_category']=cat
        buttons.append([InlineKeyboardButton("اتمام انتخاب و تعیین قیمت",callback_data="finish_price_selection")])
        await q.message.reply_text("موارد را یکی‌یکی انتخاب کنید؛ سپس اتمام انتخاب را بزنید.",reply_markup=InlineKeyboardMarkup(buttons)); return

    if action.startswith("selectprice_"):
        if not is_admin(uid): return
        _,cat,pid=action.split('_'); selected=context.user_data.setdefault('price_selection',[])
        pid=int(pid)
        if pid not in selected: selected.append(pid)
        await q.answer(f"انتخاب شد؛ {len(selected)} مورد",show_alert=False); return

    if action == "finish_price_selection":
        if not is_admin(uid): return
        selected=context.user_data.get('price_selection',[])
        if not selected: await q.message.reply_text("هیچ موردی انتخاب نشده است."); return
        context.user_data['admin_state']='selected_price_value'
        await q.message.reply_text(f"تعداد موارد انتخاب‌شده: {len(selected)}. قیمت جدید را به تومان بفرستید. برای لغو، بازگشت را بزنید.",
                                   reply_markup=persistent_back_only_keyboard()); return

    if action.startswith("manualsub"):
        if not is_admin(uid): return
        context.user_data['admin_state']='manual_user_id'
        await q.message.reply_text("شناسه عددی تلگرام مشتری را بفرستید. برای لغو و بازگشت به منوی مشتریان، دکمه بازگشت پایین را بزنید.",
                                   reply_markup=persistent_back_only_keyboard())
        return

    if action.startswith(("sub_suspend_", "sub_resume_")):
        if not is_admin(uid):
            return
        try:
            target_user_id = int(action.rsplit("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه کاربر نامعتبر است.")
            return
        sub = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (target_user_id,)).fetchone()
        if not sub:
            await q.message.reply_text("اشتراک این کاربر پیدا نشد.")
            return
        if action.startswith("sub_suspend_"):
            if not subscription_is_valid(target_user_id, now()):
                await q.message.reply_text("این اشتراک فعال و قابل تعلیق نیست.")
                return
            db.execute("UPDATE subscriptions SET status='suspended' WHERE user_id=?", (target_user_id,))
            db.commit()
            channel_removed = False
            if CHANNEL_ID:
                try:
                    await context.bot.ban_chat_member(CHANNEL_ID, target_user_id)
                    await context.bot.unban_chat_member(CHANNEL_ID, target_user_id, only_if_banned=True)
                    channel_removed = True
                except Exception:
                    log.exception("Could not remove suspended VIP user %s from channel", target_user_id)
            log_admin(uid, "manual_vip_suspend", f"user={target_user_id}; channel_removed={channel_removed}")
            try:
                await context.bot.send_message(target_user_id, "⛔ دسترسی VIP شما به دستور مدیر موقتاً تعلیق شد. در زمان تعلیق، محتوای VIP ارسال یا قابل دریافت نیست.")
            except Exception:
                pass
            state = "عضویت کانال نیز حذف شد." if channel_removed else "دسترسی داخل ربات قطع شد؛ حذف از کانال انجام نشد یا کانال تنظیم نشده است."
            await q.message.reply_text(f"✅ اشتراک کاربر {target_user_id} تعلیق شد. {state}")
            return

        if sub["status"] != "suspended":
            await q.message.reply_text("وضعیت این اشتراک تعلیق‌شده نیست.")
            return
        if (parse_date(sub["end_date"]) <= now()
                or current_vip_period(target_user_id, now()) is None):
            await q.message.reply_text("در حال حاضر دوره معتبر VIP برای این کاربر وجود ندارد؛ ابتدا اشتراک را تمدید کنید.")
            return
        db.execute("UPDATE subscriptions SET status='active' WHERE user_id=?", (target_user_id,))
        db.commit()
        log_admin(uid, "manual_vip_resume", f"user={target_user_id}")
        invite_text = ""
        if CHANNEL_ID:
            try:
                invite = await context.bot.create_chat_invite_link(
                    chat_id=CHANNEL_ID, member_limit=1, expire_date=now() + timedelta(days=1)
                )
                invite_text = f"\nلینک ورود یک‌بارمصرف کانال: {invite.invite_link}"
            except Exception:
                log.exception("Could not create VIP invite on resume user=%s", target_user_id)
                invite_text = "\n(ساخت لینک کانال ناموفق بود؛ دسترسی محتوایی ربات فعال است.)"
        try:
            await context.bot.send_message(target_user_id, f"✅ دسترسی VIP شما دوباره فعال شد.{invite_text}")
        except Exception:
            pass
        # Reconcile the catalog so content published during suspension is delivered.
        await deliver_catalog_to_vip(context, target_user_id)
        await q.message.reply_text(f"✅ اشتراک کاربر {target_user_id} دوباره فعال شد و محتوای واجد شرایط بررسی شد.{invite_text}")
        return

    if action == "customer_lookup":
        if not is_admin(uid):
            return
        context.user_data["admin_state"] = "customer_lookup"
        context.user_data["bottom_menu"] = "admin"
        await q.message.reply_text(
            clean_user_message_text(
                "جست‌وجو و پرونده مشتری\n\n"
                "شناسه عددی کاربر، نام کاربری (با یا بدون @) یا شماره سفارش را وارد کنید.\n"
                "برای جست‌وجوی شماره سفارش، آن را به شکل order:12 بنویسید.\n"
                "این بخش فقط گزارش می‌دهد و هیچ سفارش یا دسترسی‌ای را تغییر نمی‌دهد."
            )
        )
        return

    if action == "vip_migration_review":
        if not is_admin(uid):
            return
        rows = db.execute(
            """SELECT mr.user_id, mr.reason, mr.detected_at, mr.blocks_access,
                      s.status, u.username
               FROM vip_migration_review mr
               LEFT JOIN subscriptions s ON s.user_id=mr.user_id
               LEFT JOIN users u ON u.id=mr.user_id
               WHERE mr.resolved_at IS NULL
               ORDER BY mr.blocks_access DESC, mr.detected_at DESC LIMIT 100"""
        ).fetchall()
        if not rows:
            await q.message.reply_text(
                "مورد حل‌نشده‌ای برای بررسی اشتراک‌های قدیمی وجود ندارد.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
                    InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
                    InlineKeyboardButton("🔙 بازگشت", callback_data="back")
                ]])
            )
            return
        lines = ["🧩 پرونده‌های نیازمند بررسی سوابق VIP:", "",
                 "این صفحه فقط گزارش‌خوانی است و هیچ دسترسی یا سهمیه‌ای را تغییر نمی‌دهد."]
        buttons = []
        for row in rows:
            target_uid = int(row["user_id"])
            username = ("@" + row["username"]) if row["username"] else "بدون نام کاربری"
            block_text = "مسدودکننده" if int(row["blocks_access"] or 0) else "غیرمسدودکننده"
            lines.append(f"کاربر {target_uid} | {username} | {row['reason']} | {block_text}")
            buttons.append([InlineKeyboardButton(
                f"جزئیات کاربر {target_uid}", callback_data=f"vip_migration_review_user_{target_uid}"
            )])
        buttons.append([
            InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
            InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
            InlineKeyboardButton("🔙 بازگشت", callback_data="back")
        ])
        await q.message.reply_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action.startswith("vip_migration_review_user_"):
        if not is_admin(uid):
            return
        try:
            target_uid = int(action.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            await q.message.reply_text("شناسه کاربر نامعتبر است.")
            return
        review = db.execute(
            """SELECT mr.*, s.status AS subscription_status, s.start_date, s.end_date,
                      u.username
               FROM vip_migration_review mr
               LEFT JOIN subscriptions s ON s.user_id=mr.user_id
               LEFT JOIN users u ON u.id=mr.user_id
               WHERE mr.user_id=? AND mr.resolved_at IS NULL""",
            (target_uid,)
        ).fetchone()
        if not review:
            await q.message.reply_text("این پرونده وجود ندارد یا قبلاً تعیین‌تکلیف شده است.")
            return
        username = ("@" + review["username"]) if review["username"] else "بدون نام کاربری"
        lines = [
            f"پرونده بررسی VIP کاربر {target_uid}",
            f"نام کاربری: {username}",
            f"علت: {review['reason']}",
            f"مسدودسازی دسترسی: {'بله' if int(review['blocks_access'] or 0) else 'خیر'}",
            f"وضعیت اشتراک: {review['subscription_status'] or 'ثبت نشده'}",
            f"شروع ثبت‌شده: {format_jalali_datetime(review['start_date']) if review['start_date'] else 'ثبت نشده'}",
            f"پایان ثبت‌شده: {format_jalali_datetime(review['end_date']) if review['end_date'] else 'ثبت نشده'}",
            f"زمان شناسایی: {format_jalali_datetime(review['detected_at'])}",
            "", "سفارش‌های VIP:"
        ]
        orders = db.execute(
            "SELECT id,product_id,amount,status,created FROM orders WHERE user_id=? AND product_id<0 ORDER BY id DESC LIMIT 20",
            (target_uid,)
        ).fetchall()
        if orders:
            for item in orders:
                lines.append(f"سفارش {item['id']} | {abs(int(item['product_id']))} ماه | {money(item['amount'])} | {item['status']} | {format_jalali_datetime(item['created'])}")
        else:
            lines.append("سفارش VIP ثبت‌شده‌ای پیدا نشد.")
        lines.extend(["", "سوابق تمدید دستی:"])
        manual = db.execute(
            "SELECT details,created FROM admin_logs WHERE action='manual_vip_grant' AND details LIKE ? ORDER BY id DESC LIMIT 20",
            (f"user={target_uid},%",)
        ).fetchall()
        lines.extend([f"{format_jalali_datetime(x['created'])} | {x['details']}" for x in manual] or ["سابقه تمدید دستی پیدا نشد."])
        lines.extend(["", "دوره‌های ثبت‌شده:"])
        periods = db.execute(
            "SELECT id,start_date,end_date,quota_total,source,order_id FROM vip_subscription_periods WHERE user_id=? ORDER BY start_date,id",
            (target_uid,)
        ).fetchall()
        if periods:
            for item in periods:
                lines.append(f"دوره {item['id']} | {format_jalali_datetime(item['start_date'])} تا {format_jalali_datetime(item['end_date'])} | سهمیه {item['quota_total']} | منبع {item['source']} | سفارش {item['order_id'] or 'ندارد'}")
        else:
            lines.append("دوره‌ای در دفتر VIP ثبت نشده است.")
        lines.extend(["", "انتخاب‌های قطعی:"])
        selections = db.execute(
            """SELECT v.series_id,v.period_id,v.selected_at,p.name
               FROM vip_series_selections v LEFT JOIN products p ON p.id=v.series_id
               WHERE v.user_id=? ORDER BY v.selected_at LIMIT 100""",
            (target_uid,)
        ).fetchall()
        if selections:
            for item in selections:
                lines.append(f"{item['name'] or 'سریال حذف‌شده'} (#{item['series_id']}) | دوره {item['period_id']} | {format_jalali_datetime(item['selected_at'])}")
        else:
            lines.append("انتخاب قدیمی ثبت‌شده‌ای پیدا نشد.")
        lines.extend(["", "سوابق شروع/تحویل سریال:"])
        progress = db.execute(
            """SELECT v.series_id,v.period_id,v.started_at,v.last_episode_id,p.name
               FROM vip_series_period_progress v LEFT JOIN products p ON p.id=v.series_id
               WHERE v.user_id=? ORDER BY v.started_at LIMIT 100""",
            (target_uid,)
        ).fetchall()
        if progress:
            for item in progress:
                lines.append(f"{item['name'] or 'سریال حذف‌شده'} (#{item['series_id']}) | دوره {item['period_id']} | شروع {format_jalali_datetime(item['started_at'])} | آخرین قسمت {item['last_episode_id'] or 'ثبت نشده'}")
        else:
            lines.append("سابقه شروع/تحویل دوره‌ای پیدا نشد.")
        lines.extend(["", "این صفحه فقط برای تطبیق مدارک است؛ هنوز هیچ دوره، سهمیه یا دسترسی تغییر نکرده است."])
        report = "\n".join(lines)
        for offset in range(0, len(report), 3500):
            await q.message.reply_text(report[offset:offset + 3500])
        can_resolve = (review["reason"] == "ambiguous_legacy_subscription_history"
                       and int(review["blocks_access"] or 0) == 1
                       and review["subscription_status"] == "active")
        detail_buttons = [
            [InlineKeyboardButton("بازگشت به فهرست بررسی", callback_data="vip_migration_review")],
            [InlineKeyboardButton("پنل مدیریت", callback_data="admin")]
        ]
        if can_resolve:
            detail_buttons.insert(0, [InlineKeyboardButton(
                "🛠 آغاز اصلاح با پیش‌نمایش", callback_data=f"vip_migration_resolve_{target_uid}"
            )])
        await q.message.reply_text(
            "برای پرونده‌های واجد شرایط، ابتدا تاریخ‌ها و مدارک را وارد و پیش‌نمایش را بررسی کنید؛ هیچ تغییری بدون تأیید نهایی ثبت نمی‌شود.",
            reply_markup=InlineKeyboardMarkup(detail_buttons)
        )
        return

    if action.startswith("vip_migration_resolve_"):
        if not is_admin(uid):
            return
        try:
            target_uid = int(action.rsplit("_", 1)[1])
        except (ValueError, IndexError):
            return
        review = db.execute(
            "SELECT reason,blocks_access,resolved_at FROM vip_migration_review WHERE user_id=?",
            (target_uid,)
        ).fetchone()
        sub = db.execute("SELECT status FROM subscriptions WHERE user_id=?", (target_uid,)).fetchone()
        if (not review or review["resolved_at"] or review["reason"] != "ambiguous_legacy_subscription_history"
                or not int(review["blocks_access"] or 0) or not sub or sub["status"] != "active"):
            await q.message.reply_text("این پرونده شرایط آغاز اصلاح را ندارد یا قبلاً تعیین‌تکلیف شده است.")
            return
        context.user_data["vip_migration_form"] = {"user_id": target_uid}
        context.user_data["admin_state"] = "vip_migration_start"
        await q.message.reply_text(
            "تاریخ شروع دوره را به شمسی وارد کنید (مثلاً ۱۴۰۵/۰۹/۰۱). تاریخ باید با سوابق اشتراک تطبیق داشته باشد.",
            reply_markup=persistent_back_only_keyboard()
        )
        return

    if action.startswith("vip_migration_confirm_"):
        if not is_admin(uid):
            return
        target_uid = None
        try:
            target_uid = int(action.rsplit("_", 1)[1])
            form = context.user_data.get("vip_migration_form") or {}
            if int(form.get("user_id") or 0) != target_uid or not form.get("note"):
                raise ValueError("اطلاعات پیش‌نمایش منقضی شده است؛ دوباره از پرونده شروع کنید.")
            preview = preview_vip_migration_review(
                db, target_uid, form["start"], form["end"], form["months"]
            )
            if sorted(preview["selection_ids"]) != sorted(form.get("preview_selection_ids") or []):
                raise ValueError("سوابق انتخاب سریال پس از پیش‌نمایش تغییر کرده است؛ دوباره فرم را تکمیل کنید.")
            if preview["selection_snapshot"] != form.get("preview_selection_snapshot"):
                raise ValueError("جزئیات انتخاب سریال پس از پیش‌نمایش تغییر کرده است؛ دوباره فرم را تکمیل کنید.")
            result = resolve_vip_migration_review(
                db, target_uid, uid, form["start"], form["end"], form["months"], form["note"],
                expected_selection_ids=form["preview_selection_ids"],
                expected_selection_snapshot=form["preview_selection_snapshot"]
            )
            context.user_data.pop("vip_migration_form", None)
            context.user_data.pop("admin_state", None)
            await q.message.reply_text(
                f"✅ پرونده تعیین‌تکلیف شد. شناسه دوره: {result['period_id']} | "
                f"انتخاب‌های منتقل‌شده: {result['mapped']} | سهمیه کل: {preview['quota']}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("بازگشت به فهرست بررسی", callback_data="vip_migration_review")],
                    [InlineKeyboardButton("پنل مدیریت", callback_data="admin")]
                ])
            )
        except Exception as exc:
            recovery_buttons = [
                [InlineKeyboardButton("بازگشت به فهرست بررسی", callback_data="vip_migration_review")],
                [InlineKeyboardButton("پنل مدیریت", callback_data="admin")]
            ]
            if target_uid is not None:
                recovery_buttons.insert(
                    0, [InlineKeyboardButton("بازگشت به پرونده", callback_data=f"vip_migration_review_user_{target_uid}")]
                )
            await q.message.reply_text(
                f"اصلاح انجام نشد: {exc}",
                reply_markup=InlineKeyboardMarkup(recovery_buttons)
            )
        return

    if action == "vip_migration_cancel":
        if not is_admin(uid):
            return
        context.user_data.pop("vip_migration_form", None)
        context.user_data.pop("admin_state", None)
        await q.message.reply_text("فرآیند اصلاح لغو شد؛ هیچ تغییری در سوابق ایجاد نشد.",
                                   reply_markup=InlineKeyboardMarkup([
                                       [InlineKeyboardButton("بازگشت به فهرست بررسی", callback_data="vip_migration_review")],
                                       [InlineKeyboardButton("پنل مدیریت", callback_data="admin")]
                                   ]))
        return

        await q.message.reply_text(
            "پس از تطبیق مدارک، اصلاح باید جداگانه و با ثبت دلیل انجام شود.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("بازگشت به فهرست بررسی", callback_data="vip_migration_review")],
                [InlineKeyboardButton("پنل مدیریت", callback_data="admin")]
            ])
        )
        return

    if action == "manage_subscriptions":
        if not is_admin(uid):
            return
        rows = db.execute(
            """SELECT s.user_id, s.start_date, s.end_date, s.status, u.username
               FROM subscriptions s
               LEFT JOIN users u ON u.id=s.user_id
               ORDER BY s.end_date DESC LIMIT 30"""
        ).fetchall()
        if not rows:
            await q.edit_message_text(text="هنوز اشتراک VIP ثبت نشده است.")
            return
        lines = ["👑 مدیریت اشتراک‌های VIP (۳۰ مورد آخر):"]
        current = now()
        control_buttons = []
        for sub in rows:
            start_dt = parse_date(sub["start_date"])
            end_dt = parse_date(sub["end_date"])
            active_period = current_vip_period(sub["user_id"], current)
            display_start = parse_date(active_period["start_date"]) if active_period else start_dt
            display_end = parse_date(active_period["end_date"]) if active_period else end_dt
            active = sub["status"] == "active" and subscription_is_valid(sub["user_id"], current)
            suspended = sub["status"] == "suspended" and display_end > current
            status = "فعال" if active else ("تعلیق‌شده" if suspended else "منقضی/وقفه")
            if active:
                control_buttons.append([InlineKeyboardButton(f"⏸ تعلیق {sub['user_id']}", callback_data=f"sub_suspend_{sub['user_id']}")])
            elif suspended:
                control_buttons.append([InlineKeyboardButton(f"▶️ فعال‌سازی مجدد {sub['user_id']}", callback_data=f"sub_resume_{sub['user_id']}")])
            username = f"@{sub['username']}" if sub["username"] else "بدون نام کاربری"
            start_text = format_jalali_date(display_start)
            end_text = format_jalali_date(display_end)
            total_days = max(0, (display_end.date() - display_start.date()).days)
            lines.append(
                f"\nکاربر: {sub['user_id']} ({username}) | {status}\n"
                f"شروع: {start_text} | پایان: {end_text} | فاصله: {total_days} روز"
            )
            order_rows = db.execute(
                "SELECT id, amount, status, created, product_id FROM orders "
                "WHERE user_id=? AND product_id<0 ORDER BY id DESC LIMIT 5",
                (sub["user_id"],)
            ).fetchall()
            if order_rows:
                lines.append("سفارش‌های اشتراک:")
                for order_row in order_rows:
                    months = abs(int(order_row["product_id"]))
                    created_text = format_jalali_date(order_row["created"])
                    lines.append(
                        f"  سفارش {order_row['id']}: {months} ماه | "
                        f"{money(order_row['amount'])} | {order_row['status']} | {created_text}"
                    )
            manual_rows = db.execute(
                "SELECT details, created FROM admin_logs "
                "WHERE action='manual_vip_grant' AND details LIKE ? ORDER BY id DESC LIMIT 3",
                (f"user={sub['user_id']},%",)
            ).fetchall()
            if manual_rows:
                lines.append("تمدید/ثبت دستی:")
                for log_row in manual_rows:
                    log_date = format_jalali_date(log_row["created"])
                    details_text = str(log_row["details"] or "")
                    end_match = re.search(r"(?:^|[,; ])end=([^,; ]+)", details_text)
                    if end_match:
                        try:
                            jalali_end = format_jalali_datetime(end_match.group(1))
                            details_text = (details_text[:end_match.start(1)] + jalali_end
                                            + details_text[end_match.end(1):])
                        except (TypeError, ValueError):
                            pass
                    lines.append(f"  {log_date} | {details_text}")
            delivery_rows = db.execute("""SELECT p.name,d.status,d.sent_at,d.resend_count
                FROM vip_deliveries d JOIN products p ON p.id=d.product_id
                WHERE d.user_id=? ORDER BY COALESCE(d.sent_at,d.created_at) DESC LIMIT 20""",
                (sub["user_id"],)).fetchall()
            if delivery_rows:
                lines.append("محتوای VIP ارسال‌شده/ثبت‌شده:")
                for delivery_row in delivery_rows:
                    delivery_date = format_jalali_date(delivery_row["sent_at"]) if delivery_row["sent_at"] else "ارسال نشده"
                    lines.append(f"  {delivery_row['name']} | {delivery_row['status']} | {delivery_date} | تکرار: {delivery_row['resend_count']}")
        report = "\n".join(lines)
        report_chunks = []
        chunk = ""
        for report_line in report.splitlines():
            candidate = f"{chunk}\n{report_line}" if chunk else report_line
            if len(candidate) > 3500 and chunk:
                report_chunks.append(chunk)
                chunk = report_line
            else:
                chunk = candidate
        if chunk:
            report_chunks.append(chunk)
        # Keep earlier report sections as separate messages only when needed;
        # render the final section and its controls in the existing menu message.
        for report_chunk in report_chunks[:-1]:
            await q.message.reply_text(report_chunk)
        final_markup = TelegramInlineKeyboardMarkup(control_buttons) if control_buttons else None
        await q.edit_message_text(text=report_chunks[-1], reply_markup=final_markup)
        return

    if action == "receipt_archive":
        if not is_admin(uid): return
        context.user_data['bottom_menu'] = 'admin'
        context.user_data.pop('receipt_filters', None)
        context.user_data['receipt_archive_page'] = 0
        await render_receipt_archive(raw_q.message, context, edit=True)
        return

    if action.startswith('receipt_page_'):
        if not is_admin(uid): return
        try:
            context.user_data['receipt_archive_page'] = max(0, int(action.rsplit('_', 1)[1]))
        except (ValueError, IndexError):
            context.user_data['receipt_archive_page'] = 0
        await render_receipt_archive(raw_q.message, context, edit=True)
        return

    if action.startswith('receipt_filter_'):
        if not is_admin(uid): return
        mode = action[len('receipt_filter_'):]
        if mode == 'clear':
            context.user_data.pop('receipt_filters', None)
            context.user_data['receipt_archive_page'] = 0
            await render_receipt_archive(raw_q.message, context, edit=True); return
        prompts = {
            'customer': ('receipt_customer', 'شناسه عددی مشتری یا نام کاربری (با یا بدون @) را بفرستید.'),
            'dates': ('receipt_dates', 'بازه را به شکل تاریخ شروع تا پایان بفرستید. نمونه شمسی: ۱۴۰۵/۰۹/۰۱ تا ۱۴۰۵/۰۹/۳۰  (سال/ماه/روز).'),
            'amount': ('receipt_amount', 'مبلغ دقیق را به تومان و فقط به‌صورت عدد بفرستید.'),
            'status': ('receipt_status', 'وضعیت را با یکی از این واژه‌ها بفرستید: در انتظار، تأییدشده، ردشده.'),
        }
        if mode in prompts:
            state, prompt = prompts[mode]
            context.user_data['admin_state'] = state
            await raw_q.message.reply_text(prompt, reply_markup=persistent_back_only_keyboard())
            return

    # Match the initial delete request only; confirmation callbacks have their own handler below.
    if action.startswith('receipt_delete_') and not action.startswith('receipt_delete_confirm_'):
        if not is_admin(uid):
            await raw_q.message.reply_text("فقط مدیر مجاز است.")
            return
        try:
            oid = int(action.rsplit('_', 1)[1])
        except (ValueError, IndexError):
            await raw_q.message.reply_text("شناسه سفارش برای حذف نامعتبر است.")
            return
        row = db.execute("SELECT id,user_id,product_id,amount,status,created FROM orders WHERE id=?", (oid,)).fetchone()
        receipt_row = db.execute("SELECT order_id,user_id,amount,status,created FROM payment_receipts WHERE order_id=?", (oid,)).fetchone()
        if not row and not receipt_row:
            await raw_q.message.reply_text("این سفارش یا رسید قبلاً حذف شده است.")
            await render_receipt_archive(raw_q.message, context, edit=True)
            return
        source = row or receipt_row
        status_text = {'pending':'در انتظار','approved':'تأییدشده','rejected':'ردشده'}.get(source['status'], source['status'])
        confirmation_text = (
            f"⚠️ تأیید حذف سفارش و رسید شماره #{oid}\n\n"
            f"مشتری: {source['user_id']}\nمبلغ: {money(source['amount'])}\nوضعیت: {status_text}\n\n"
            "با تأیید، سفارش و رسید حذف می‌شوند. اگر سفارش تأییدشده باشد، مبلغ آن از گزارش فروش خارج می‌شود و دسترسی وابسته به همان خرید اصلاح خواهد شد. این عمل قابل بازگشت خودکار نیست."
        )
        # This must remain an INLINE keyboard: the local InlineKeyboardMarkup helper
        # converts callback buttons to a ReplyKeyboardMarkup, which Telegram cannot
        # attach to editMessageText. That mismatch made the delete button appear inert.
        confirmation_markup = TelegramInlineKeyboardMarkup([
            [InlineKeyboardButton("🗑 بله، سفارش و رسید حذف شوند", callback_data=f"receipt_delete_confirm_{oid}")],
            [InlineKeyboardButton("انصراف و بازگشت به آرشیو", callback_data="receipt_archive")]
        ])
        try:
            await raw_q.message.edit_text(confirmation_text, reply_markup=confirmation_markup)
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            log.exception("DVB-007 could not edit receipt deletion confirmation order_id=%s", oid)
            try:
                await raw_q.message.reply_text(confirmation_text, reply_markup=confirmation_markup)
            except Exception:
                log.exception("DVB-007 could not send fallback receipt deletion confirmation order_id=%s", oid)
                await raw_q.message.reply_text(
                    "نمایش پیام تأیید حذف ناموفق بود. لطفاً دوباره آرشیو رسیدها را باز کنید."
                )
        return

    if action.startswith('receipt_view_'):
        if not is_admin(uid): return
        try: oid=int(action.rsplit('_',1)[1])
        except ValueError: return
        row=db.execute('SELECT o.order_id AS id,o.user_id,o.product_id,o.amount,o.status,o.created,o.receipt_file_id,o.receipt_type,u.username FROM payment_receipts o LEFT JOIN users u ON u.id=o.user_id WHERE o.order_id=?',(oid,)).fetchone()
        if not row:
            await raw_q.message.reply_text('رسید این سفارش در دیتابیس موجود نیست.'); return
        who='@'+row['username'] if row['username'] else str(row['user_id'])
        status={'pending':'در انتظار بررسی','approved':'تأییدشده','rejected':'ردشده'}.get(row['status'],row['status'])
        order_kind = f"اشتراک VIP ({abs(int(row['product_id']))} ماه)" if int(row['product_id'] or 0) < 0 else "خرید تکی سریال"
        caption=f"🧾 رسید سفارش #{oid}\nمشتری: {who} | شناسه: {row['user_id']}\nنوع سفارش: {order_kind}\nمبلغ: {money(row['amount'])}\nتاریخ: {format_jalali_datetime(row['created'])}\nوضعیت: {status}"
        if row['receipt_type']=='document': await context.bot.send_document(chat_id=ADMIN_ID, document=row['receipt_file_id'], caption=caption, protect_content=False)
        else: await context.bot.send_photo(chat_id=ADMIN_ID, photo=row['receipt_file_id'], caption=caption, protect_content=False)
        return

    if action == "orders":
        if not is_admin(uid):
            return
        context.user_data["bottom_menu"] = "admin"
        await render_pending_orders(raw_q.message, offset=0, edit=True)
        return

    if action.startswith("orders_page_"):
        if not is_admin(uid):
            return
        try:
            offset = max(0, int(action.rsplit("_", 1)[1]))
        except ValueError:
            offset = 0
        await render_pending_orders(raw_q.message, offset=offset, edit=True)
        return

    if action.startswith("purge_order_confirm_"):
        if not is_admin(uid):
            return
        try:
            oid = int(action.rsplit("_", 1)[1])
        except ValueError:
            await raw_q.message.reply_text("شناسه درخواست نامعتبر است.")
            return
        order = db.execute("SELECT id,status FROM orders WHERE id=?", (oid,)).fetchone()
        if not order or order["status"] != "pending":
            await render_pending_orders(raw_q.message, offset=0, edit=True)
            return
        await raw_q.message.edit_text(
            f"آیا درخواست شماره {oid} به‌طور کامل از دیتابیس حذف شود؟ این عملیات قابل بازگشت نیست.",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("بله، حذف شود", callback_data=f"purge_order_yes_{oid}"),
                 InlineKeyboardButton("انصراف", callback_data="purge_order_no")]
            ])
        )
        return

    if action == "purge_order_no":
        if not is_admin(uid):
            return
        await render_pending_orders(raw_q.message, offset=0, edit=True)
        return

    if action.startswith("purge_order_yes_"):
        if not is_admin(uid):
            return
        try:
            oid = int(action.rsplit("_", 1)[1])
        except ValueError:
            await raw_q.message.reply_text("شناسه درخواست نامعتبر است.")
            return
        try:
            db.execute("SAVEPOINT purge_pending_order")
            exists = db.execute("SELECT id FROM orders WHERE id=? AND status='pending'", (oid,)).fetchone()
            if exists:
                db.execute("DELETE FROM payment_receipts WHERE order_id=?", (oid,))
                cur = db.execute("DELETE FROM orders WHERE id=? AND status='pending'", (oid,))
                if cur.rowcount:
                    db.execute("INSERT INTO admin_logs(admin_id,action,details,created) VALUES(?,?,?,?)",
                               (int(uid), "delete_pending_order", f"order={oid};linked_receipt_deleted=1", stamp()))
            else:
                cur = None
            db.execute("RELEASE SAVEPOINT purge_pending_order")
            db.commit()
        except Exception:
            db.execute("ROLLBACK TO SAVEPOINT purge_pending_order")
            db.execute("RELEASE SAVEPOINT purge_pending_order")
            db.rollback()
            raise
        await render_pending_orders(raw_q.message, offset=0, edit=True)
        return

    if action == "purge_all_orders_confirm":
        if not is_admin(uid):
            return
        cutoff = stamp(now() - timedelta(hours=24))
        eligible_where = ("status='pending' AND "
                          "(receipt_file_id IS NULL OR TRIM(receipt_file_id)='') "
                          "AND (receipt_type IS NULL OR TRIM(receipt_type)='') "
                          "AND NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.order_id=orders.id) "
                          "AND created<=?")
        total = db.execute(f"SELECT COUNT(*) FROM orders WHERE {eligible_where}", (cutoff,)).fetchone()[0]
        if not total:
            await raw_q.message.edit_text(
                "درخواست بدون رسیدِ منقضی‌شده‌ای برای حذف وجود ندارد.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به فهرست درخواست‌ها", callback_data="purge_all_orders_no")]
                ])
            )
            return
        await raw_q.message.edit_text(
            f"⚠️ تعداد {total} درخواست در انتظار، بدون رسید و با عمر حداقل ۲۴ ساعت حذف خواهد شد.\n"
            "✅ تمام درخواست‌های دارای رسید، حتی اگر هنوز تأیید نشده باشند، محفوظ می‌مانند.\n"
            "✅ درخواست‌های بدون رسید که هنوز ۲۴ ساعت از ثبتشان نگذشته نیز محفوظ می‌مانند.\n"
            "✅ سفارش‌ها و رسیدهای تأییدشده و بایگانی‌شده حذف نمی‌شوند.\n"
            "این عملیات قابل بازگشت نیست. آیا ادامه می‌دهید؟",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("بله، همه حذف شوند", callback_data="purge_all_orders_yes"),
                 InlineKeyboardButton("انصراف", callback_data="purge_all_orders_no")]
            ])
        )
        return

    if action == "purge_all_orders_no":
        if not is_admin(uid):
            return
        await render_pending_orders(raw_q.message, offset=0, edit=True)
        return

    if action == "purge_all_orders_yes":
        if not is_admin(uid):
            return
        cutoff = stamp(now() - timedelta(hours=24))
        try:
            db.execute("SAVEPOINT purge_old_pending_orders")
            ids = [int(row["id"]) for row in db.execute(
                "SELECT id FROM orders WHERE status='pending' "
                "AND (receipt_file_id IS NULL OR TRIM(receipt_file_id)='') "
                "AND (receipt_type IS NULL OR TRIM(receipt_type)='') "
                "AND NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.order_id=orders.id) AND created<=?",
                (cutoff,)
            ).fetchall()]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                db.execute(f"DELETE FROM payment_receipts WHERE order_id IN ({placeholders})", ids)
                cur = db.execute(
                    "DELETE FROM orders WHERE id IN (" + placeholders + ") AND status='pending' "
                    "AND (receipt_file_id IS NULL OR TRIM(receipt_file_id)='') "
                    "AND (receipt_type IS NULL OR TRIM(receipt_type)='') "
                    "AND NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.order_id=orders.id) AND created<=?",
                    (*ids, cutoff)
                )
            else:
                cur = None
            if cur and cur.rowcount:
                db.execute("INSERT INTO admin_logs(admin_id,action,details,created) VALUES(?,?,?,?)",
                           (int(uid), "delete_all_pending_orders", f"count={cur.rowcount};linked_receipts_deleted=1", stamp()))
            db.execute("RELEASE SAVEPOINT purge_old_pending_orders")
            db.commit()
        except Exception:
            db.execute("ROLLBACK TO SAVEPOINT purge_old_pending_orders")
            db.execute("RELEASE SAVEPOINT purge_old_pending_orders")
            db.rollback()
            raise
        await render_pending_orders(raw_q.message, offset=0, edit=True)
        return

    if action.startswith("customer_history_"):
        if not is_admin(uid):
            return
        try:
            _, _, target_text, offset_text = action.split("_", 3)
            target_uid = int(target_text)
            offset = max(0, int(offset_text))
        except (TypeError, ValueError):
            await q.answer("درخواست تاریخچه نامعتبر است.", show_alert=True)
            return
        await render_customer_history(q.message, target_uid, offset)
        return

    if action == "customers":
        if not is_admin(uid):
            return
        count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = len(current_vip_user_ids())
        context.user_data["bottom_menu"] = "admin"
        context.user_data["current_page"] = "admin_sec_reports"
        await q.message.reply_text(
            f"👥 گزارش مشتریان\nکل مشتریان: {count}\nاشتراک‌های فعال: {active}",
            reply_markup=persistent_admin_keyboard("admin")
        )
        return

    if action == "dashboard":
        if not is_admin(uid): return
        users=db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        products=db.execute("SELECT COUNT(*) FROM products WHERE active=1 AND category='series' AND deleted_at IS NULL").fetchone()[0]
        pending=db.execute("SELECT COUNT(*) FROM orders WHERE status='pending'").fetchone()[0]
        active=len(current_vip_user_ids())
        sales=db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0]
        context.user_data["bottom_menu"] = "admin"
        await q.message.reply_text(
            f"📈 داشبورد Diamond\nکاربران: {users}\nمحتوای فعال: {products}\n"
            f"سفارش‌های در انتظار: {pending}\nاشتراک‌های فعال: {active}\n"
            f"فروش تأییدشده: {money(sales)}",
            reply_markup=persistent_admin_keyboard("admin")
        )
        return

    if action == "reports":
        if not is_admin(uid):
            return
        today = now()
        month_start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        year_start = today.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        month_single = db.execute(
            "SELECT COUNT(*) n,COALESCE(SUM(amount),0) total FROM orders "
            "WHERE status='approved' AND product_id>0 AND created>=?", (month_start,)
        ).fetchone()
        month_vip = db.execute(
            "SELECT COUNT(*) n,COALESCE(SUM(amount),0) total FROM orders "
            "WHERE status='approved' AND product_id<0 AND created>=?", (month_start,)
        ).fetchone()
        year_single = db.execute(
            "SELECT COUNT(*) n,COALESCE(SUM(amount),0) total FROM orders "
            "WHERE status='approved' AND product_id>0 AND created>=?", (year_start,)
        ).fetchone()
        year_vip = db.execute(
            "SELECT COUNT(*) n,COALESCE(SUM(amount),0) total FROM orders "
            "WHERE status='approved' AND product_id<0 AND created>=?", (year_start,)
        ).fetchone()
        context.user_data["bottom_menu"] = "admin"
        await q.edit_message_text(
            "📊 گزارش فروش تفکیک‌شده\n"
            f"این ماه — خرید تکی سریال: {month_single['n']} سفارش | {money(month_single['total'])}\n"
            f"این ماه — اشتراک VIP: {month_vip['n']} سفارش | {money(month_vip['total'])}\n"
            f"امسال — خرید تکی سریال: {year_single['n']} سفارش | {money(year_single['total'])}\n"
            f"امسال — اشتراک VIP: {year_vip['n']} سفارش | {money(year_vip['total'])}",
            reply_markup=persistent_admin_keyboard("admin")
        )
        return

    if action in ("delivery_report_purchase", "delivery_report_vip"):
        if not is_admin(uid):
            return
        access_type = "purchase" if action == "delivery_report_purchase" else "vip"
        label = "خرید تکی سریال" if access_type == "purchase" else "اشتراک VIP"
        status_rows = db.execute(
            "SELECT status,COUNT(*) AS total FROM delivery_attempts "
            "WHERE access_type=? GROUP BY status ORDER BY status", (access_type,)
        ).fetchall()
        total_attempts = sum(int(row["total"] or 0) for row in status_rows)
        sent_attempts = sum(int(row["total"] or 0) for row in status_rows if row["status"] in ("sent", "confirmed"))
        failed_attempts = sum(int(row["total"] or 0) for row in status_rows if row["status"] == "failed")
        customer_count = int(db.execute(
            "SELECT COUNT(DISTINCT user_id) FROM delivery_attempts WHERE access_type=?", (access_type,)
        ).fetchone()[0])
        legacy_confirmed_count = int(db.execute(
            "SELECT COUNT(*) FROM delivery_acknowledgements a WHERE EXISTS ("
            "SELECT 1 FROM delivery_attempts d WHERE d.user_id=a.user_id "
            "AND d.product_id=a.product_id AND d.access_type=?)", (access_type,)
        ).fetchone()[0])
        round_confirmed_count = int(db.execute(
            "SELECT COUNT(*) FROM delivery_rounds WHERE access_type=? AND status='acknowledged'",
            (access_type,)
        ).fetchone()[0])
        confirmed_count = legacy_confirmed_count + round_confirmed_count
        delivery_status_labels = {"sent": "ارسال موفق", "confirmed": "ارسال تأییدشده", "failed": "ناموفق", "pending": "در انتظار", "sending": "در حال ارسال", "unknown": "نامشخص"}
        status_text = "\n".join(
            f"• {delivery_status_labels.get(row['status'], row['status'])}: {row['total']}"
            for row in status_rows
        ) or "• هنوز تلاشی ثبت نشده است."
        recent_rounds = db.execute(
            """SELECT r.id,r.user_id,r.series_id,r.status,r.expected_count,
                      r.sent_count,r.failed_count,s.name AS series_name,
                      u.username,
                      TRIM(COALESCE(u.first_name,'') || ' ' || COALESCE(u.last_name,'')) AS customer_name
               FROM delivery_rounds r
               LEFT JOIN products s ON s.id=r.series_id
               LEFT JOIN users u ON u.id=r.user_id
               WHERE r.access_type=?
               ORDER BY r.id DESC LIMIT 10""",
            (access_type,)
        ).fetchall()
        round_status_labels = {
            "sending": "در حال ارسال",
            "incomplete": "ناقص/نیازمند پیگیری",
            "awaiting_ack": "منتظر تأیید خریدار",
            "acknowledged": "دریافت کامل تأیید شد",
        }
        recent_round_text = "\n".join(
            f"• نوبت #{int(row['id'])} | {row['customer_name'] or 'بدون نام'} "
            f"(@{row['username'] or 'ندارد'}) | {row['series_name'] or 'سریال حذف‌شده'} | "
            f"{int(row['sent_count'] or 0)}/{int(row['expected_count'] or 0)} ارسال | "
            f"{round_status_labels.get(row['status'], row['status'])}"
            for row in recent_rounds
        ) or "• هنوز نوبت تحویلی ثبت نشده است."
        await q.edit_message_text(
            clean_user_message_text(
                f"گزارش تحویل — {label}\n"
                f"مجموع تلاش‌ها: {total_attempts}\nارسال موفق ثبت‌شده: {sent_attempts}\n"
                f"ناموفق: {failed_attempts}\nمشتریان دارای سابقه ارسال: {customer_count}\n"
                f"تأیید دریافت ثبت‌شده: {confirmed_count}\n\nوضعیت‌ها:\n{status_text}"
                f"\n\nآخرین نوبت‌های تحویل:\n{recent_round_text}"
            ),
            reply_markup=persistent_admin_keyboard("admin")
        )
        return

    if action == "catalog_report":
        if not is_admin(uid):
            return
        # Aggregate episode counts separately. This avoids duplicate series rows
        # and keeps the report compatible with databases upgraded from older builds.
        try:
            series_rows = db.execute(
                """SELECT s.id, s.name, s.price, s.price_mode, s.active,
                          COALESCE(s.planned_episode_count,0) AS planned_episode_count,
                          COALESCE(ep.episode_count, 0) AS episode_count
                   FROM products AS s
                   LEFT JOIN (
                       SELECT parent_id, COUNT(*) AS episode_count
                       FROM products
                       WHERE category='episode' AND active=1 AND deleted_at IS NULL
                         AND file_id IS NOT NULL AND TRIM(file_id)<>''
                       GROUP BY parent_id
                   ) AS ep ON ep.parent_id=s.id
                   WHERE s.category='series' AND s.deleted_at IS NULL
                   ORDER BY s.id DESC"""
            ).fetchall()
        except sqlite3.Error:
            log.exception("Failed to build series catalog report for admin %s", uid)
            await q.message.reply_text(
                "❌ هنگام ساخت گزارش سریال‌ها خطای پایگاه داده رخ داد. "
                "لطفاً گزارش خطاهای سرور را بررسی کنید.",
                reply_markup=persistent_admin_keyboard("admin")
            )
            return

        active_series = sum(1 for row in series_rows if int(row["active"] or 0) == 1)
        inactive_series = len(series_rows) - active_series
        total_episodes = sum(
            int(row["episode_count"] or 0) or int(row["planned_episode_count"] or 0)
            for row in series_rows
        )
        manual_series = sum(1 for row in series_rows if row["price_mode"] == "manual")
        context.user_data["bottom_menu"] = "admin"
        lines = [
            "📚 گزارش کامل سریال‌ها و قیمت‌ها",
            f"سریال: {len(series_rows)} عنوان | فعال: {active_series} | غیرفعال: {inactive_series}",
            f"مجموع قسمت‌های مبنای قیمت: {total_episodes} | قیمت دستی: {manual_series} عنوان",
            "",
            "عنوان سریال | تعداد قسمت مبنا | قیمت فعلی | وضعیت | شناسه",
            "────────────────────────────────",
        ]
        for row in series_rows:
            status = "فعال" if int(row["active"] or 0) == 1 else "غیرفعال"
            actual_count = int(row["episode_count"] or 0)
            planned_count = int(row["planned_episode_count"] or 0)
            count = actual_count or planned_count
            count_label = str(count) if actual_count else (f"{count} (برنامه‌ریزی‌شده)" if count else "نامشخص")
            name = " ".join(str(row["name"] or "بدون نام").split())
            manual_mark = " ☑ قیمت دستی" if row["price_mode"] == "manual" else ""
            lines.append(
                f"{name}{manual_mark} | {count_label} | "
                f"{money(row['price'] or 0)} | {status} | {row['id']}"
            )
        if not series_rows:
            lines.append("هنوز سریالی ثبت نشده است.")

        # Split only between rows and attach the admin keyboard to the last chunk.
        chunks = []
        current = ""
        for line in lines:
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > 3500 and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        for index, chunk in enumerate(chunks):
            await q.message.reply_text(
                chunk,
                reply_markup=(persistent_admin_keyboard("admin")
                              if index == len(chunks) - 1 else None)
            )
        return

    if action == "manage_products":
        if not is_admin(uid):
            return
        rows = db.execute(
            "SELECT id,name,price FROM products WHERE category='series' "
            "AND deleted_at IS NULL ORDER BY name COLLATE NOCASE LIMIT 100"
        ).fetchall()
        if not rows:
            await q.edit_message_text(
                "🎬 هنوز سریالی در آرشیو ثبت نشده است.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ افزودن سریال", callback_data="add_series")],
                    [InlineKeyboardButton("↩️ بازگشت به مدیریت سریال‌ها", callback_data="admin_sec_series")],
                ])
            )
            return
        series_buttons = [
            InlineKeyboardButton(f"📺 {str(p['name'])[:48]}", callback_data=f"archive_open_{int(p['id'])}")
            for p in rows
        ]
        buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]
        buttons.append([InlineKeyboardButton("➕ افزودن سریال", callback_data="add_series")])
        buttons.append([InlineKeyboardButton("↩️ بازگشت به مدیریت سریال‌ها", callback_data="admin_sec_series")])
        await q.edit_message_text(
            "🎬 فهرست سریال‌ها\nهمه سریال‌های ثبت‌شده در این فهرست قابل مدیریت‌اند. "
            "وضعیت انتشار را از صفحه همان سریال پیگیری کنید؛ غیرفعال‌سازی سریال وجود ندارد.",
            reply_markup=TelegramInlineKeyboardMarkup(buttons)
        )
        return

    if action == "manage_delete":
        if not is_admin(uid):
            return
        rows = db.execute("SELECT id,name,active FROM products WHERE category='series' AND deleted_at IS NULL ORDER BY id DESC LIMIT 100").fetchall()
        if not rows:
            await q.message.reply_text("سریالی برای مدیریت حذف وجود ندارد.", reply_markup=persistent_admin_keyboard("content"))
            return
        series_buttons = [
            InlineKeyboardButton("📺 " + str(r["name"])[:48], callback_data=f"delete_series_{int(r['id'])}")
            for r in rows
        ]
        buttons = [series_buttons[i:i + 2] for i in range(0, len(series_buttons), 2)]
        buttons.append([InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"), InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")])
        await q.edit_message_text("🗑 حذف محتوا\nابتدا سریال موردنظر را انتخاب کنید:", reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if action.startswith("delete_series_episodes_"):
        if not is_admin(uid): return
        try: series_id = int(action.rsplit("_", 1)[1])
        except ValueError: return
        series = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series: return
        episodes = db.execute("SELECT id,episode_number,name,active FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL ORDER BY CASE WHEN episode_number>0 THEN episode_number ELSE 999999 END,id", (series_id,)).fetchall()
        episode_buttons = [
            InlineKeyboardButton(
                f"🗑 قسمت {_episode_display_number(e):02d}" if _episode_display_number(e)
                else f"🗑 بدون شماره #{e['id']}",
                callback_data=f"delete_{int(e['id'])}"
            )
            for e in episodes
        ]
        buttons = [episode_buttons[i:i + 4] for i in range(0, len(episode_buttons), 4)]
        buttons.append([InlineKeyboardButton("🔙 بازگشت به سریال", callback_data=f"delete_series_{series_id}")])
        await q.edit_message_text(f"🗑 حذف قسمت از سریال «{series['name']}»\nقسمت موردنظر را انتخاب کنید:", reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if action.startswith("delete_series_"):
        if not is_admin(uid): return
        try: series_id = int(action.rsplit("_", 1)[1])
        except ValueError: return
        series = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND deleted_at IS NULL", (series_id,)).fetchone()
        if not series:
            await q.message.reply_text("سریال پیدا نشد یا قبلاً حذف شده است.")
            return
        episodes = db.execute("SELECT id,episode_number,name,active FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL ORDER BY CASE WHEN episode_number>0 THEN episode_number ELSE 999999 END,id", (series_id,)).fetchall()
        buttons = [
            [InlineKeyboardButton("🗑 حذف کامل سریال و همه قسمت‌ها", callback_data=f"delete_{series_id}")],
            [InlineKeyboardButton("📂 انتخاب قسمت برای حذف جداگانه", callback_data=f"delete_series_episodes_{series_id}")],
            [InlineKeyboardButton("🔙 بازگشت به انتخاب سریال", callback_data="manage_delete")],
        ]
        await q.edit_message_text(f"سریال: {series['name']}\nتعداد قسمت‌های ثبت‌شده: {len(episodes)}\n\nنوع حذف را انتخاب کنید:", reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if action.startswith("delete_"):
        if not is_admin(uid):
            return
        try:
            pid = int(action.split("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه محتوا معتبر نیست.")
            return
        product = db.execute("SELECT id,name,category,deleted_at FROM products WHERE id=?", (pid,)).fetchone()
        if not product or product["deleted_at"]:
            await q.message.reply_text("این محتوا پیدا نشد یا قبلاً حذف شده است.")
            return
        await q.edit_message_text(
            f"⚠️ حذف کامل «{product['name']}»؟\nدسترسی و فایل ثبت‌شده در ربات حذف می‌شود. سوابق مالی خریدها باقی می‌مانند.\nتوجه: تلگرام امکان پاک‌کردن قطعی نسخه‌های پردازش‌شده در زیرساخت خود را به ربات نمی‌دهد.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بله، حذف کامل", callback_data=f"confirmdelete_{pid}"),
                                                InlineKeyboardButton("لغو", callback_data="manage_delete")]])
        )
        return

    if action.startswith("confirmdelete_"):
        if not is_admin(uid):
            return
        try:
            pid = int(action.split("_", 1)[1])
        except ValueError:
            await q.message.reply_text("شناسه محتوا معتبر نیست.")
            return
        product = db.execute("SELECT id,name,category,deleted_at FROM products WHERE id=?", (pid,)).fetchone()
        if not product or product["deleted_at"]:
            await q.message.reply_text("این محتوا قبلاً حذف شده یا وجود ندارد.")
            return
        ids = [pid]
        if product["category"] == "series":
            ids.extend(r["id"] for r in db.execute("SELECT id FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL", (pid,)).fetchall())
        placeholders = ",".join("?" for _ in ids)
        deleted_stamp = stamp()
        db.execute(f"UPDATE products SET active=0,file_id=NULL,deleted_at=?,deleted_by=? WHERE id IN ({placeholders})", [deleted_stamp, uid, *ids])
        db.execute(f"DELETE FROM secure_access_links WHERE product_id IN ({placeholders})", ids)
        db.execute(f"UPDATE vip_deliveries SET status='skipped',error='محتوا توسط مدیر حذف شد' WHERE product_id IN ({placeholders})", ids)
        db.commit()
        # Best-effort removal of bot-sent copies; Telegram restricts message deletion by age and permissions.
        source_messages = db.execute(
            f"SELECT id,source_chat_id,source_message_id FROM products WHERE id IN ({placeholders}) AND source_chat_id IS NOT NULL AND source_message_id IS NOT NULL",
            ids
        ).fetchall()
        deleted_sources = 0
        for source_row in source_messages:
            try:
                await context.bot.delete_message(chat_id=source_row["source_chat_id"], message_id=source_row["source_message_id"])
                deleted_sources += 1
            except Exception as delete_exc:
                log.info("Could not remove source upload message product=%s: %s", source_row["id"], delete_exc)
        delivered = db.execute(
            f"SELECT id,user_id,message_id FROM content_delivery_messages WHERE product_id IN ({placeholders}) AND deleted_at IS NULL",
            ids
        ).fetchall()
        deleted_copies = 0
        for sent_row in delivered:
            try:
                await context.bot.delete_message(chat_id=sent_row["user_id"], message_id=sent_row["message_id"])
                db.execute("UPDATE content_delivery_messages SET deleted_at=?,delete_error=NULL WHERE id=?", (stamp(), sent_row["id"]))
                deleted_copies += 1
            except Exception as delete_exc:
                db.execute("UPDATE content_delivery_messages SET delete_error=? WHERE id=?", (str(delete_exc)[:300], sent_row["id"]))
        db.commit()
        log_admin(uid, "product_permanent_delete", f"product_id={pid}; affected={ids}; name={product['name']}; telegram_messages_deleted={deleted_copies}; source_messages_deleted={deleted_sources}")
        await q.edit_message_text(
            f"✅ «{product['name']}» از فهرست ربات حذف شد؛ شناسه فایل و لینک‌های دسترسی باطل شدند.\nتلاش برای حذف پیام‌های ارسالی ربات: {deleted_copies} مورد موفق؛ پیام‌های اولیه آپلود: {deleted_sources} مورد موفق.\nسوابق سفارش‌ها و مبالغ پرداختی برای حسابداری حفظ شدند.\nتوجه: تلگرام حذف پیام‌های قدیمی را محدود می‌کند و پاک‌سازی قطعی نسخه‌های دانلودشده یا ذخیره‌شده خارج از ربات ممکن نیست.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🗑 بازگشت به حذف محتوا", callback_data="manage_delete")],
                                                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"), InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")]])
        )
        return

    if action == "manage_inactive":
        if not is_admin(uid):
            return
        rows = db.execute("SELECT * FROM products WHERE active=0 AND category='series' AND deleted_at IS NULL ORDER BY id DESC LIMIT 50").fetchall()
        if not rows:
            await q.message.reply_text(
                "محتوای غیرفعالی برای فعال‌سازی وجود ندارد.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
                    InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
                    InlineKeyboardButton("🔙 بازگشت", callback_data="back")
                ]])
            )
            return
        for p in rows:
            buttons = [[InlineKeyboardButton("✅ فعال‌سازی", callback_data=f"activate_{p['id']}")]]
            buttons.append([
                InlineKeyboardButton("🏠 منوی اصلی", callback_data="home"),
                InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin"),
                InlineKeyboardButton("🔙 بازگشت", callback_data="back")
            ])
            await q.message.reply_text(
                f"{p['id']} | {p['name']} | {p['category']} | {money(p['price'])} | غیرفعال",
                reply_markup=InlineKeyboardMarkup(buttons)
            )
        return

    if action.startswith(("deactivate_", "activate_")):
        if not is_admin(uid):
            return
        await q.answer("طبق تنظیمات ربات، سریال‌ها همیشه فعال هستند؛ برای اصلاح فایل معیوب از گزینه جایگزینی فایل استفاده کنید.", show_alert=True)
        return

    if action.startswith("deactivate_legacy_disabled_"):
        if not is_admin(uid):
            return
        pid = int(action.split("_", 1)[1])
        product = db.execute("SELECT category FROM products WHERE id=?", (pid,)).fetchone()
        if not product or product["category"] not in ("series", "episode"):
            await q.message.reply_text("فقط سریال‌ها و قسمت‌های آن‌ها قابل مدیریت هستند.")
            return
        db.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
        db.commit()
        log_admin(uid, "product_deactivate", f"product_id={pid}")
        await q.message.reply_text(
            "محتوا غیرفعال شد و از فهرست مشتریان خارج شد. اطلاعات و سوابق خرید حذف نشده‌اند.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📦 مشاهده محتواهای غیرفعال", callback_data="manage_inactive")]])
        )
        return

    if action.startswith("activate_"):
        if not is_admin(uid):
            return
        pid = int(action.split("_", 1)[1])
        product = db.execute("SELECT id,name,active,deleted_at,category FROM products WHERE id=?", (pid,)).fetchone()
        if not product or product["deleted_at"] or product["category"] not in ("series", "episode"):
            await q.message.reply_text("فقط سریال‌ها و قسمت‌های آن‌ها قابل مدیریت هستند.")
            return
        if product["active"] == 1:
            await q.message.reply_text("این محتوا از قبل فعال است.")
            return
        db.execute("UPDATE products SET active=1 WHERE id=?", (pid,))
        db.commit()
        log_admin(uid, "product_activate", f"product_id={pid}")
        await q.message.reply_text(
            f"محتوای «{product['name']}» دوباره فعال شد و در فهرست مشتریان قرار گرفت.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📦 بازگشت به محتواهای غیرفعال", callback_data="manage_inactive")],
                                               [InlineKeyboardButton("🗂 مدیریت محتوا", callback_data="manage_products")]])
        )
        return

    if action.startswith(("approve_", "reject_")):
        if not admin_can_callback(uid, action):
            await q.answer("سطح دسترسی شما برای تأیید یا رد رسید کافی نیست.", show_alert=True)
            return
        approve = action.startswith("approve_")
        oid = int(action.split("_", 1)[1])
        order = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not order or order["status"] != "pending":
            await q.message.reply_text("این سفارش قبلاً بررسی شده یا وجود ندارد.")
            return
        if approve and not order["receipt_file_id"]:
            await q.message.reply_text("تا وقتی رسید دریافت نشده، امکان تأیید وجود ندارد.")
            return
        if not approve:
            db.execute("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
            db.execute("UPDATE payment_receipts SET status='rejected' WHERE order_id=?", (oid,))
            db.commit()
            customer_notified = True
            try:
                await context.bot.send_message(order["user_id"], f"❌ پرداخت سفارش {oid} تأیید نشد.")
            except Exception:
                customer_notified = False
                log.exception("Rejected receipt customer notification failed order_id=%s user_id=%s",
                              oid, order["user_id"])
            admin_result = f"❌ رسید سفارش {oid} رد شد و وضعیت آن در سوابق مالی ثبت شد."
            if not customer_notified:
                admin_result += "\n⚠️ پیام اطلاع‌رسانی به مشتری ارسال نشد؛ احتمالاً ربات در دسترس او نیست."
            await raw_q.message.reply_text(admin_result)
            await render_pending_orders(raw_q.message, offset=0, edit=True)
            return

        # Keep order pending if fulfillment fails, so admin can retry safely.
        admin_delivery_warning = ""
        if order["product_id"] < 0:
            months = abs(order["product_id"])
            existing = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (order["user_id"],)).fetchone()
            current_time = now()
            if existing and parse_date(existing["end_date"]) > current_time:
                # Extend the existing period without moving its original start into the future.
                start_date = parse_date(existing["start_date"])
                end_date = add_calendar_months(parse_date(existing["end_date"]), months)
            else:
                start_date = current_time
                end_date = add_calendar_months(start_date, months)
            invite_text = ""
            if CHANNEL_ID:
                try:
                    link = await context.bot.create_chat_invite_link(
                        chat_id=CHANNEL_ID, member_limit=1, expire_date=now() + timedelta(days=1)
                    )
                    invite_text = f"\nلینک ورود یک‌بارمصرف کانال VIP:\n{link.invite_link}"
                except Exception:
                    # Channel membership is optional; the actual VIP catalog is delivered
                    # and authorized directly by this bot, so channel failure must not
                    # block a paid subscription.
                    log.exception("Optional VIP channel invite creation failed")
                    invite_text = "\n(لینک کانال صادر نشد؛ دسترسی محتوایی از طریق همین ربات فعال است.)"
            db.execute(
                """INSERT INTO subscriptions(user_id,start_date,end_date) VALUES(?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    start_date=excluded.start_date,
                    end_date=excluded.end_date,
                    status='active'""",
                (order["user_id"], stamp(start_date), stamp(end_date))
            )
            quota_period_start = parse_date(existing["end_date"]) if existing and parse_date(existing["end_date"]) > current_time else start_date
            record_vip_subscription_period(order["user_id"], quota_period_start, end_date, months, "purchase_v2", order_id=oid)
            db.execute("UPDATE orders SET status='approved' WHERE id=?", (oid,))
            db.execute("UPDATE payment_receipts SET status='approved' WHERE order_id=?", (oid,))
            db.commit()
            try:
                await context.bot.send_message(
                    order["user_id"],
                    f"✅ اشتراک تأیید شد.\nاعتبار تا: {format_jalali_date(end_date)}{invite_text}\n\nلینک اختصاصی سریال‌های فعال در ادامه برایتان ارسال می‌شود."
                )
            except Exception:
                log.exception("VIP activation notice failed user=%s", order["user_id"])
            try:
                await deliver_catalog_to_vip(context, order["user_id"])
            except Exception:
                log.exception("VIP catalog delivery failed after approval order_id=%s user_id=%s",
                              oid, order["user_id"])
                admin_delivery_warning = (
                    " اشتراک فعال شد، اما ارسال فهرست سریال‌ها با خطا روبه‌رو شد و باید جداگانه پیگیری شود."
                )
        else:
            p = db.execute("SELECT * FROM products WHERE id=?", (order["product_id"],)).fetchone()
            if not p:
                await q.message.reply_text("محتوا پیدا نشد؛ سفارش تأیید نشد.")
                return
            if p["category"] != "series":
                await q.message.reply_text("تأیید خرید فقط برای سریال‌ها فعال است؛ این سفارش تأیید نشد.")
                return
            if p["category"] == "series":
                episode_count = db.execute("SELECT COUNT(*) FROM products WHERE parent_id=? AND category='episode' AND file_id IS NOT NULL AND active=1", (p["id"],)).fetchone()[0]
                if episode_count == 0:
                    await q.message.reply_text("این سریال هنوز قسمت قابل تحویلی ندارد؛ سفارش تأیید نشد.")
                    return
            # Save the approved entitlement before creating/sending its secure link.
            # The link validates the approved order when the customer opens it.
            db.execute("UPDATE orders SET status='approved' WHERE id=?", (oid,))
            db.execute("UPDATE payment_receipts SET status='approved' WHERE order_id=?", (oid,))
            db.commit()
            try:
                await deliver_purchased_product(context.bot, order["user_id"], p, "initial")
            except Exception:
                # Payment approval is a financial decision and must never be
                # rolled back merely because Telegram media delivery failed.
                # The per-episode ledger retains the failed/unknown delivery
                # state for a safe retry without changing the approved order.
                log.exception("Purchased media delivery failed after payment approval")
                try:
                    await context.bot.send_message(
                        ADMIN_ID,
                        f"📊 گزارش تأیید خرید #{oid}\\nنوع خرید: خرید تکی سریال\\n"
                        f"مشتری: {order['user_id']}\\nمبلغ: {money(order['amount'])}\\n"
                        f"سریال: {p['name']}\\nوضعیت پرداخت: تأییدشده\\n"
                        "وضعیت تحویل: با خطا روبه‌رو شد؛ در صف ارسال ناموفق ثبت شد."
                    )
                except Exception:
                    log.exception("Could not send approved purchase failure report to admin order_id=%s", oid)
                await q.message.reply_text(
                    "✅ پرداخت و خرید تأیید شد و وضعیت مالی سفارش محفوظ ماند. "
                    "تحویل محتوا با خطا روبه‌رو شد؛ وضعیت هر قسمت در صف ارسال‌های ناموفق ثبت می‌شود "
                    "و می‌توان آن را جداگانه پیگیری کرد."
                )
                return
        order_kind = (f"اشتراک VIP ({abs(int(order['product_id']))} ماه)"
                      if int(order["product_id"] or 0) < 0 else "خرید تکی سریال")
        if int(order["product_id"] or 0) < 0:
            item_label = f"اعتبار تا {format_jalali_date(end_date)}"
        else:
            item_label = p["name"]
        try:
            await context.bot.send_message(
                ADMIN_ID,
                f"📊 گزارش تأیید خرید #{oid}\\n"
                f"نوع خرید: {order_kind}\\n"
                f"مشتری: {order['user_id']}\\n"
                f"مبلغ: {money(order['amount'])}\\n"
                f"مورد خرید: {item_label}\\n"
                f"وضعیت پرداخت: تأییدشده\\n"
                f"تاریخ: {format_jalali_datetime(order['created'])}"
                f"{admin_delivery_warning}"
            )
        except Exception:
            log.exception("Could not send approved purchase report to admin order_id=%s", oid)
        await raw_q.message.reply_text(
            f"✅ رسید سفارش {oid} تأیید شد و وضعیت مالی ثبت شد.{admin_delivery_warning}"
        )
        await render_pending_orders(raw_q.message, offset=0, edit=True)
        return


async def receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    oid = context.user_data.get("waiting_receipt")
    if not oid:
        return
    msg = update.message
    if msg.photo:
        file_id, file_type = msg.photo[-1].file_id, "photo"
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        file_id, file_type = msg.document.file_id, "document"
    else:
        await msg.reply_text("لطفاً تصویر رسید را ارسال کنید.")
        return
    order = db.execute(
        "SELECT * FROM orders WHERE id=? AND user_id=? AND status='pending'", (oid, update.effective_user.id)
    ).fetchone()
    if not order:
        context.user_data.pop("waiting_receipt", None)
        await msg.reply_text("سفارش معتبر یا در انتظار بررسی پیدا نشد. دوباره از منو اقدام کنید.")
        return
    db.execute("UPDATE orders SET receipt_file_id=?,receipt_type=? WHERE id=?", (file_id, file_type, oid))
    db.execute("""INSERT INTO payment_receipts(order_id,user_id,amount,product_id,receipt_file_id,receipt_type,created,status)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET
        user_id=excluded.user_id,amount=excluded.amount,product_id=excluded.product_id,
        receipt_file_id=excluded.receipt_file_id,receipt_type=excluded.receipt_type,
        created=excluded.created,status=excluded.status""",
        (oid, order['user_id'], order['amount'], order['product_id'], file_id, file_type, order['created'], order['status']))
    db.commit()
    context.user_data.pop("waiting_receipt", None)
    buttons = [[InlineKeyboardButton("✅ تأیید", callback_data=f"approve_{oid}"),
                InlineKeyboardButton("❌ رد", callback_data=f"reject_{oid}")]]
    buyer = update.effective_user
    buyer_label = (buyer.full_name or "بدون نام") if buyer else "نامشخص"
    buyer_username = (f"@{buyer.username}" if buyer and buyer.username else "ندارد")
    if int(order["product_id"] or 0) < 0:
        order_kind = f"اشتراک VIP — {abs(int(order['product_id']))} ماه"
        order_item = "پلن اشتراک VIP"
    else:
        order_kind = "خرید تکی سریال"
        purchased_series = db.execute(
            "SELECT name FROM products WHERE id=? AND category='series'",
            (int(order["product_id"]),)
        ).fetchone()
        order_item = purchased_series["name"] if purchased_series else f"شناسه سریال {order['product_id']}"
    caption = (
        f"🧾 گزارش سفارش و رسید #{oid}\\n"
        f"نوع خرید: {order_kind}\\n"
        f"مورد خرید: {order_item}\\n"
        f"مشتری: {buyer_label} ({buyer_username})\\n"
        f"شناسه مشتری: {order['user_id']}\\n"
        f"مبلغ: {money(order['amount'])}\\n"
        f"زمان ثبت: {format_jalali_datetime(order['created'])}\\n"
        "وضعیت: در انتظار بررسی"
    )
    if file_type == "photo":
        await context.bot.send_photo(ADMIN_ID, file_id, caption=caption)
    else:
        await context.bot.send_document(ADMIN_ID, file_id, caption=caption)
    # This keyboard is delivered to the owner, not to the customer who uploaded the receipt.
    _BOTTOM_NAV_ADMIN.set(True)
    await context.bot.send_message(ADMIN_ID, f"اقدام برای سفارش {oid}:",
                                   reply_markup=InlineKeyboardMarkup(buttons))
    await msg.reply_text("رسید دریافت و برای مدیریت ارسال شد. پس از بررسی نتیجه اعلام می‌شود.")


async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user:
        _BOTTOM_NAV_ADMIN.set(is_admin(update.effective_user.id))
    if not is_admin(update.effective_user.id):
        return
    state = context.user_data.get("admin_state")
    text_value = (update.message.text or "").strip()
    if not admin_can_text_state(update.effective_user.id, state):
        await update.message.reply_text("سطح دسترسی شما برای این عملیات کافی نیست.")
        return
    if state == "ind_upload_count":
        raw_count = text_value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).replace(",", "").replace("٬", "").strip()
        parent_id = context.user_data.get("ind_upload_count_parent")
        parent = db.execute(
            "SELECT planned_episode_count FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (int(parent_id or 0),),
        ).fetchone()
        selected = _episode_missing_slots(int(parent_id), parent["planned_episode_count"]) if parent else []
        if not raw_count.isdigit() or not 1 <= int(raw_count) <= len(selected):
            await update.message.reply_text(f"تعداد باید عددی بین ۱ تا {len(selected)} باشد.")
            return
        session_id = await _ind_upload_create_session(
            context.bot, update.effective_chat.id, update.effective_user.id,
            parent_id, int(raw_count), selected
        )
        if session_id:
            context.user_data["ind_upload_session_id"] = session_id
            context.user_data["admin_state"] = "ind_upload_collect"
            context.user_data.pop("ind_upload_count_parent", None)
            context.user_data.pop("ind_upload_count_selected", None)
            context.user_data.pop("ind_upload_parent_id", None)
            context.user_data.pop("ind_upload_selected", None)
        return
    if state == "admin_role_user_id":
        context.user_data.pop("admin_state", None)
        await update.message.reply_text("مدیریت نقش‌های مدیران در این نسخه از مسیر عملیاتی حذف شده است.",
                                        reply_markup=persistent_admin_keyboard("admin"))
        return
    if state in ('receipt_customer','receipt_dates','receipt_amount','receipt_status'):
        f = _receipt_filters(context)
        try:
            if state == 'receipt_customer':
                f['customer'] = text_value.lstrip('@')
            elif state == 'receipt_dates':
                parts = re.split(r'\s*(?:تا|to|–)\s*', text_value)
                if len(parts) != 2: raise ValueError('دو تاریخ شروع و پایان را با «تا» جدا کنید.')
                f['start'] = _receipt_date_bound(parts[0], False)
                f['end'] = _receipt_date_bound(parts[1], True)
                if f['start'] > f['end']: raise ValueError('تاریخ شروع نباید بعد از تاریخ پایان باشد.')
            elif state == 'receipt_amount':
                amount = int(text_value.translate(str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩','01234567890123456789')).replace(',', '').replace('٬','').replace('،',''))
                if amount <= 0: raise ValueError('مبلغ باید عددی مثبت باشد.')
                f['amount'] = amount
            elif state == 'receipt_status':
                val = text_value.replace('ي','ی').replace('ك','ک')
                mapping = {'در انتظار':'pending','انتظار':'pending','تأییدشده':'approved','تاییدشده':'approved','تأیید':'approved','تایید':'approved','ردشده':'rejected','رد':'rejected'}
                if val not in mapping: raise ValueError('یکی از وضعیت‌های در انتظار، تأییدشده یا ردشده را وارد کنید.')
                f['status'] = mapping[val]
            context.user_data.pop('admin_state', None)
            # The filter prompt is an intermediate input step, not a durable
            # page. Once the filtered archive is rendered, collapse that prompt
            # from navigation history so Back leaves the archive instead of
            # reopening an identical archive page.
            history_stack = context.user_data.setdefault("nav_history", [])
            if history_stack and history_stack[-1] == "receipt_archive":
                history_stack.pop()
            context.user_data["current_page"] = "receipt_archive"
            await render_receipt_archive(update.message, context, edit=False)
        except Exception as exc:
            await update.message.reply_text(f'ورودی معتبر نیست: {exc}\nدوباره وارد کنید یا بازگشت را بزنید.')
        return
    # Defensive fallback in case an older keyboard label bypasses the
    # persistent-menu handler for any reason.
    if text_value.startswith("📺 "):
        title = text_value[2:].strip()
        title = re.sub(r"\s*[|｜]\s*(?:فعال|غیرفعال)\s*$", "", title).strip()
        title = re.sub(r"(?:\.\.\.|…)+$", "", title).strip()
        candidates = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND deleted_at IS NULL ORDER BY id DESC"
        ).fetchall()
        normalized_title = " ".join(title.split())
        matches = [r for r in candidates
                   if " ".join(str(r["name"] or "").split()).startswith(normalized_title)]
        if len(matches) == 1:
            context.user_data["admin_state"] = None
            await dispatch_bottom_action(update, context, f"archive_open_{int(matches[0]['id'])}")
            return
        if len(matches) > 1:
            await update.message.reply_text("⚠️ این عنوان با چند سریال مطابقت دارد؛ فهرست آرشیو را دوباره باز کنید.")
            return
    if state in ("vip_migration_start", "vip_migration_months", "vip_migration_end", "vip_migration_note"):
        form = context.user_data.get("vip_migration_form") or {}
        try:
            if not form.get("user_id"):
                raise ValueError("فرآیند اصلاح منقضی شده است؛ از پرونده دوباره شروع کنید.")
            if state == "vip_migration_start":
                form["start"] = _receipt_date_bound(text_value, False)
                context.user_data["admin_state"] = "vip_migration_months"
                await update.message.reply_text("مدت دوره را به ماه وارد کنید (۱ تا ۱۲).",
                                                reply_markup=persistent_back_only_keyboard())
                return
            if state == "vip_migration_months":
                raw = text_value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).strip()
                months = int(raw)
                if not 1 <= months <= 12:
                    raise ValueError("مدت باید بین ۱ تا ۱۲ ماه باشد.")
                form["months"] = months
                expected_end = add_calendar_months(parse_date(form["start"]), months)
                jy, jm, jd = _gregorian_to_jalali(expected_end.year, expected_end.month, expected_end.day)
                form["expected_end"] = expected_end.isoformat()
                context.user_data["admin_state"] = "vip_migration_end"
                await update.message.reply_text(
                    f"تاریخ پایان محاسبه‌شده: {_persian_digits(f'{jy:04d}/{jm:02d}/{jd:02d}')}\n"
                    "تاریخ پایان مستند را هم به شمسی وارد کنید تا با محاسبه تطبیق داده شود.",
                    reply_markup=persistent_back_only_keyboard()
                )
                return
            if state == "vip_migration_end":
                form["end"] = _receipt_date_bound(text_value, False)
                if parse_date(form["end"]).date() != parse_date(form["expected_end"]).date():
                    raise ValueError("تاریخ پایان واردشده با مدت و تاریخ شروع هم‌خوانی ندارد.")
                context.user_data["admin_state"] = "vip_migration_note"
                await update.message.reply_text("توضیح مستند مدیر را وارد کنید (حداکثر ۵۰۰ نویسه).",
                                                reply_markup=persistent_back_only_keyboard())
                return
            note = text_value.strip()
            if not note or len(note) > 500:
                raise ValueError("توضیح باید بین ۱ تا ۵۰۰ نویسه باشد.")
            form["note"] = note
            preview = preview_vip_migration_review(
                db, int(form["user_id"]), form["start"], form["end"], int(form["months"])
            )
            form["preview_selection_ids"] = preview["selection_ids"]
            form["preview_selection_snapshot"] = preview["selection_snapshot"]
            context.user_data["vip_migration_form"] = form
            context.user_data["admin_state"] = None
            await update.message.reply_text(
                f"🔎 پیش‌نمایش اصلاح پرونده کاربر {form['user_id']}\n"
                f"شروع: {format_jalali_datetime(form['start'])}\n"
                f"پایان: {format_jalali_datetime(form['end'])}\n"
                f"مدت: {form['months']} ماه | سهمیه کل: {preview['quota']}\n"
                f"انتخاب‌های قدیمی قابل اتصال: {preview['mapped']}\n"
                f"سهمیه باقی‌مانده پس از اتصال: {preview['remaining']}\n"
                f"شناسه سریال‌ها: {', '.join(map(str, preview['series_ids'])) or 'موردی نیست'}\n"
                f"یادداشت مدیر: {note}\n\n"
                "با تأیید، یک دوره ثبت و پرونده رفع مسدودسازی می‌شود. این عملیات قابل برگشت خودکار نیست.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ تأیید و ثبت اصلاح", callback_data=f"vip_migration_confirm_{form['user_id']}")],
                    [InlineKeyboardButton("❌ لغو بدون تغییر", callback_data="vip_migration_cancel")]
                ])
            )
            return
        except Exception as exc:
            await update.message.reply_text(
                f"ورودی یا مدارک معتبر نیست: {exc}\nدوباره وارد کنید یا بازگشت را بزنید.",
                reply_markup=persistent_back_only_keyboard()
            )
            return

    if not state:
        return

    if state == "episode_single_number":
        pending = context.user_data.get("pending_single_episode") or {}
        try:
            requested = int(text_value.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).replace("٬", "").replace(",", ""))
            if not 1 <= requested <= 9999:
                raise ValueError
        except (TypeError, ValueError):
            await update.message.reply_text("شماره باید عددی بین ۱ تا ۹۹۹۹ باشد؛ دوباره وارد کنید.")
            return
        parent_id = int(pending.get("parent_id") or 0)
        occupied = db.execute("SELECT id FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL AND episode_number=? LIMIT 1", (parent_id, requested)).fetchone()
        if occupied:
            await update.message.reply_text(f"قسمت {requested:02d} قبلاً در آرشیو وجود دارد. شماره دیگری وارد کنید.")
            return
        pending["episode_number"] = requested
        if pending.get("pending_product_id"):
            row = db.execute("SELECT id,parent_id FROM products WHERE id=? AND category='episode' AND deleted_at IS NULL", (int(pending["pending_product_id"]),)).fetchone()
            if not row:
                await update.message.reply_text("رکورد فایل محفوظ‌شده پیدا نشد؛ فایل اصلی حذف نشده است. آرشیو سریال را بررسی کنید.")
                return
            db.execute("UPDATE products SET episode_number=-1 WHERE id=? AND episode_number IS NULL", (int(pending["pending_product_id"]),))
            occupied = db.execute("SELECT id FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL AND episode_number=? AND id<>? LIMIT 1", (parent_id, requested, int(pending["pending_product_id"]))).fetchone()
            if occupied:
                await update.message.reply_text(f"قسمت {requested:02d} قبلاً در آرشیو وجود دارد. فایل همچنان محفوظ است؛ شماره دیگری وارد کنید.")
                return
            db.execute("UPDATE products SET episode_number=?,name=?,active=1,published_at=? WHERE id=?",
                       (requested, str(requested), stamp(), int(pending["pending_product_id"])))
            db.commit()
            parent = db.execute("SELECT name FROM products WHERE id=? AND category='series'", (parent_id,)).fetchone()
            context.user_data.pop("pending_single_episode", None)
            context.user_data["admin_state"] = None
            await update.message.reply_text(f"✅ فایل محفوظ‌شده با شماره قسمت {requested:02d} در سریال «{parent['name'] if parent else 'سریال'}» فعال شد. نام فایل اصلی و شناسه تلگرام حفظ شدند.", reply_markup=persistent_admin_keyboard("content"))
            episode_id = int(pending["pending_product_id"])
            buyers = db.execute("SELECT DISTINCT user_id FROM orders WHERE product_id=? AND status='approved'", (parent_id,)).fetchall()
            sent = failed = 0
            for buyer in buyers:
                try:
                    await context.bot.send_message(chat_id=buyer["user_id"], text=f"📺 قسمت جدید سریال «{parent['name'] if parent else 'سریال'}» اضافه شد: قسمت {requested:02d}\nبرای دریافت، لینک اختصاصی سریال را باز کنید.", protect_content=int(buyer["user_id"]) != int(ADMIN_ID))
                    log_content_delivery(buyer["user_id"], episode_id, "purchase", "new_episode_notice")
                    sent += 1
                except Exception:
                    failed += 1
            if buyers:
                await update.message.reply_text(f"اطلاع‌رسانی خریداران: موفق {sent} | ناموفق {failed}")
            await deliver_new_content_to_active_vips(context, episode_id)
            return
        context.user_data["pending_single_episode"] = pending
        context.user_data["admin_state"] = "episode_single_confirm"
        markup = TelegramInlineKeyboardMarkup([[InlineKeyboardButton(f"✅ تأیید قسمت {requested:02d}", callback_data="episode_single_confirm")],
                                               [InlineKeyboardButton("✏️ اصلاح دوباره", callback_data="episode_single_edit_number")],
                                               [InlineKeyboardButton("❌ لغو", callback_data="episode_single_cancel")]])
        await update.message.reply_text(f"شماره جدید برای فایل {pending.get('file_name') or ''}: قسمت {requested:02d}. تأیید می‌کنید؟", reply_markup=markup)
        return

    if state == "episode_single_name":
        pending = context.user_data.get("pending_single_episode") or {}
        episode_name = text_value.strip()
        if not pending or not episode_name or len(episode_name) > 180:
            await update.message.reply_text("نام قسمت نباید خالی باشد و حداکثر ۱۸۰ نویسه است. نام را دوباره بفرستید؛ برای لغو از دکمه بازگشت استفاده کنید.")
            return
        parent_id = int(pending.get("parent_id") or 0)
        number = int(pending.get("episode_number") or 0)
        try:
            db.execute("BEGIN IMMEDIATE")
            parent = db.execute(
                "SELECT id,name FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
                (parent_id,),
            ).fetchone()
            if not parent:
                db.rollback()
                context.user_data.pop("pending_single_episode", None)
                context.user_data["admin_state"] = None
                await update.message.reply_text(
                    "سریال انتخاب‌شده در دسترس نیست؛ هیچ فایلی ثبت نشد.",
                    reply_markup=persistent_admin_keyboard("content"),
                )
                return
            duplicate = _find_episode_duplicate(
                parent_id, pending.get("file_id"), pending.get("file_unique_id"), pending.get("file_name")
            )
            if duplicate:
                db.rollback()
                context.user_data.pop("pending_single_episode", None)
                context.user_data["admin_state"] = None
                await update.message.reply_text(
                    "⚠️ این قسمت قبلاً در همین سریال ثبت شده است؛ ثبت تکراری انجام نشد.",
                    reply_markup=persistent_admin_keyboard("content"),
                )
                return
            occupied = db.execute(
                "SELECT id FROM products WHERE parent_id=? AND category='episode' "
                "AND deleted_at IS NULL AND episode_number=? LIMIT 1",
                (parent_id, number),
            ).fetchone()
            if number < 1 or occupied:
                db.rollback()
                context.user_data.pop("pending_single_episode", None)
                context.user_data["admin_state"] = None
                await update.message.reply_text(
                    "شماره قسمت دیگر آزاد نیست یا معتبر نیست؛ هیچ فایلی ثبت نشد. دوباره قسمت را اضافه کنید.",
                    reply_markup=persistent_admin_keyboard("content"),
                )
                return
            cur = db.execute(
                "INSERT INTO products(name,category,price,file_id,file_type,parent_id,published_at,"
                "source_chat_id,source_message_id,episode_number,file_unique_id,file_name) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (episode_name, "episode", 0, pending["file_id"], pending["file_type"], parent_id,
                 stamp(), pending["source_chat_id"], pending["source_message_id"], number,
                 pending.get("file_unique_id"), pending.get("file_name")),
            )
            episode_id = cur.lastrowid
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Atomic single episode registration failed parent=%s", parent_id)
            await update.message.reply_text(
                "❌ ثبت قسمت انجام نشد؛ فایل ارسالی حذف نشده است. دوباره از آرشیو اقدام کنید.",
                reply_markup=persistent_admin_keyboard("content"),
            )
            return
        context.user_data.pop("pending_single_episode", None)
        context.user_data.pop("pending_episode_number", None)
        context.user_data["admin_state"] = None
        await update.message.reply_text(f"✅ «{episode_name}» با شماره {number:02d} از سریال «{parent['name']}» ثبت شد.", reply_markup=persistent_admin_keyboard("admin"))
        buyers = db.execute("SELECT DISTINCT user_id FROM orders WHERE product_id=? AND status='approved'", (parent_id,)).fetchall()
        sent = failed = 0
        for buyer in buyers:
            try:
                await context.bot.send_message(chat_id=buyer["user_id"], text=(f"📺 قسمت جدید سریال «{parent['name']}» اضافه شد: {episode_name}\nبرای دریافت این قسمت، همان لینک اختصاصی کل سریال را که هنگام خرید دریافت کردید باز کنید."), protect_content=int(buyer["user_id"]) != int(ADMIN_ID))
                log_content_delivery(buyer["user_id"], episode_id, "purchase", "new_episode_notice")
                sent += 1
            except Exception:
                log.exception("New episode notice failed user=%s episode=%s", buyer["user_id"], episode_id)
                failed += 1
        if buyers:
            await update.message.reply_text(f"تحویل به خریداران قبلی سریال: موفق {sent} | ناموفق {failed}")
        await deliver_new_content_to_active_vips(context, episode_id)
        return

    if state == "episode_batch_count_input":
        raw_count = text_value.strip().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).replace(",", "").replace("٬", "")
        parent_id = context.user_data.get("pending_parent_series")
        parent = db.execute("SELECT id,name,planned_episode_count FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL", (parent_id,)).fetchone()
        missing_slots = _episode_missing_slots(int(parent_id), parent["planned_episode_count"]) if parent else []
        if not raw_count.isdigit() or not 1 <= int(raw_count) <= min(100, len(missing_slots)):
            await update.message.reply_text(f"لطفاً عددی از ۱ تا {min(100, len(missing_slots))} وارد کنید.")
            return
        expected = int(raw_count)
        if not parent:
            context.user_data.pop("admin_state", None)
            await update.message.reply_text("سریال انتخاب‌شده در دسترس نیست؛ دوباره سریال را انتخاب کنید.")
            return
        cur = db.execute("INSERT INTO episode_batch_sessions(parent_id,expected_count,status,created_at,updated_at) VALUES(?,?,'collecting',?,?)", (int(parent_id), expected, stamp(), stamp()))
        db.commit()
        collecting = {"session_id": int(cur.lastrowid), "parent_id": int(parent_id), "parent_name": parent["name"], "items": [], "expected_count": expected, "target_numbers": missing_slots}
        context.user_data["episode_batch_collect"] = collecting
        context.user_data["admin_state"] = "episode_batch_collect"
        status_text, status_markup = _episode_batch_queue_view(collecting)
        status_message = await update.message.reply_text(
            f"تعداد درخواستی: {expected} فایل. فایل‌ها را ارسال کنید؛ می‌توانید آن‌ها را در چند پیام یا هم‌زمان بفرستید؛ دریافت از همین‌جا آغاز می‌شود.\n\n{status_text}",
            reply_markup=status_markup)
        collecting["status_message_id"] = status_message.message_id
        collecting["status_chat_id"] = status_message.chat_id
        _save_episode_batch_status_reference(collecting)
        return

    if state == "customer_lookup":
        # Keep the lookup state active across invalid, ambiguous and successful
        # searches. Previously it was cleared before parsing, so a second query
        # (for example after an ambiguous name) fell through to the generic
        # admin text handler and appeared to freeze the customer submenu.
        context.user_data["admin_state"] = "customer_lookup"
        try:
            query = text_value.strip().translate(
                str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
            )
            if not query:
                await update.message.reply_text("شناسه، نام کاربری یا شماره سفارش خالی است. همین‌جا عبارت جست‌وجوی دیگری بفرستید.", reply_markup=persistent_admin_keyboard("admin"))
                return
            user_row = None
            order_focus = None
            if query.lower().startswith("order:"):
                raw_order = query.split(":", 1)[1].strip().lstrip("#")
                if not raw_order.isdigit():
                    await update.message.reply_text("شماره سفارش نامعتبر است؛ نمونه درست: order:12. دوباره جست‌وجو کنید.", reply_markup=persistent_admin_keyboard("admin"))
                    return
                order_focus = int(raw_order)
                order_row = db.execute("SELECT user_id FROM orders WHERE id=?", (order_focus,)).fetchone()
                if not order_row:
                    order_row = db.execute(
                        "SELECT user_id FROM payment_receipts WHERE order_id=?", (order_focus,)
                    ).fetchone()
                if order_row:
                    user_row = db.execute("SELECT id,username,created,first_name,last_name FROM users WHERE id=?", (order_row["user_id"],)).fetchone()
                    if not user_row:
                        user_row = customer_user_row_from_ledgers(order_row["user_id"])
            else:
                normalized = query.lstrip("@").strip()
                if normalized.isdigit():
                    user_row = db.execute("SELECT id,username,created,first_name,last_name FROM users WHERE id=?", (int(normalized),)).fetchone()
                    # Keep user-ID lookup priority; fall back to order ID, then archived receipt order_id.
                    if not user_row:
                        order_row = db.execute("SELECT user_id FROM orders WHERE id=?", (int(normalized),)).fetchone()
                        if not order_row:
                            order_row = db.execute(
                                "SELECT user_id FROM payment_receipts WHERE order_id=?", (int(normalized),)
                            ).fetchone()
                        if order_row:
                            resolved_uid = int(order_row["user_id"])
                            user_row = db.execute(
                                "SELECT id,username,created,first_name,last_name FROM users WHERE id=?",
                                (resolved_uid,)
                            ).fetchone()
                            if not user_row:
                                user_row = customer_user_row_from_ledgers(resolved_uid)
                            if user_row:
                                order_focus = int(normalized)
                    if not user_row:
                        user_row = customer_user_row_from_ledgers(int(normalized))
                else:
                    user_row = db.execute("SELECT id,username,created,first_name,last_name FROM users WHERE LOWER(username)=LOWER(?)", (normalized,)).fetchone()
                    if not user_row:
                        name_matches = db.execute(
                            "SELECT id,username,created,first_name,last_name FROM users "
                            "WHERE LOWER(TRIM(COALESCE(first_name,'') || ' ' || COALESCE(last_name,'')))=LOWER(?) "
                            "ORDER BY id LIMIT 10", (normalized,)
                        ).fetchall()
                        if len(name_matches) > 1:
                            candidates = "\n".join(
                                f"{' '.join(x for x in (r['first_name'], r['last_name']) if x)} | "
                                f"@{r['username'] or 'بدون نام کاربری'} | شناسه {r['id']}"
                                for r in name_matches
                            )
                            await update.message.reply_text(
                                "چند مشتری با این نام پیدا شدند؛ برای جلوگیری از انتخاب اشتباه، شناسه عددی یکی از آن‌ها را همین‌جا وارد کنید:\n" + candidates,
                                reply_markup=persistent_admin_keyboard("admin")
                            )
                            return
                        user_row = name_matches[0] if name_matches else None
                        if not user_row:
                            partial_rows, partial_total = customer_search_users(normalized)
                            if len(partial_rows) == 1 and partial_total == 1:
                                user_row = partial_rows[0]
                            elif partial_rows:
                                await update.message.reply_text(
                                    "چند مشتری با این عبارت پیدا شدند؛ برای انتخاب دقیق، شناسه عددی را بفرستید:\n"
                                    + _format_customer_candidates(partial_rows, partial_total),
                                    reply_markup=persistent_admin_keyboard("admin")
                                )
                                return
            if not user_row:
                await update.message.reply_text("مشتری یا سفارش موردنظر پیدا نشد. شناسه، نام کاربری یا order:شماره را دوباره وارد کنید.", reply_markup=persistent_admin_keyboard("admin"))
                return
            target_uid = int(user_row["id"])
            sub = db.execute("SELECT start_date,end_date,status FROM subscriptions WHERE user_id=?", (target_uid,)).fetchone()
            now_dt = now()
            if not sub:
                ledger_period = db.execute(
                    "SELECT start_date,end_date FROM vip_subscription_periods WHERE user_id=? "
                    "ORDER BY start_date DESC LIMIT 1", (target_uid,)
                ).fetchone()
                if ledger_period:
                    sub_text = (
                        "اشتراک VIP: ناسازگاری اطلاعات؛ دوره در دفتر VIP ثبت شده اما رکورد اصلی subscriptions وجود ندارد | "
                        f"شروع دوره: {format_jalali_date(parse_date(ledger_period['start_date']))} | "
                        f"پایان دوره: {format_jalali_date(parse_date(ledger_period['end_date']))}"
                    )
                else:
                    sub_text = "اشتراک VIP: ثبت نشده"
            else:
                end_dt = parse_date(sub["end_date"])
                active_period = current_vip_period(target_uid, now_dt)
                display_start = parse_date(active_period["start_date"]) if active_period else parse_date(sub["start_date"])
                display_end = parse_date(active_period["end_date"]) if active_period else end_dt
                if sub["status"] == "suspended":
                    status_text = "تعلیق‌شده"
                elif subscription_is_valid(target_uid, now_dt):
                    status_text = "فعال"
                else:
                    status_text = "منقضی/وقفه"
                sub_text = (f"اشتراک VIP: {status_text} | شروع: {format_jalali_date(display_start)} | پایان: {format_jalali_date(display_end)}")
            display_period = None
            for _p in db.execute(
                "SELECT * FROM vip_subscription_periods WHERE user_id=? ORDER BY start_date DESC,id DESC", (target_uid,)
            ).fetchall():
                if parse_date(_p["start_date"]) <= now_dt < parse_date(_p["end_date"]):
                    display_period = _p
                    break
            if display_period:
                _used = int(db.execute("SELECT COUNT(*) FROM vip_period_selections WHERE period_id=?",
                                       (int(display_period["id"]),)).fetchone()[0])
                _total = int(display_period["quota_total"])
                sub_text += (f"\nدوره فعلی: #{display_period['id']} | سهمیه {_total} | "
                             f"مصرف‌شده {_used} | باقی‌مانده {max(0, _total - _used)}")
            else:
                sub_text += "\nدوره فعلی: دوره فعالی در این لحظه وجود ندارد"
            try:
                if vip_migration_access_blocked(target_uid):
                    sub_text += "\n⚠️ دسترسی VIP این مشتری تا تعیین‌تکلیف «بررسی اشتراک‌های قدیمی» مسدود است."
            except Exception:
                pass
            orders = db.execute("""SELECT o.id,o.product_id,o.amount,o.status,o.created,o.receipt_file_id,o.receipt_type,p.name AS product_name
                FROM orders o LEFT JOIN products p ON p.id=o.product_id
                WHERE o.user_id=?
                ORDER BY CASE WHEN o.id=? THEN 0 ELSE 1 END, o.id DESC LIMIT 50""",
                (target_uid, order_focus)).fetchall()
            orphan_receipts = db.execute(
                """SELECT r.order_id,r.amount,r.status,r.receipt_type,r.created,r.product_id,p.name AS product_name
                   FROM payment_receipts r LEFT JOIN products p ON p.id=r.product_id
                   WHERE r.user_id=? AND NOT EXISTS (
                       SELECT 1 FROM orders o WHERE o.id=r.order_id
                   ) ORDER BY r.order_id DESC LIMIT 50""",
                (target_uid,)
            ).fetchall()
            lines = [
                "👤 پرونده مشتری",
                f"شناسه کاربر: {target_uid}",
                f"نام و نام خانوادگی: {' '.join(x for x in (user_row['first_name'], user_row['last_name']) if x) or 'ثبت نشده'}",
                f"نام کاربری: @{user_row['username']}" if user_row["username"] else "نام کاربری: ثبت نشده",
                f"تاریخ ثبت: {format_jalali_datetime(user_row['created'])}",
                *( [f"🔎 سفارش مورد جست‌وجو: #{order_focus}"] if order_focus is not None else [] ),
                sub_text,
                "",
                f"🧾 سفارش‌ها (حداکثر ۵۰ مورد): {len(orders)}",
            ]
            if not orders:
                lines.append("هیچ سفارشی ثبت نشده است.")
            for o in orders:
                if int(o["product_id"]) < 0:
                    item_name = f"اشتراک VIP - {abs(int(o['product_id']))} ماه"
                else:
                    item_name = o["product_name"] or f"محصول حذف‌شده/ناموجود (شناسه {o['product_id']})"
                status_map = {"approved":"تأییدشده", "pending":"در انتظار بررسی", "rejected":"ردشده"}
                status_label = status_map.get(o["status"], o["status"])
                receipt_label = ("رسید: " + str(o["receipt_type"] or "ثبت‌شده")) if o["receipt_file_id"] else "بدون فایل رسید"
                lines.append(f"سفارش {o['id']} | {item_name} | {money(o['amount'])} | {status_label} | {receipt_label} | {format_jalali_datetime(o['created'])}")
            if orphan_receipts:
                lines.append("")
                lines.append("🗂 رسیدهای آرشیوی بدون سفارش عملیاتی (جدا از جمع مالی):")
                for receipt in orphan_receipts:
                    receipt_name = receipt["product_name"] or (
                        f"محصول/سریال نامشخص (شناسه {receipt['product_id']})"
                        if receipt["product_id"] is not None else "محصول ثبت‌نشده در رسید قدیمی"
                    )
                    receipt_status = {"approved":"تأییدشده","pending":"در انتظار بررسی","rejected":"ردشده"}.get(
                        receipt["status"], receipt["status"]
                    )
                    lines.append(
                        f"سفارش آرشیوی #{receipt['order_id']} | {receipt_name} | "
                        f"{money(receipt['amount'])} | {receipt_status} | "
                        f"{receipt['receipt_type'] or 'نوع رسید نامشخص'} | "
                        f"{format_jalali_datetime(receipt['created'])}"
                    )
            financial = db.execute(
                "SELECT COALESCE(SUM(CASE WHEN status='approved' THEN amount ELSE 0 END),0) AS approved_total, "
                "COALESCE(SUM(CASE WHEN status='pending' THEN amount ELSE 0 END),0) AS pending_total, "
                "COUNT(*) AS order_count FROM orders WHERE user_id=?", (target_uid,)
            ).fetchone()
            lines.append("")
            lines.append(
                f"💰 جمع پرداخت‌های تأییدشده: {money(financial['approved_total'])} | "
                f"مبالغ در انتظار: {money(financial['pending_total'])} | تعداد سفارش: {financial['order_count']}"
            )
            approved_products = db.execute("""SELECT o.id AS order_id,o.product_id,o.amount,o.created,
                       p.name,p.category,p.active,p.deleted_at,p.parent_id,pp.name AS parent_name
                FROM orders o LEFT JOIN products p ON p.id=o.product_id
                LEFT JOIN products pp ON pp.id=p.parent_id
                WHERE o.user_id=? AND o.status='approved' AND o.product_id>0
                  AND p.category='series'
                ORDER BY o.created DESC,o.id DESC""", (target_uid,)).fetchall()
            lines.append("")
            lines.append(f"🔐 خریدهای تکی تأییدشده: {len(approved_products)}")
            if approved_products:
                for p in approved_products[:30]:
                    if p["name"] is None:
                        title = f"محصول ناموجود (شناسه {p['product_id']})"
                    elif p["category"] == "episode":
                        title = f"قسمت «{p['name']}» از سریال {p['parent_name'] or p['parent_id']} (دسترسی تکی بر پایه شناسه سریال است)"
                    else:
                        title = p["name"]
                    flags = []
                    if p["name"] is not None and (p["deleted_at"] or not p["active"]):
                        flags.append("غیرفعال/حذف‌شده از کاتالوگ")
                    flag_text = f" | ⚠️ {'، '.join(flags)}" if flags else ""
                    lines.append(
                        f"• {title} | سفارش #{p['order_id']} | {money(p['amount'])} | "
                        f"{format_jalali_datetime(p['created'])}{flag_text}"
                    )
                if len(approved_products) > 30:
                    lines.append(f"… و {len(approved_products) - 30} خرید دیگر (در تاریخچه کامل موجود است)")
                lines.append("این خریدها مستقل از وضعیت اشتراک VIP هستند.")
            else:
                lines.append("موردی ثبت نشده است.")
            periods = db.execute(
                "SELECT id,start_date,end_date,quota_total,source FROM vip_subscription_periods "
                "WHERE user_id=? ORDER BY start_date DESC LIMIT 24", (target_uid,)
            ).fetchall()
            lines.append("")
            lines.append("💎 دوره‌های اشتراک VIP:")
            if periods:
                for period in periods:
                    period_used = int(db.execute(
                        "SELECT COUNT(*) FROM vip_period_selections WHERE period_id=?",
                        (int(period["id"]),)
                    ).fetchone()[0])
                    period_total = int(period["quota_total"])
                    lines.append(
                        f"دوره #{period['id']} | {format_jalali_date(parse_date(period['start_date']))} تا "
                        f"{format_jalali_date(parse_date(period['end_date']))} | "
                        f"سهمیه {period_total} | مصرف‌شده {period_used} | باقی‌مانده {max(0, period_total-period_used)} | {period['source']}"
                    )
            else:
                lines.append("دوره ثبت‌شده‌ای وجود ندارد.")
            selections = db.execute(
                """SELECT s.series_id,s.period_id,s.selected_at,s.legacy,p.name
                   FROM (
                       SELECT series_id,period_id,selected_at,0 AS legacy
                       FROM vip_period_selections WHERE user_id=?
                       UNION ALL
                       SELECT x.series_id,x.period_id,x.selected_at,1 AS legacy
                       FROM vip_series_selections x
                       WHERE x.user_id=? AND NOT EXISTS (
                           SELECT 1 FROM vip_period_selections y
                           WHERE y.user_id=x.user_id AND y.series_id=x.series_id AND y.period_id=x.period_id)
                   ) AS s
                   LEFT JOIN products p ON p.id=s.series_id
                   ORDER BY s.selected_at DESC""",
                (target_uid, target_uid)
            ).fetchall()
            legacy_count = sum(1 for item in selections if item["legacy"])
            lines.append("")
            lines.append(f"🎬 انتخاب‌های سریال VIP: {len(selections)}")
            if selections:
                for item in selections[:60]:
                    label = "قدیمی/خارج از سهمیه دوره‌ها" if item["legacy"] else f"دوره #{item['period_id']}"
                    lines.append(
                        f"{label} | {item['name'] or ('سریال #' + str(item['series_id']))} | "
                        f"{format_jalali_datetime(item['selected_at'])}"
                    )
                if len(selections) > 60:
                    lines.append(f"… و {len(selections) - 60} انتخاب دیگر (در تاریخچه کامل موجود است)")
                if legacy_count:
                    lines.append(f"توجه: {legacy_count} انتخاب قدیمی ثبت شده که در سهمیه «مصرف‌شده» دوره‌های بالا حساب نمی‌شود.")
            else:
                lines.append("انتخابی ثبت نشده است.")
            deliveries = db.execute(
                "SELECT d.product_id,d.access_type,d.event_type,d.status,d.error_text,d.attempted_at,p.name "
                "FROM delivery_attempts d LEFT JOIN products p ON p.id=d.product_id "
                "WHERE d.user_id=? ORDER BY d.attempted_at DESC LIMIT 40", (target_uid,)
            ).fetchall()
            lines.append("")
            lines.append("📨 تاریخچه تحویل قسمت‌ها (۴۰ مورد اخیر):")
            if deliveries:
                for item in deliveries:
                    lines.append(
                        f"{item['name'] or ('محتوا #' + str(item['product_id']))} | {item['access_type']} | "
                        f"{item['event_type']} | {item['status']} | {format_jalali_datetime(item['attempted_at'])}"
                    )
            else:
                lines.append("سابقه ثبت‌شده‌ای وجود ندارد.")
            ack_rows = db.execute(
                "SELECT a.product_id,a.acknowledged_at,p.name FROM delivery_acknowledgements a "
                "LEFT JOIN products p ON p.id=a.product_id WHERE a.user_id=? "
                "ORDER BY a.acknowledged_at DESC LIMIT 20", (target_uid,)
            ).fetchall()
            lines.append("")
            lines.append("✅ تأییدهای دریافت ثبت‌شده توسط مشتری (۲۰ مورد اخیر):")
            if ack_rows:
                for ack in ack_rows:
                    lines.append(
                        f"{ack['name'] or ('قسمت #' + str(ack['product_id']))} | "
                        f"{format_jalali_datetime(ack['acknowledged_at'])}"
                    )
            else:
                lines.append("تأیید دریافت ثبت نشده است.")
            admin_events = db.execute(
                "SELECT action,details,created FROM admin_logs WHERE details LIKE ? ORDER BY id DESC LIMIT 20",
                (f"%user={target_uid}%",)
            ).fetchall()
            lines.append("")
            lines.append("🛡 رویدادهای مدیریتی مرتبط (۲۰ مورد اخیر):")
            if admin_events:
                for event in admin_events:
                    lines.append(
                        f"{event['action']} | {str(event['details'] or '')[:120]} | {format_jalali_datetime(event['created'])}"
                    )
            else:
                lines.append("رویداد مدیریتی صریحاً مرتبطی در لاگ‌ها پیدا نشد.")
            report = "\n".join(lines)
            for start in range(0, len(report), 3500):
                is_last_chunk = start + 3500 >= len(report)
                markup = (TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("📚 مشاهده تاریخچه کامل و صفحه‌بندی‌شده", callback_data=f"customer_history_{target_uid}_0")],
                    [InlineKeyboardButton("🔎 جست‌وجوی مشتری دیگر", callback_data="customer_lookup")],
                ]) if is_last_chunk else None)
                await update.message.reply_text(
                    clean_user_message_text(report[start:start+3500]),
                    reply_markup=markup
                )
            return

        except Exception:
            context.user_data["admin_state"] = "customer_lookup"
            logging.exception("customer_lookup report failed for user %s", update.effective_user.id if update.effective_user else "unknown")
            await update.message.reply_text(
                "در ساخت گزارش پرونده مشتری خطایی رخ داد. لطفاً دوباره از بخش «جستجوی پرونده مشتری» تلاش کنید.",
                reply_markup=persistent_admin_keyboard("admin")
            )
            return
    if state == "archive_search":
        if len(text_value) < 2:
            await update.message.reply_text("برای جست‌وجو حداقل دو نویسه بفرستید."); return
        context.user_data["archive_search_term"] = text_value
        context.user_data.pop("admin_state", None)
        context.user_data["current_page"] = "archive_search_results"
        await dispatch_bottom_action(update, context, "archive_search_results")
        return

    if state == "view_series_search":
        if len(text_value) < 2:
            await update.message.reply_text("برای جستجو حداقل دو نویسه بفرستید.")
            return
        search_term = unicodedata.normalize("NFKC", text_value).casefold()
        search_term = search_term.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک")
        search_term = re.sub(r"[\u064b-\u065f\u0670\u200c\u200d\u200e\u200f\ufeff]", "", search_term)
        search_term = " ".join(search_term.split())
        rows = db.execute(
            "SELECT id,name FROM products WHERE category='series' AND active=1 "
            "AND (deleted_at IS NULL OR deleted_at='') ORDER BY name COLLATE NOCASE"
        ).fetchall()
        matches = []
        for row in rows:
            name_key = unicodedata.normalize("NFKC", str(row["name"] or "")).casefold()
            name_key = name_key.replace("ي", "ی").replace("ى", "ی").replace("ك", "ک")
            name_key = re.sub(r"[\u064b-\u065f\u0670\u200c\u200d\u200e\u200f\ufeff]", "", name_key)
            if search_term in " ".join(name_key.split()):
                matches.append(row)
        buttons = [
            [InlineKeyboardButton(str(row["name"]), callback_data=f"viewseries_{int(row['id'])}")]
            for row in matches[:60]
        ]
        buttons.append([InlineKeyboardButton("🔎 جستجوی دوباره", callback_data="view_series_search")])
        buttons.append([InlineKeyboardButton("↩️ بازگشت به فهرست سریال‌ها", callback_data="view_series")])
        result_text = (
            f"🔎 نتایج جستجو برای «{text_value}» — {len(matches)} سریال پیدا شد:"
            if matches else f"برای «{text_value}» سریالی پیدا نشد."
        )
        chat_id = context.user_data.pop("view_series_search_chat_id", None)
        message_id = context.user_data.pop("view_series_search_message_id", None)
        context.user_data.pop("admin_state", None)
        if chat_id and message_id:
            try:
                await context.bot.edit_message_text(
                    chat_id=int(chat_id), message_id=int(message_id),
                    text=result_text, reply_markup=TelegramInlineKeyboardMarkup(buttons)
                )
            except Exception:
                log.exception("Could not update view-series search message")
                await update.message.reply_text(result_text, reply_markup=TelegramInlineKeyboardMarkup(buttons))
        else:
            await update.message.reply_text(result_text, reply_markup=TelegramInlineKeyboardMarkup(buttons))
        return

    if state in ("archive_edit_name", "archive_edit_price"):
        pid = int(context.user_data.get("archive_product_id", 0))
        product = db.execute("SELECT id,name,category FROM products WHERE id=? AND deleted_at IS NULL", (pid,)).fetchone()
        if not product or product["category"] not in ("series", "episode"):
            context.user_data.pop("admin_state", None); context.user_data.pop("archive_product_id", None)
            await update.message.reply_text("فقط سریال‌ها و قسمت‌های آن‌ها قابل ویرایش هستند."); return
        if state == "archive_edit_name":
            if not text_value:
                await update.message.reply_text("نام نمی‌تواند خالی باشد."); return
            db.execute("UPDATE products SET name=? WHERE id=?", (text_value, pid))
            log_admin(update.effective_user.id, "archive_rename", f"product_id={pid}; name={text_value}")
            db.commit()
            return_series_id = int(
                context.user_data.get("archive_return_series_id", 0) or
                (product["id"] if product["category"] == "series" else 0)
            )
            if not return_series_id and product["category"] == "episode":
                parent_row = db.execute(
                    "SELECT parent_id FROM products WHERE id=?", (pid,)
                ).fetchone()
                return_series_id = int(parent_row["parent_id"] or 0) if parent_row else 0
            context.user_data.pop("admin_state", None)
            context.user_data.pop("archive_product_id", None)
            context.user_data.pop("archive_return_series_id", None)
            await update.message.reply_text(f"✅ نام محتوا به «{text_value}» تغییر کرد.")
            if return_series_id:
                target_page = f"archive_open_{return_series_id}"
                history_stack = context.user_data.setdefault("nav_history", [])
                if history_stack and history_stack[-1] == target_page:
                    history_stack.pop()
                context.user_data["current_page"] = target_page
                await dispatch_bottom_action(update, context, target_page)
            else:
                await update.message.reply_text(
                    "برای بازگشت به آرشیو، از بخش آرشیو سریال‌ها وارد شوید.",
                    reply_markup=persistent_admin_keyboard("content"),
                )
            return
        try:
            new_price = int(text_value.replace(",", "").replace("٬", ""))
            if new_price <= 0: raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت باید عددی مثبت و به تومان باشد."); return
        if product["category"] == "episode":
            await update.message.reply_text("قیمت قسمت جداگانه نیست؛ قیمت کل سریال را تغییر دهید."); return
        db.execute("UPDATE products SET price=?,price_mode='manual' WHERE id=? AND category='series'", (new_price, pid))
        log_admin(update.effective_user.id, "archive_price_change", f"product_id={pid}; price={new_price}; price_mode=manual")
        db.commit()
        context.user_data.pop("admin_state", None); context.user_data.pop("archive_product_id", None)
        await update.message.reply_text(f"✅ قیمت «{product['name']}» به {money(new_price)} تغییر کرد. سفارش‌های قبلی بدون تغییر ماندند.", reply_markup=persistent_admin_keyboard("content")); return

    if state == "vip_price_value":
        try:
            value = int(text_value.replace(",", "").replace("٬", "").replace("،", "").strip())
            if value <= 0:
                raise ValueError
        except (TypeError, ValueError):
            await update.message.reply_text("قیمت باید عددی مثبت و به تومان باشد.")
            return
        m = int(context.user_data.pop("vip_months"))
        if not 1 <= m <= 12:
            context.user_data.pop("admin_state", None)
            await update.message.reply_text("مدت پلن نامعتبر است؛ دوباره از منوی قیمت پلن‌های VIP انتخاب کنید.")
            return
        db.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"vip_{m}", str(value))
        )
        if m == 1:
            db.execute(
                "INSERT INTO settings(key,value) VALUES('vip_base_price',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(value),)
            )
            for plan_months in range(2, 13):
                recalculated = calculate_vip_plan_price(value, plan_months)
                db.execute(
                    "UPDATE settings SET value=? WHERE key=?",
                    (str(recalculated), f"vip_{plan_months}")
                )
            log_admin(update.effective_user.id, "vip_base_price_change",
                      f"base={value}; recalculated_months=2-12; ratio=legacy")
            db.commit()
            context.user_data.pop("admin_state", None)
            await update.message.reply_text(
                f"✅ قیمت پایه یک‌ماهه ثبت شد: {money(value)} تومان\n"
                "قیمت پلن‌های ۲ تا ۱۲ ماهه نیز طبق نسبت‌های قبلی خودکار به‌روزرسانی شدند. "
                "هر زمان بخواهید می‌توانید قیمت هر پلن را جداگانه ویرایش کنید.",
                reply_markup=persistent_admin_keyboard("admin")
            )
            return
        log_admin(update.effective_user.id, "vip_price_change",
                  f"months={m}, price={value}; manual_override=1")
        db.commit()
        context.user_data.pop("admin_state", None)
        await update.message.reply_text(
            f"✅ قیمت پلن {m} ماهه به‌صورت دستی ثبت شد: {money(value)} تومان.\n"
            "این قیمت تا زمان تغییر دوباره قیمت پایه یک‌ماهه حفظ می‌شود.",
            reply_markup=persistent_admin_keyboard("admin")
        )
        return

    if state == "series_episode_base_price_value":
        raw_value = text_value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).replace(",", "").replace("٬", "").strip()
        if not raw_value.isdigit() or int(raw_value) <= 0:
            await update.message.reply_text("قیمت پایه باید عددی مثبت و به تومان باشد.")
            return
        value = int(raw_value)
        rows = series_pricing_rows(auto_only=True)
        manual_count = int(db.execute(
            "SELECT COUNT(*) FROM products WHERE category='series' AND deleted_at IS NULL AND price_mode='manual'"
        ).fetchone()[0])
        eligible, skipped = [], []
        for row in rows:
            episode_count = series_pricing_count(row)
            if episode_count < 1:
                skipped.append(row)
            else:
                eligible.append((row, episode_count, episode_count * value))
        context.user_data["pending_series_episode_base_price"] = value
        context.user_data["admin_state"] = None
        lines = [
            "⚠️ پیش‌نمایش تغییر قیمت پایه هر قسمت",
            f"قیمت پایه فعلی: {money(get_series_episode_base_price())}",
            f"قیمت پایه پیشنهادی: {money(value)}",
            f"سریال‌های خودکار قابل به‌روزرسانی: {len(eligible)}",
            f"سریال‌های با قیمت دستی (بدون تغییر): {manual_count}",
            f"سریال‌های بدون تعداد قسمت معتبر (بدون تغییر): {len(skipped)}",
            "",
            "فهرست قیمت‌های پیشنهادی:",
        ]
        for row, episode_count, proposed in eligible:
            lines.append(f"• {row['name']} | {episode_count} قسمت × {money(value)} = {money(proposed)}")
        if skipped:
            lines.extend(["", "بدون تغییر به‌دلیل نداشتن تعداد قسمت معتبر:"])
            for row in skipped:
                lines.append(f"• {row['name']} | تعداد قسمت نامشخص")
        if not eligible:
            lines.append("هیچ سریال خودکاری برای به‌روزرسانی وجود ندارد.")
        report = "\n".join(lines)
        chunks, current = [], ""
        for line in report.splitlines():
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > 3500 and current:
                chunks.append(current); current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        for index, chunk in enumerate(chunks):
            await update.message.reply_text(
                chunk,
                reply_markup=(TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("✅ تأیید و اعمال قیمت پایه", callback_data="series_episode_base_price_confirm"),
                     InlineKeyboardButton("لغو", callback_data="series_episode_base_price_cancel")]
                ]) if index == len(chunks) - 1 else None)
            )
        return

    if state == "global_series_price_value":
        try:
            value = int(text_value.replace(",", "").replace("٬", ""))
            if value <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت باید عددی مثبت و به تومان باشد.")
            return
        db.execute(
            "INSERT INTO settings(key,value) VALUES('default_series_price',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(value),)
        )
        db.execute(
            "UPDATE products SET price=?,price_mode='manual' WHERE category='series' AND deleted_at IS NULL",
            (value,)
        )
        changed = db.execute(
            "SELECT changes() AS n"
        ).fetchone()["n"]
        log_admin(update.effective_user.id, "global_series_price_change", f"price={value}; updated_series={changed}")
        db.commit()
        context.user_data.pop("admin_state", None)
        await update.message.reply_text(
            f"✅ قیمت یکسان همه سریال‌ها روی {money(value)} تومان تنظیم شد.\n"
            f"تعداد سریال‌های به‌روزشده: {changed}\n"
            "از این پس سریال‌های جدید نیز با همین قیمت ثبت می‌شوند. سفارش‌های قبلی و مبلغ پرداخت‌های قبلی تغییر نکردند.",
            reply_markup=persistent_admin_keyboard("admin")
        )
        return

    if state == "single_series_price_value":
        try:
            value = int(text_value.replace(",", "").replace("٬", "").strip())
            if value <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت باید عددی مثبت و به تومان باشد. دوباره وارد کنید.")
            return
        series_id = context.user_data.get("selected_series_price_id")
        series = db.execute(
            "SELECT id,name,price FROM products "
            "WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (series_id,),
        ).fetchone()
        if not series:
            clear_transient_flow_state(context)
            await update.message.reply_text(
                "سریال انتخاب‌شده دیگر فعال نیست؛ دوباره از فهرست قیمت‌ها انتخاب کنید.",
                reply_markup=persistent_admin_keyboard("admin"),
            )
            return
        context.user_data["pending_series_price_id"] = series_id
        context.user_data["pending_series_price_value"] = value
        context.user_data["admin_state"] = "confirm_single_series_price"
        await update.message.reply_text(
            f"⚠️ تأیید تغییر قیمت\n"
            f"سریال: {series['name']}\n"
            f"قیمت فعلی: {money(series['price'])}\n"
            f"قیمت جدید: {money(value)}\n\n"
            "فقط قیمت همین سریال تغییر می‌کند. برای اجرا «تأیید» و برای لغو، دکمه بازگشت را بزنید.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if state == "confirm_single_series_price":
        if text_value not in ("تأیید", "تایید", "بله"):
            await update.message.reply_text("برای ثبت قیمت، دقیقاً «تأیید» را بفرستید یا با دکمه بازگشت لغو کنید.")
            return
        series_id = context.user_data.get("pending_series_price_id")
        value = context.user_data.get("pending_series_price_value")
        series = db.execute(
            "SELECT name FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (series_id,),
        ).fetchone()
        if not series:
            clear_transient_flow_state(context)
            await update.message.reply_text(
                "سریال برای تغییر قیمت پیدا نشد یا دیگر فعال نیست؛ هیچ تغییری انجام نشد.",
                reply_markup=persistent_admin_keyboard("admin"),
            )
            return
        db.execute(
            "UPDATE products SET price=?,price_mode='manual' WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (value, series_id),
        )
        changed = db.execute("SELECT changes() AS n").fetchone()["n"]
        if changed != 1:
            db.rollback()
            clear_transient_flow_state(context)
            await update.message.reply_text(
                "تغییر قیمت انجام نشد؛ لطفاً دوباره فهرست قیمت‌ها را باز کنید.",
                reply_markup=persistent_admin_keyboard("admin"),
            )
            return
        log_admin(update.effective_user.id, "single_series_price_change", f"series_id={series_id}; price={value}")
        db.commit()
        series_name = series["name"]
        clear_transient_flow_state(context)
        await update.message.reply_text(
            f"✅ قیمت سریال «{series_name}» فقط به {money(value)} تغییر کرد.\n"
            "قیمت سایر سریال‌ها و سفارش‌های قبلی بدون تغییر ماند.",
            reply_markup=persistent_admin_keyboard("admin"),
        )
        return

    if state in ("bulk_price_value", "selected_price_value"):
        try: value=int(text_value.replace(",","")); assert value>0
        except Exception:
            await update.message.reply_text("قیمت باید عددی مثبت باشد."); return
        if state=="bulk_price_value":
            cat=context.user_data['bulk_category']; rows=db.execute("SELECT id FROM products WHERE category=? AND active=1",(cat,)).fetchall(); ids=[r['id'] for r in rows]
        else: ids=context.user_data.get('price_selection',[]); cat=context.user_data.get('price_category','')
        if not ids:
            clear_transient_flow_state(context); await update.message.reply_text("مورد فعالی برای تغییر قیمت پیدا نشد.", reply_markup=persistent_admin_keyboard("admin")); return
        context.user_data['pending_price_ids']=ids; context.user_data['pending_price_value']=value; context.user_data['admin_state']='confirm_bulk_price'
        await update.message.reply_text(f"⚠️ تأیید تغییر قیمت\nتعداد: {len(ids)}\nقیمت جدید برای هر مورد: {money(value)}\nبرای اجرا «تأیید» و برای لغو، دکمه بازگشت یا /cancel را بفرستید.",
                                        reply_markup=persistent_back_only_keyboard())
        return

    if state == "confirm_bulk_price":
        if text_value not in ("تأیید","تایید","بله"):
            await update.message.reply_text("برای اجرای تغییر دقیقاً «تأیید» را بفرستید یا /cancel کنید."); return
        ids=context.user_data['pending_price_ids']; value=context.user_data['pending_price_value']
        db.executemany("UPDATE products SET price=?,price_mode=CASE WHEN category='series' THEN 'manual' ELSE price_mode END WHERE id=?",[(value,pid) for pid in ids]); log_admin(update.effective_user.id,"bulk_price_change",f"ids={ids}, price={value}; series_price_mode=manual"); db.commit(); clear_transient_flow_state(context)
        await update.message.reply_text(f"✅ قیمت {len(ids)} مورد به {money(value)} تغییر کرد. سفارش‌های قبلی بدون تغییر ماندند.", reply_markup=persistent_admin_keyboard("admin")); return

    if state == "manual_user_id":
        try: user_id=int(text_value)
        except ValueError:
            await update.message.reply_text("شناسه باید عددی باشد."); return
        context.user_data['manual_user_id']=user_id; context.user_data['admin_state']='manual_months'
        await update.message.reply_text("مدت اشتراک را به ماه (۱ تا ۱۲) بفرستید. برای لغو و بازگشت به منوی مشتریان، دکمه بازگشت پایین را بزنید.",
                                        reply_markup=persistent_back_only_keyboard()); return

    if state == "manual_months":
        try: months=int(text_value); assert 1<=months<=12
        except Exception:
            await update.message.reply_text("مدت باید عددی بین ۱ تا ۱۲ باشد."); return
        user_id=context.user_data['manual_user_id']; current=now(); sub=db.execute("SELECT * FROM subscriptions WHERE user_id=?",(user_id,)).fetchone()
        if sub and parse_date(sub['end_date'])>current:
            start=parse_date(sub['start_date']); end=add_calendar_months(parse_date(sub['end_date']),months)
        else:
            start=current; end=add_calendar_months(start,months)
        db.execute("INSERT INTO subscriptions(user_id,start_date,end_date,status) VALUES(?,?,?,'active') ON CONFLICT(user_id) DO UPDATE SET start_date=excluded.start_date,end_date=excluded.end_date,status='active'",(user_id,stamp(start),stamp(end)))
        quota_period_start = parse_date(sub["end_date"]) if sub and parse_date(sub["end_date"]) > current else start
        record_vip_subscription_period(user_id, quota_period_start, end, months, "manual_v2")
        log_admin(update.effective_user.id,"manual_vip_grant",f"user={user_id}, months={months}, end={stamp(end)}"); db.commit(); clear_transient_flow_state(context)
        invite_text=''
        if CHANNEL_ID:
            try:
                link=await context.bot.create_chat_invite_link(chat_id=CHANNEL_ID,member_limit=1,expire_date=now()+timedelta(days=1)); invite_text=f"\nلینک ورود یک‌بارمصرف: {link.invite_link}"
            except Exception:
                log.exception("Optional manual VIP invite creation failed")
                invite_text="\n(لینک کانال صادر نشد؛ دسترسی محتوایی از طریق همین ربات فعال است.)"
        try:
            await context.bot.send_message(user_id,f"✅ اشتراک VIP شما به‌صورت دستی فعال/تمدید شد تا {format_jalali_date(end)}.{invite_text}\nلینک اختصاصی سریال‌های فعال در ادامه ارسال می‌شود.")
        except Exception:
            log.exception("Manual VIP activation notice failed user=%s", user_id)
        await deliver_catalog_to_vip(context, user_id)
        await update.message.reply_text(f"✅ اشتراک کاربر {user_id} تا {format_jalali_date(end)} ثبت شد.{invite_text}"); return

    if state == "archive_edit_episode_number":
        episode_id = context.user_data.get("archive_edit_episode_id")
        try:
            requested = int(text_value.strip().replace("٬", "").replace(",", ""))
            if requested < 1 or requested > 9999:
                raise ValueError
        except (TypeError, ValueError):
            await update.message.reply_text("شماره قسمت باید عددی بین ۱ تا ۹۹۹۹ باشد.")
            return
        episode = db.execute("SELECT id,parent_id,episode_number FROM products WHERE id=? AND category='episode' AND deleted_at IS NULL", (episode_id,)).fetchone()
        if not episode:
            context.user_data.pop("archive_edit_episode_id", None)
            context.user_data["admin_state"] = None
            await update.message.reply_text("قسمت دیگر در آرشیو موجود نیست؛ تغییری انجام نشد.")
            return
        conflict = db.execute("SELECT id,episode_number FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL AND episode_number=? AND id<>? LIMIT 1", (episode["parent_id"], requested, episode_id)).fetchone()
        if conflict and int(episode["episode_number"] or 0) <= 0:
            await update.message.reply_text(f"قسمت {requested:02d} قبلاً اشغال است؛ فایل محفوظ باقی ماند. شماره دیگری وارد کنید.")
            return
        try:
            db.execute("BEGIN IMMEDIATE")
            old_number = int(episode["episode_number"] or 0)
            if conflict and old_number > 0:
                db.execute("UPDATE products SET episode_number=-2000000 WHERE id=?", (int(episode_id),))
                db.execute("UPDATE products SET episode_number=? WHERE id=?", (old_number, int(conflict["id"])))
            # A pending upload has no valid old slot: assign it without swapping.
            db.execute("UPDATE products SET episode_number=?,name=?,active=1,published_at=COALESCE(published_at,?) WHERE id=?",
                       (requested, str(requested) if old_number <= 0 else episode["name"], stamp(), int(episode_id)))
            log_admin(update.effective_user.id, "edit_episode_number", f"episode_id={episode_id}; old={old_number}; new={requested}; swapped={int(conflict['id']) if conflict and old_number > 0 else 'no'}")
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Episode number edit failed episode_id=%s", episode_id)
            await update.message.reply_text("تغییر شماره انجام نشد؛ اطلاعات قبلی حفظ شد.")
            return
        parent_id = int(context.user_data.get("archive_edit_episode_parent_id") or episode["parent_id"] or 0)
        context.user_data.pop("archive_edit_episode_id", None)
        context.user_data.pop("archive_edit_episode_parent_id", None)
        context.user_data["admin_state"] = None
        if conflict:
            await update.message.reply_text(f"شماره قسمت‌ها جابه‌جا شد: این قسمت {requested} و قسمت دیگر {old_number}. نام‌ها، فایل‌ها و سوابق هر دو قسمت حفظ شدند.")
        else:
            await update.message.reply_text(f"شماره قسمت با موفقیت از {old_number} به {requested} تغییر کرد. نام، فایل و سوابق حفظ شدند.")
        if parent_id:
            await dispatch_bottom_action(update, context, f"archive_open_{parent_id}")
        return

    if state == "episode_batch_edit_name":
        state_data = context.user_data.get("episode_batch_state")
        target_index = context.user_data.get("episode_batch_edit_name_index")
        target = next((x for x in (state_data or {}).get("combined", [])
                       if x.get("kind") == "new" and int(x.get("batch_index", -1)) == int(target_index if target_index is not None else -1)), None)
        new_name = str(text_value or "").strip()
        if not target:
            context.user_data["admin_state"] = None
            context.user_data.pop("episode_batch_edit_name_index", None)
            await update.message.reply_text("فایل موردنظر در پیش‌نمایش پیدا نشد؛ نام ذخیره نشد.")
            return
        if not new_name or len(new_name) > 180:
            await update.message.reply_text("نام قسمت نباید خالی باشد و حداکثر ۱۸۰ نویسه است. دوباره نام را بفرستید.")
            return
        target["episode_name"] = new_name
        context.user_data["admin_state"] = None
        context.user_data.pop("episode_batch_edit_name_index", None)
        preview_text, preview_markup = _episode_batch_preview(state_data)
        await update.message.reply_text("✅ نام قسمت ثبت شد.\n\n" + preview_text, reply_markup=preview_markup)
        return

    if state in ("episode_batch_edit_number", "episode_batch_edit_existing_number"):
        state_data = context.user_data.get("episode_batch_state")
        is_existing_edit = state == "episode_batch_edit_existing_number"
        try:
            requested_number = int(text_value.strip().replace("٬", "").replace(",", ""))
            if not state_data or requested_number < 1:
                raise ValueError
        except (TypeError, ValueError):
            await update.message.reply_text("شماره باید یک عدد مثبت باشد. دوباره وارد کنید.")
            return
        combined = state_data["combined"]
        if is_existing_edit:
            target_id = context.user_data.get("episode_batch_edit_existing_id")
            selected_index = next((i for i, item in enumerate(combined)
                                   if item.get("kind") == "existing" and int(item.get("id", -1)) == int(target_id or -1)), None)
        else:
            target_index = context.user_data.get("episode_batch_edit_index")
            selected_index = next((i for i, item in enumerate(combined)
                                   if item.get("kind") == "new" and item.get("batch_index") == target_index), None)
        if selected_index is None:
            context.user_data["admin_state"] = None
            context.user_data.pop("episode_batch_edit_index", None)
            context.user_data.pop("episode_batch_edit_existing_id", None)
            await update.message.reply_text("فایل موردنظر در پیش‌نمایش پیدا نشد؛ هیچ تغییری ذخیره نشد.")
            return
        if requested_number > len(combined):
            await update.message.reply_text(f"برای حفظ شماره‌گذاری پیوسته، شماره باید بین ۱ تا {len(combined)} باشد. دوباره وارد کنید.")
            return
        # Move the selected row to the requested position, preserving all other
        # relative order, then assign a collision-free contiguous sequence 1..N.
        selected = combined.pop(selected_index)
        combined.insert(requested_number - 1, selected)
        for number, item in enumerate(combined, start=1):
            item["new_number"] = number
        existing_numbers = {int(item["id"]): int(item["new_number"])
                            for item in combined if item.get("kind") == "existing"}
        for duplicate in combined:
            if duplicate.get("kind") == "duplicate" and duplicate.get("existing_id") is not None:
                duplicate["existing_number"] = existing_numbers.get(int(duplicate["existing_id"]), duplicate.get("existing_number", 0))
        state_data["combined"] = combined
        context.user_data["admin_state"] = None
        context.user_data.pop("episode_batch_edit_index", None)
        context.user_data.pop("episode_batch_edit_existing_id", None)
        preview_text, preview_markup = _episode_batch_preview(state_data)
        await update.message.reply_text(preview_text, reply_markup=preview_markup)
        return

    if state == "episode_number":
        try:
            requested_number = int(text_value.strip().replace("٬", "").replace(",", ""))
            if requested_number < 1 or requested_number > 9999:
                raise ValueError
        except ValueError:
            await update.message.reply_text("شماره قسمت باید عددی بین ۱ تا ۹۹۹۹ باشد. دوباره وارد کنید.")
            return
        parent_id = context.user_data.get("pending_parent_series")
        parent = db.execute(
            "SELECT id,name FROM products WHERE id=? AND category='series' AND active=1 AND deleted_at IS NULL",
            (parent_id,),
        ).fetchone()
        if not parent:
            clear_transient_flow_state(context)
            await update.message.reply_text("سریال انتخاب‌شده پیدا نشد؛ عملیات لغو شد.", reply_markup=persistent_admin_keyboard("admin"))
            return
        max_number = db.execute(
            "SELECT COALESCE(MAX(episode_number),0) FROM products WHERE parent_id=? AND category='episode'",
            (parent_id,),
        ).fetchone()[0]
        if requested_number > max_number + 1:
            await update.message.reply_text(
                f"برای جلوگیری از ایجاد جای خالی، شماره باید بین ۱ تا {max_number + 1} باشد. دوباره وارد کنید."
            )
            return
        context.user_data["pending_episode_number"] = requested_number
        context.user_data["admin_state"] = "product_file"
        await update.message.reply_text(
            f"شماره قسمت انتخاب شد: {requested_number:02d} از سریال «{parent['name']}».\n"
            "اکنون فایل ویدئویی را ارسال کنید. اگر این شماره از قبل وجود داشته باشد، قسمت‌های قبلی از این شماره به بعد یک ردیف جابه‌جا می‌شوند.",
            reply_markup=persistent_back_only_keyboard(),
        )
        return

    if state == "new_name":
        if not text_value:
            await update.message.reply_text("نام خالی است؛ دوباره بفرستید.")
            return
        kind = context.user_data.get("new_kind")
        if kind == "series":
            duplicate = _find_duplicate_series(text_value)
            if duplicate:
                await update_series_flow_prompt(
                    update, context,
                    f"⚠️ این نام قبلاً برای سریال «{duplicate['name']}» ثبت شده است.\\n"
                    "لطفاً نام دیگری وارد کنید؛ هنوز هیچ سریال یا فایلی ثبت نشده است.",
                    reply_markup=TelegramInlineKeyboardMarkup([
                        [InlineKeyboardButton("🔙 بازگشت به مدیریت سریال‌ها", callback_data="admin_sec_series")],
                        [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                    ])
                )
                context.user_data["admin_state"] = "new_name"
                return
        context.user_data["new_product_name"] = text_value
        if kind != "series":
            clear_transient_flow_state(context)
            await update.message.reply_text("ثبت محتوا فقط برای سریال و قسمت‌های آن فعال است.",
                                            reply_markup=persistent_admin_keyboard("admin"))
            return
        if kind == "series":
            context.user_data["admin_state"] = "new_series_episode_count"
            await update_series_flow_prompt(
                update, context,
                f"تعداد کل قسمت‌های این سریال را وارد کنید. قیمت پیشنهادی بر اساس قیمت پایه فعلی هر قسمت ({money(get_series_episode_base_price())}) محاسبه می‌شود.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به نام سریال", callback_data="series_name_prompt")],
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                    [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                ]))
            return
        context.user_data["admin_state"] = "new_price"
        await update.message.reply_text("قیمت را فقط به عدد مثبت و به تومان بفرستید. برای لغو، دکمه بازگشت را بزنید.",
                                        reply_markup=persistent_back_only_keyboard())
        return

    if state == "new_series_episode_count":
        raw_count = text_value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).replace(",", "").replace("٬", "").strip()
        if not raw_count.isdigit() or not 1 <= int(raw_count) <= 1000:
            await update.message.reply_text("تعداد قسمت باید عددی بین ۱ تا ۱۰۰۰ باشد.")
            return
        count = int(raw_count)
        context.user_data["new_series_episode_count"] = count
        proposed = count * 1500
        await update_series_flow_prompt(
            update, context,
            f"تعداد قسمت‌ها: {count}\nقیمت پیشنهادی خودکار: {money(proposed)} تومان\n\nقیمت خودکار تأیید می‌شود یا قیمت دستی وارد می‌کنید؟",
            reply_markup=TelegramInlineKeyboardMarkup([
                [InlineKeyboardButton("✅ تأیید قیمت خودکار", callback_data="series_price_auto")],
                [InlineKeyboardButton("✏️ تعیین قیمت دستی", callback_data="series_price_manual")],
                [InlineKeyboardButton("🔙 بازگشت به تعداد قسمت‌ها", callback_data="series_episode_count_prompt")],
                [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
            ]))
        return

    if state == "new_series_manual_price":
        raw_price = text_value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")).replace(",", "").replace("٬", "").strip()
        if not raw_price.isdigit() or int(raw_price) <= 0:
            await update.message.reply_text("قیمت باید عددی مثبت و به تومان باشد.")
            return
        name = context.user_data.get("new_product_name")
        count = int(context.user_data.get("new_series_episode_count") or 0)
        if not name or count < 1:
            clear_transient_flow_state(context)
            await update.message.reply_text("اطلاعات سریال ناقص است؛ لطفاً دوباره شروع کنید.", reply_markup=persistent_admin_keyboard("admin"))
            return
        duplicate = _find_duplicate_series(name)
        if duplicate:
            await update_series_flow_prompt(
                update, context,
                f"⚠️ سریال «{duplicate['name']}» قبلاً ثبت شده است؛ ثبت مجدد انجام نشد.",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("🔙 بازگشت به نام سریال", callback_data="series_name_prompt")],
                    [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                ])
            )
            context.user_data["admin_state"] = "new_name"
            return
        price = int(raw_price)
        cur = db.execute("INSERT INTO products(name,category,price,planned_episode_count,published_at,price_mode) VALUES(?,?,?,?,?,'manual')", (name, "series", price, count, stamp()))
        set_series_ongoing(int(cur.lastrowid), update.effective_user.id)
        log_admin(update.effective_user.id, "new_series_manual_price", f"series_id={int(cur.lastrowid)}; price={price}; planned_count={count}")
        db.commit()
        await deliver_new_content_to_active_vips(context, int(cur.lastrowid))
        await update_series_flow_prompt(update, context, f"✅ سریال ثبت شد.\nتعداد قسمت برنامه‌ریزی‌شده: {count}\nقیمت دستی ثبت‌شده: {money(price)} تومان.",
                                        reply_markup=TelegramInlineKeyboardMarkup([
                                            [InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")],
                                            [InlineKeyboardButton("🏠 منوی اصلی", callback_data="home")],
                                        ]))
        clear_transient_flow_state(context)
        return

    if state == "new_price":
        try:
            price = int(text_value.replace(",", ""))
            if price <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت باید عددی مثبت و بزرگ‌تر از صفر باشد.")
            return
        kind = context.user_data.get("new_kind")
        parent = context.user_data.get("parent_series")
        if not parent and kind != "series":
            clear_transient_flow_state(context)
            await update.message.reply_text("ثبت محتوا فقط برای سریال و قسمت‌های آن فعال است.",
                                            reply_markup=persistent_admin_keyboard("admin"))
            return
        category = "episode" if parent else "series"
        cur = db.execute(
            "INSERT INTO products(name,category,price,parent_id,price_mode) VALUES(?,?,?,?,?)",
            (context.user_data["new_product_name"], category, price, parent, "manual" if category == "series" else "auto")
        )
        if category == "series":
            set_series_ongoing(int(cur.lastrowid), update.effective_user.id)
        db.commit()
        # No external metadata, poster, or synopsis lookup is performed.
        context.user_data["pending_file_product"] = cur.lastrowid
        context.user_data["admin_state"] = "product_file"
        await update.message.reply_text("اکنون فایل ویدئویی یا فایل به‌صورت Document را ارسال کنید. برای لغو، دکمه بازگشت را بزنید.",
                                        reply_markup=persistent_back_only_keyboard())
        return

    if state == "price_months":
        if text_value not in ("3", "6", "12"):
            await update.message.reply_text("فقط 3 یا 6 یا 12 را بفرستید.")
            return
        context.user_data["price_months"] = int(text_value)
        context.user_data["admin_state"] = "price_value"
        await update.message.reply_text("قیمت جدید را به تومان و فقط به عدد بفرستید. برای لغو، دکمه بازگشت را بزنید.",
                                        reply_markup=persistent_back_only_keyboard())
        return

    if state == "price_value":
        try:
            value = int(text_value.replace(",", "").replace("٬", ""))
            if value <= 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت باید عددی مثبت و به تومان باشد.")
            return
        months = context.user_data.pop("price_months")
        db.execute("UPDATE settings SET value=? WHERE key=?", (str(value), f"vip_{months}"))
        db.commit()
        clear_transient_flow_state(context)
        await update.message.reply_text(f"قیمت اشتراک {months} ماهه به {money(value)} تغییر کرد.", reply_markup=persistent_admin_keyboard("admin"))
        return


_LAST_ERROR_NOTICE = {}


async def on_error(update, context):
    """Log every unhandled handler error; tell an admin sender (rate-limited) instead of failing silently."""
    log.error("Unhandled exception while processing an update", exc_info=context.error)
    try:
        if type(context.error).__name__ in ("NetworkError", "TimedOut", "RetryAfter", "Conflict"):
            return
        user = getattr(update, "effective_user", None)
        message = getattr(update, "effective_message", None)
        if user is None or message is None or not is_admin(user.id):
            return
        now = asyncio.get_running_loop().time()
        last_notice = _LAST_ERROR_NOTICE.get(user.id)
        if last_notice is not None and now - last_notice < 30:
            return
        _LAST_ERROR_NOTICE[user.id] = now
        await message.reply_text(
            "⚠️ پردازش آخرین پیام با خطا روبه‌رو شد و در لاگ ثبت شد. "
            "اگر فایل ارسال می‌کردید، وضعیت صف را با «به‌روزرسانی وضعیت» بررسی کنید.")
    except Exception:
        log.exception("Error handler failed")


async def admin_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sender_id = update.effective_user.id
    _BOTTOM_NAV_ADMIN.set(is_admin(sender_id))
    if not is_admin(sender_id):
        log.info("admin_media ignored: sender %s is not an admin", sender_id)
        return
    msg = update.message
    log.info(
        "admin_media received: user=%s chat=%s message=%s media_group_id=%s "
        "state=%s video=%s document=%s document_mime=%s document_name=%r",
        sender_id, msg.chat_id, msg.message_id,
        getattr(msg, "media_group_id", None),
        context.user_data.get("admin_state"),
        bool(msg.video), bool(msg.document),
        getattr(msg.document, "mime_type", None),
        getattr(msg.document, "file_name", None),
    )
    if context.user_data.get("awaiting_db_restore_upload"):
        if not msg.document:
            await msg.reply_text("برای بازیابی فقط فایل پشتیبان SQLite را به‌صورت سند ارسال کنید.")
            return
        file_name = str(msg.document.file_name or "").lower()
        if not file_name.endswith((".db", ".sqlite", ".sqlite3")) or int(msg.document.file_size or 0) > 50 * 1024 * 1024:
            await msg.reply_text("فایل باید با پسوند .db، .sqlite یا .sqlite3 باشد و حداکثر ۵۰ مگابایت حجم داشته باشد.")
            return
        restore_path = f"{DB_PATH}.restore-{secrets.token_hex(8)}.sqlite3"
        try:
            telegram_file = await context.bot.get_file(msg.document.file_id)
            await telegram_file.download_to_drive(custom_path=restore_path)
            candidate = sqlite3.connect(restore_path)
            integrity = candidate.execute("PRAGMA integrity_check").fetchone()
            tables = {row[0] for row in candidate.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            candidate.close()
            required = {"users", "products", "orders", "subscriptions", "admin_logs"}
            if not integrity or integrity[0] != "ok" or not required.issubset(tables):
                raise ValueError("ساختار یا سلامت پایگاه داده معتبر نیست.")
            context.user_data["pending_db_restore_path"] = restore_path
            context.user_data["awaiting_db_restore_upload"] = False
            await msg.reply_text(
                "⚠️ فایل پشتیبان سالم است. با تأیید، اطلاعات فعلی پایگاه داده با این نسخه جایگزین می‌شود. "
                "پیش از جایگزینی یک نسخه ایمنی از پایگاه داده فعلی تهیه خواهد شد. آیا ادامه می‌دهید؟",
                reply_markup=TelegramInlineKeyboardMarkup([
                    [InlineKeyboardButton("♻️ تأیید و بازیابی", callback_data="admin_restore_confirm")],
                    [InlineKeyboardButton("لغو", callback_data="admin")],
                ])
            )
        except Exception:
            log.exception("Uploaded database backup validation failed")
            try:
                if os.path.exists(restore_path):
                    os.remove(restore_path)
            except OSError:
                pass
            await msg.reply_text("فایل پشتیبان قابل تأیید نیست؛ پایگاه داده فعلی تغییری نکرد.")
        return
    # Intercept the independent upload state before legacy batch auto-recovery.
    if context.user_data.get("admin_state") == "ind_upload_collect":
        session_id = context.user_data.get("ind_upload_session_id")
        session = db.execute(
            "SELECT * FROM independent_upload_sessions WHERE id=? AND admin_id=? AND status='collecting'",
            (int(session_id or 0), sender_id),
        ).fetchone()
        if not session:
            context.user_data["admin_state"] = None
            context.user_data.pop("ind_upload_session_id", None)
            await msg.reply_text("صف آپلود جدید پیدا نشد؛ از منوی «آپلود فایل» دوباره شروع کنید.")
            return
        if not (msg.video or msg.document):
            await msg.reply_text("فایل را به‌صورت ویدئو یا سند ارسال کنید.")
            return
        file_id, file_type, file_unique_id, file_name = _media_identity(msg)
        already = db.execute(
            "SELECT 1 FROM independent_upload_items WHERE session_id=? AND source_chat_id=? AND source_message_id=?",
            (int(session["id"]), int(msg.chat_id), int(msg.message_id)),
        ).fetchone()
        if already:
            return
        # Independent upload duplicate checks are identity-based only.
        # Inactive legacy placeholders and matching filenames must never block
        # a slot that _episode_missing_slots reported as empty.
        duplicate = db.execute(
            "SELECT id,episode_number,name,file_name,active,file_id,file_unique_id "
            "FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL "
            "AND active=1 AND file_id IS NOT NULL AND "
            "((? IS NOT NULL AND file_unique_id=?) OR (? IS NOT NULL AND file_id=?)) "
            "ORDER BY id LIMIT 1",
            (int(session["parent_id"]), file_unique_id, file_unique_id, file_id, file_id),
        ).fetchone()
        if duplicate:
            duplicate = dict(duplicate)
        else:
            duplicate = None
        if not duplicate:
            duplicate_row = db.execute(
                "SELECT id,file_name FROM independent_upload_items WHERE session_id=? "
                "AND ((? IS NOT NULL AND file_unique_id=?) OR (? IS NOT NULL AND file_id=?)) "
                "LIMIT 1",
                (int(session["id"]), file_unique_id, file_unique_id, file_id, file_id),
            ).fetchone()
            if duplicate_row:
                duplicate = {"id": None, "file_name": duplicate_row["file_name"],
                             "name": "همان فایل قبلاً در همین صف دریافت شده"}
        selected_numbers = _ind_upload_parse_numbers(session["selected_numbers"])
        accepted_rows = db.execute(
            "SELECT episode_number FROM independent_upload_items WHERE session_id=? AND status='accepted'",
            (int(session["id"]),),
        ).fetchall()
        used_numbers = [int(row[0]) for row in accepted_rows if row[0] is not None]
        accepted_count = len(used_numbers)
        number, item_status, reason = _ind_upload_classify_number(
            file_name, selected_numbers, used_numbers,
            int(session["expected_count"]), accepted_count
        )
        if duplicate:
            item_status, number = "duplicate", None
            reason = "این فایل یا نام آن قبلاً در آرشیو یا صف قدیمی همین سریال ثبت شده است."
        db.execute(
            "INSERT OR IGNORE INTO independent_upload_items(session_id,episode_number,file_id,file_type,file_unique_id,file_name,source_chat_id,source_message_id,status,note) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (int(session["id"]), number, file_id, file_type, file_unique_id, file_name,
             int(msg.chat_id), int(msg.message_id), item_status, reason),
        )
        db.execute("UPDATE independent_upload_sessions SET updated_at=? WHERE id=?", (stamp(), int(session["id"])))
        db.commit()
        await _ind_upload_render_status(context.bot, int(session["id"]))
        return

    active_batch = context.user_data.get("episode_batch_collect")
    active_session = None
    if active_batch and active_batch.get("session_id"):
        active_session = db.execute(
            "SELECT id FROM episode_batch_sessions WHERE id=? AND status='collecting'",
            (int(active_batch["session_id"]),)
        ).fetchone()
    # user_data is only a cache: it can be cleared by a restart, persistence
    # reset, or another handler. Recover the owner's latest collecting upload
    # directly from SQLite so incoming files cannot silently fall through.
    if not active_session:
        restored_batch = _load_episode_batch_collecting()
        if restored_batch:
            active_batch = restored_batch
            context.user_data["episode_batch_collect"] = restored_batch
            active_session = {"id": restored_batch["session_id"]}
        else:
            open_sessions = db.execute(
                "SELECT COUNT(*) FROM episode_batch_sessions s "
                "JOIN products p ON p.id=s.parent_id "
                "WHERE s.status='collecting' AND p.category='series' "
                "AND p.active=1 AND p.deleted_at IS NULL"
            ).fetchone()[0]
            if int(open_sessions or 0) > 1:
                await msg.reply_text(
                    "چند صف آپلود نیمه‌تمام در پنل مدیریت وجود دارد. برای جلوگیری از ثبت فایل در سریال اشتباه، "
                    "ابتدا سریال موردنظر را از بخش افزودن قسمت انتخاب و صف مربوطه را با دکمه «ادامه صف» باز کنید."
                )
                return
    if active_session:
        context.user_data["admin_state"] = "episode_batch_collect"
    if not admin_can_text_state(update.effective_user.id, context.user_data.get("admin_state")):
        await update.message.reply_text("سطح دسترسی شما اجازه بارگذاری این فایل را نمی‌دهد.")
        return
    if context.user_data.get("admin_state") == "episode_batch_collect":
        collecting = context.user_data.get("episode_batch_collect")
        if not collecting:
            await msg.reply_text("مرحله دریافت فایل‌ها پیدا نشد؛ از پنل دوباره افزودن قسمت را شروع کنید.")
            return
        # In this admin-only episode-upload state, every Telegram document is
        # accepted as an episode file, regardless of extension or MIME label.
        is_video_doc = bool(msg.document)
        if msg.video or is_video_doc:
            file_id, file_type, file_unique_id, file_name = _media_identity(msg)
        else:
            await msg.reply_text("این فایل به‌عنوان ویدئو شناسایی نشد. ویدئو را با گزینه ارسال به‌صورت فایل/سند بفرستید.")
            return
        episode_number = _episode_filename_number(file_name)
        items = collecting.setdefault("items", [])
        if any(int(item["message_id"]) == int(msg.message_id) for item in items):
            return
        duplicate = _find_episode_duplicate(
            int(collecting.get("parent_id")), file_id, file_unique_id, file_name)
        if not duplicate:
            wanted_name = _normalize_episode_filename(file_name)
            duplicate = next((item for item in items
                              if ((file_unique_id and item.get("file_unique_id") == file_unique_id)
                                  or (file_id and item.get("file_id") == file_id)
                                  or (wanted_name and _normalize_episode_filename(item.get("file_name")) == wanted_name))), None)
            if duplicate:
                duplicate = {"file_name": duplicate.get("file_name"), "name": "فایل در همین نوبت آپلود"}
        if duplicate:
            await msg.reply_text(
                f"⚠️ نام یا شناسهٔ این فایل قبلاً در آرشیو یا صف همین سریال وجود دارد.\n"
                f"نام ثبت‌شده: {duplicate.get('file_name') or duplicate.get('name') or 'نامشخص'}\n"
                "این فایل دوباره دریافت و ذخیره نشد.")
            try:
                await context.bot.delete_message(chat_id=msg.chat_id, message_id=msg.message_id)
            except Exception as exc:
                log.warning("Could not delete duplicate incoming batch upload message: %s", exc)
            return
        expected_count = int(collecting.get("expected_count", 1))
        if len(items) >= expected_count:
            await msg.reply_text("تعداد فایل‌های مورد انتظار کامل شده است؛ این فایل اضافه دریافت نشد. پیش‌نمایش را بررسی کنید.")
            return
        # Persist first. Do not mutate the in-memory queue until SQLite confirms
        # the source message is present; otherwise a failed insert can make a
        # retry look like a duplicate and inflate the apparent received count.
        session_id = collecting.get("session_id")
        if not session_id:
            log.error("Episode batch upload has no session_id (message=%s)", msg.message_id)
            await msg.reply_text("⚠️ شناسه صف دریافت پیدا نشد؛ از پنل مدیریت صف را دوباره انتخاب کنید.")
            return
        try:
            # Lock and validate the queue in the same transaction as the insert.
            # This prevents a stale admin screen from writing into a cancelled
            # or otherwise closed session.
            db.execute("BEGIN IMMEDIATE")
            valid_session = db.execute(
                "SELECT id,expected_count FROM episode_batch_sessions "
                "WHERE id=? AND parent_id=? AND status='collecting'",
                (int(session_id), int(collecting.get("parent_id")))
            ).fetchone()
            if not valid_session:
                db.rollback()
                await msg.reply_text("⚠️ این صف دیگر فعال نیست؛ از پنل مدیریت صف صحیح را دوباره انتخاب کنید.")
                return
            already_saved = db.execute(
                "SELECT 1 FROM episode_batch_items WHERE session_id=? AND source_chat_id=? AND source_message_id=?",
                (int(session_id), int(msg.chat_id), int(msg.message_id))
            ).fetchone()
            current_count = db.execute(
                "SELECT COUNT(*) FROM episode_batch_items WHERE session_id=?", (int(session_id),)
            ).fetchone()[0]
            if not already_saved and int(current_count) >= int(valid_session["expected_count"]):
                db.rollback()
                await msg.reply_text("تعداد فایل‌های مورد انتظار کامل شده است؛ این فایل اضافه دریافت نشد. پیش‌نمایش را بررسی کنید.")
                return
            inserted = db.execute(
                "INSERT OR IGNORE INTO episode_batch_items(session_id,file_id,file_type,source_chat_id,source_message_id,file_unique_id,file_name) "
                "VALUES(?,?,?,?,?,?,?)",
                (session_id, file_id, file_type, msg.chat_id, msg.message_id, file_unique_id, file_name)
            ).rowcount
            if not inserted and not db.execute(
                "SELECT 1 FROM episode_batch_items WHERE session_id=? AND source_chat_id=? AND source_message_id=?",
                (session_id, msg.chat_id, msg.message_id)
            ).fetchone():
                db.rollback()
                log.error("Episode batch file was NOT stored (session=%s message=%s file_id=%r type=%r)",
                          session_id, msg.message_id, file_id, file_type)
                await msg.reply_text("⚠️ ذخیرهٔ این فایل در صف ناموفق بود و شمارش نشد؛ لطفاً دوباره ارسال کنید.")
                return
            db.execute(
                "UPDATE episode_batch_sessions SET updated_at=? WHERE id=? AND status='collecting'",
                (stamp(), session_id)
            )
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Episode batch database transaction failed (session=%s message=%s)",
                          session_id, msg.message_id)
            await msg.reply_text("⚠️ ذخیره فایل در صف با خطا روبه‌رو شد؛ شمارنده تغییر نکرد. لطفاً دوباره تلاش کنید.")
            return
        # Re-read the committed rows. The progress counter and file list are
        # therefore based on durable records, not a possibly stale list in
        # the in-memory user_data cache.
        committed_batch = _load_episode_batch_collecting(int(session_id))
        if not committed_batch:
            await msg.reply_text("⚠️ فایل ثبت شد، اما بازیابی صف ممکن نشد؛ وضعیت را از پنل مدیریت بررسی کنید.")
            return
        collecting = committed_batch
        items = collecting.get("items", [])
        expected = int(collecting.get("expected_count", 1))
        received = len(items)
        if received >= expected:
            collecting["items"] = sorted(items, key=lambda x: int(x["message_id"]))[:expected]
        context.user_data["episode_batch_collect"] = collecting
        _save_episode_batch_status_reference(collecting)
        # Refresh the original status message after every successfully persisted
        # file, including the final slot, so the tick and remaining count stay exact.
        status_text, status_markup = _episode_batch_queue_view(collecting)
        await _edit_episode_batch_status(context.bot, collecting, msg.chat_id, status_text, status_markup)
        # Telegram delivers album members as separate updates. Leave a short
        # render window after each intermediate edit so the next member does
        # not immediately overwrite it before the admin's client displays it.
        if getattr(msg, "media_group_id", None):
            await asyncio.sleep(0.75)
        # Keep the completed count visible until the admin explicitly opens
        # the preview; otherwise the final status can disappear immediately.
        return
    if context.user_data.get("admin_state") == "archive_replace_file":
        episode_id = context.user_data.get("archive_product_id")
        if not episode_id:
            context.user_data.pop("admin_state", None)
            await msg.reply_text("عملیات جایگزینی منقضی شده است؛ از صفحه آرشیو دوباره آغاز کنید.")
            return
        if not (msg.video or msg.document):
            await msg.reply_text("لطفاً فایل جدید را به‌صورت ویدئو یا سند ارسال کنید.")
            return
        episode = db.execute(
            "SELECT id,name,parent_id,file_id,file_type,file_unique_id,file_name,source_chat_id,source_message_id "
            "FROM products WHERE id=? AND category='episode' AND deleted_at IS NULL",
            (int(episode_id),),
        ).fetchone()
        if not episode:
            context.user_data.pop("admin_state", None)
            context.user_data.pop("archive_product_id", None)
            await msg.reply_text("قسمت موردنظر دیگر در آرشیو موجود نیست.")
            return
        new_file_id, new_file_type, new_unique_id, new_file_name = _media_identity(msg)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """INSERT INTO product_file_replacement_history
                   (product_id,old_file_id,old_file_type,old_file_unique_id,old_file_name,
                    old_source_chat_id,old_source_message_id,replaced_by,replaced_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (int(episode_id), episode["file_id"], episode["file_type"],
                 episode["file_unique_id"], episode["file_name"], episode["source_chat_id"],
                 episode["source_message_id"], update.effective_user.id, stamp()),
            )
            db.execute(
                """UPDATE products SET file_id=?,file_type=?,file_unique_id=?,file_name=?,
                   published_at=?,source_chat_id=?,source_message_id=?
                   WHERE id=? AND category='episode' AND deleted_at IS NULL""",
                (new_file_id, new_file_type, new_unique_id, new_file_name, stamp(),
                 msg.chat_id, msg.message_id, int(episode_id)),
            )
            if db.execute("SELECT changes()").fetchone()[0] != 1:
                raise RuntimeError("episode row changed during replacement")
            db.commit()
        except Exception:
            db.rollback()
            log.exception("Archive file replacement failed episode=%s", episode_id)
            await msg.reply_text("❌ جایگزینی انجام نشد؛ اطلاعات فایل قبلی حفظ شده است.")
            return
        context.user_data.pop("admin_state", None)
        context.user_data.pop("archive_product_id", None)
        log_admin(update.effective_user.id, "archive_episode_file_replaced",
                  f"episode={episode_id}; previous_file={'yes' if episode['file_id'] else 'no'}")
        parent_id = int(episode["parent_id"] or 0)
        await msg.reply_text(
            f"✅ فایل قسمت «{episode['name']}» جایگزین شد. سابقه فایل قبلی محفوظ است. "
            "ارسال مجدد خودکار به خریداران انجام نشد تا از ارسال تکراری جلوگیری شود.",
            reply_markup=archive_reply_keyboard([[f"📺 #{parent_id} | بازگشت به سریال"]]) if parent_id else persistent_admin_keyboard("content"),
        )
        return
    if context.user_data.get("admin_state") != "product_file":
        return
    # In this admin-only episode-upload state, every Telegram document is
    # accepted regardless of extension or MIME label.
    is_video_doc = bool(msg.document)
    if msg.video or is_video_doc:
        file_id, file_type, file_unique_id, file_name = _media_identity(msg)
    else:
        await msg.reply_text("لطفاً ویدئو را به‌صورت ویدئو یا فایل/سند ویدئویی ارسال کنید.")
        return

    parent_id = context.user_data.get("pending_parent_series")
    if parent_id:
        parent = db.execute("SELECT id,name FROM products WHERE id=? AND category='series' AND active=1", (parent_id,)).fetchone()
        if not parent:
            clear_transient_flow_state(context)
            await msg.reply_text("سریال انتخاب‌شده پیدا نشد؛ عملیات لغو شد.", reply_markup=persistent_admin_keyboard("admin"))
            return
        requested_number = _episode_filename_number(file_name)
        duplicate = _find_episode_duplicate(parent_id, file_id, file_unique_id, file_name)
        if duplicate:
            visible = bool(duplicate["active"] and duplicate["file_id"])
            await msg.reply_text(
                f"⚠️ این فایل با شناسه یا نام فایل در همین سریال قبلاً ثبت شده است.\nنام آرشیو: {duplicate['file_name'] or 'نامشخص'}\nشماره قبلی: قسمت {_episode_display_number(duplicate):02d}\nوضعیت: {'فعال' if visible else 'غیرفعال/بدون فایل'}\nثبت مجدد انجام نشد.")
            try:
                await context.bot.delete_message(chat_id=msg.chat_id, message_id=msg.message_id)
            except Exception as exc:
                log.warning("Could not delete duplicate incoming upload message: %s", exc)
            return
        if not requested_number:
            pending_id, created = _save_pending_episode(int(parent_id), file_id, file_type, file_unique_id,
                                                        file_name, msg.chat_id, msg.message_id)
            context.user_data["pending_single_episode"] = {"parent_id": int(parent_id), "pending_product_id": pending_id,
                "file_name": file_name, "episode_number": None, "source_chat_id": msg.chat_id,
                "source_message_id": msg.message_id, "can_delete": bool(created)}
            context.user_data["admin_state"] = "episode_single_number"
            delete_markup = TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 حذف این فایل", callback_data="episode_single_delete_confirm")
            ]]) if created else None
            await msg.reply_text(f"📥 فایل «{file_name or 'بدون نام'}» در آرشیو سریال «{parent['name']}» محفوظ شد.\n"
                                 f"شناسه فایل: #{pending_id}\nشماره قسمت را وارد کنید (۱ تا ۹۹۹۹). اگر شماره را نمی‌دانید، می‌توانید همین فایل را حذف کنید.",
                                 reply_markup=delete_markup)
            return
        occupied_number = db.execute("SELECT id FROM products WHERE parent_id=? AND category='episode' AND deleted_at IS NULL AND episode_number=? LIMIT 1", (parent_id, requested_number)).fetchone()
        if occupied_number:
            pending_id, created = _save_pending_episode(int(parent_id), file_id, file_type, file_unique_id,
                                                        file_name, msg.chat_id, msg.message_id)
            context.user_data["pending_single_episode"] = {"parent_id": int(parent_id), "pending_product_id": pending_id,
                "file_name": file_name, "episode_number": None, "source_chat_id": msg.chat_id,
                "source_message_id": msg.message_id, "can_delete": bool(created)}
            context.user_data["admin_state"] = "episode_single_number"
            delete_markup = TelegramInlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 حذف این فایل", callback_data="episode_single_delete_confirm")
            ]]) if created else None
            await msg.reply_text(f"⚠️ شماره پیشنهادی {requested_number:02d} قبلاً اشغال است. فایل با شناسه #{pending_id} در آرشیو محفوظ شد. شماره آزاد دیگری وارد کنید؛ اگر شماره‌ای نمی‌خواهید تعیین کنید، می‌توانید همین فایل را حذف کنید.",
                                 reply_markup=delete_markup)
            return
        context.user_data["pending_single_episode"] = {
            "parent_id": int(parent_id), "episode_number": int(requested_number),
            "file_id": file_id, "file_type": file_type, "file_unique_id": file_unique_id,
            "file_name": file_name, "source_chat_id": msg.chat_id, "source_message_id": msg.message_id,
        }
        context.user_data["admin_state"] = "episode_single_confirm"
        confirm_markup = TelegramInlineKeyboardMarkup([
            [InlineKeyboardButton(f"✅ تأیید قسمت {requested_number:02d}", callback_data="episode_single_confirm")],
            [InlineKeyboardButton("✏️ اصلاح شماره قسمت", callback_data="episode_single_edit_number")],
            [InlineKeyboardButton("❌ لغو", callback_data="episode_single_cancel")],
        ])
        await msg.reply_text(
            f"فایل دریافت شد: {file_name or 'نام فایل در تلگرام موجود نیست'}\n"
            f"شماره استخراج‌شده: قسمت {requested_number:02d} از سریال «{parent['name']}».\n"
            "لطفاً شماره را تأیید کنید یا پیش از ثبت اصلاح کنید. فایل هنوز وارد آرشیو نشده است.",
            reply_markup=confirm_markup)
        return

    pid = context.user_data.get("pending_file_product")
    if not pid:
        await msg.reply_text("محتوای در انتظار فایل پیدا نشد. عملیات را از پنل دوباره شروع کنید.")
        return
    db.execute("UPDATE products SET file_id=?,file_type=?,published_at=?,source_chat_id=?,source_message_id=? WHERE id=?",
               (file_id, file_type, stamp(), msg.chat_id, msg.message_id, pid))
    db.commit()
    clear_transient_flow_state(context)
    await msg.reply_text("✅ محتوا ثبت شد. ارسال اختصاصی برای مشترکان فعال آغاز می‌شود.", reply_markup=persistent_admin_keyboard("admin"))
    await deliver_new_content_to_active_vips(context, pid)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_transient_flow_state(context)
    if is_admin(update.effective_user.id):
        section = "content" if context.user_data.get("bottom_menu") == "content" else "admin"
        markup = persistent_admin_keyboard(section)
    else:
        markup = persistent_main_keyboard(False)
    await update.message.reply_text("عملیات لغو شد.", reply_markup=markup)


async def send_subscription_reminders(context: ContextTypes.DEFAULT_TYPE):
    """Send once-only reminders at 7, 3 and 1 calendar days before expiry. The expiry job sends the day-0 notice."""
    current = now()
    rows = db.execute("SELECT user_id,end_date FROM subscriptions WHERE status='active' AND end_date>?",
                      (stamp(current),)).fetchall()
    for row in rows:
        end_date = parse_date(row['end_date'])
        days = (end_date.date() - current.date()).days
        if days not in (7, 3, 1):
            continue
        label = "امروز" if days == 0 else f"{days} روز دیگر"
        already = db.execute("SELECT 1 FROM subscription_reminders WHERE user_id=? AND end_date=? AND days_before=?",
                             (row['user_id'], row['end_date'], days)).fetchone()
        if already:
            continue
        try:
            await context.bot.send_message(row['user_id'],
                f"⏳ یادآوری: اشتراک Diamond VIP شما {label} منقضی می‌شود. برای تمدید از منوی اشتراک اقدام کنید.")
        except Exception as exc:
            log.warning("Could not send expiry reminder user=%s: %s", row['user_id'], exc)
            continue
        db.execute("INSERT OR IGNORE INTO subscription_reminders(user_id,end_date,days_before,sent_at) VALUES(?,?,?,?)",
                   (row['user_id'], row['end_date'], days, stamp()))
        db.commit()
        log.info("Expiry reminder sent user=%s label=%s", row['user_id'], label)


async def send_vip_selection_reminders(context: ContextTypes.DEFAULT_TYPE):
    """Send at most two selection reminders during each active VIP period.

    The reminders are due around one-third and two-thirds of the period. They
    are sent only while the period is active and the user still has unused
    selection quota. A unique period/reminder key prevents duplicate sends.
    """
    current = now()
    periods = db.execute(
        "SELECT * FROM vip_subscription_periods "
        "WHERE start_date<=? AND end_date>? ORDER BY end_date ASC,id ASC",
        (stamp(current), stamp(current)),
    ).fetchall()
    for period in periods:
        user_id = int(period["user_id"])
        period_id = int(period["id"])
        if (vip_migration_access_blocked(user_id)
                or not subscription_is_valid(user_id, current)
                or is_subscription_suspended(user_id)):
            continue
        quota_total = max(0, int(period["quota_total"] or 0))
        used = int(db.execute(
            "SELECT COUNT(*) FROM vip_period_selections WHERE period_id=? AND user_id=?",
            (period_id, user_id),
        ).fetchone()[0])
        remaining = max(0, quota_total - used)
        if remaining <= 0:
            continue
        start_dt = parse_date(period["start_date"])
        end_dt = parse_date(period["end_date"])
        duration = (end_dt - start_dt).total_seconds()
        elapsed = (current - start_dt).total_seconds()
        if duration <= 0:
            continue
        progress = max(0.0, min(1.0, elapsed / duration))
        # Two gentle reminders: approximately one-third and two-thirds into the period.
        due_no = 2 if progress >= (2.0 / 3.0) else (1 if progress >= (1.0 / 3.0) else 0)
        if due_no == 0:
            continue
        # Send only the earliest missing reminder. If the bot was offline, the
        # second reminder is held until at least seven days after the first.
        sent_rows = db.execute(
            "SELECT reminder_no,sent_at FROM vip_selection_reminders WHERE period_id=? ORDER BY reminder_no",
            (period_id,),
        ).fetchall()
        sent_numbers = {int(r["reminder_no"]) for r in sent_rows}
        next_no = 1 if 1 not in sent_numbers else (2 if 2 not in sent_numbers else 0)
        if next_no == 0 or next_no > due_no:
            continue
        if next_no == 2:
            first = next((r for r in sent_rows if int(r["reminder_no"]) == 1), None)
            if first and (current - parse_date(first["sent_at"])).total_seconds() < 7 * 86400:
                continue
        try:
            await context.bot.send_message(
                chat_id=user_id,
                text=(
                    "🌟 مشترک گرامی Diamond VIP\n\n"
                    f"اشتراک VIP شما همچنان فعال است و {remaining} سهمیه انتخاب سریال برایتان باقی مانده است.\n\n"
                    "برای استفاده از سهمیه‌های خود وارد ربات شوید و از مسیر زیر اقدام کنید:\n"
                    "👤 منوی کاربران ← انتخاب سریال‌های VIP\n\n"
                    "مهلت انتخاب سهمیه‌ها تا پایان دوره اشتراک شماست. 💎"
                ),
                reply_markup=TelegramInlineKeyboardMarkup([[
                    InlineKeyboardButton("🔢 انتخاب سهمیه‌های VIP", callback_data="vip_catalog")
                ]]),
                protect_content=True,
            )
        except Exception as exc:
            log.warning("Could not send VIP selection reminder user=%s period=%s: %s", user_id, period_id, exc)
            continue
        db.execute(
            "INSERT OR IGNORE INTO vip_selection_reminders(period_id,user_id,reminder_no,sent_at,remaining_quota) "
            "VALUES(?,?,?,?,?)",
            (period_id, user_id, next_no, stamp(current), remaining),
        )
        db.commit()
        log.info("VIP quota reminder sent user=%s period=%s no=%s remaining=%s",
                 user_id, period_id, next_no, remaining)


async def expire_unpaid_pending_orders(context: ContextTypes.DEFAULT_TYPE):
    """Remove only old pending orders with no receipt in either operational or durable ledger."""
    cutoff = stamp(now() - timedelta(hours=24))
    removed = 0
    try:
        db.execute("SAVEPOINT purge_pending_order")
        old_rows = db.execute(
            "SELECT id FROM orders WHERE status='pending' "
            "AND (receipt_file_id IS NULL OR TRIM(receipt_file_id)='') "
            "AND (receipt_type IS NULL OR TRIM(receipt_type)='') "
            "AND NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.order_id=orders.id) "
            "AND created<=?",
            (cutoff,)
        ).fetchall()
        for row in old_rows:
            cur = db.execute(
                "DELETE FROM orders WHERE id=? AND status='pending' "
                "AND (receipt_file_id IS NULL OR TRIM(receipt_file_id)='') "
                "AND (receipt_type IS NULL OR TRIM(receipt_type)='') "
                "AND NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.order_id=orders.id) "
                "AND created<=?",
                (row["id"], cutoff)
            )
            removed += max(cur.rowcount, 0)
        db.execute("RELEASE SAVEPOINT purge_pending_order")
        db.commit()
    except Exception:
        db.execute("ROLLBACK TO SAVEPOINT purge_pending_order")
        db.execute("RELEASE SAVEPOINT purge_pending_order")
        db.rollback()
        raise
    if removed:
        log.info("Automatically removed %s unpaid pending orders older than 24 hours", removed)




async def expire_subscriptions(context: ContextTypes.DEFAULT_TYPE):
    """Expire accounts regardless of channel configuration; remove channel membership when configured."""
    rows = db.execute("""SELECT user_id FROM subscriptions
        WHERE status='active' AND end_date<=?""", (stamp(),)).fetchall()
    for row in rows:
        user_id = row['user_id']
        channel_removed = False
        if CHANNEL_ID:
            try:
                await context.bot.ban_chat_member(CHANNEL_ID, user_id)
                await context.bot.unban_chat_member(CHANNEL_ID, user_id, only_if_banned=True)
                channel_removed = True
            except Exception:
                log.exception("Could not remove expired VIP user %s from channel", user_id)
        db.execute("UPDATE subscriptions SET status='expired' WHERE user_id=?", (user_id,))
        db.commit()
        log_admin(ADMIN_ID, "subscription_expired", f"user={user_id}; channel_removed={channel_removed}")
        try:
            await context.bot.send_message(user_id,
                "⏰ اشتراک VIP شما به پایان رسیده است. ارسال محتوای جدید متوقف شد. برای تمدید از منوی اشتراک اقدام کنید.")
        except Exception:
            log.warning("Could not notify expired subscriber %s", user_id)
        # Tell the owner only when something needs attention (channel removal failed);
        # routine expiries are already recorded in the admin log.
        if CHANNEL_ID and not channel_removed:
            try:
                await context.bot.send_message(
                    ADMIN_ID, f"⚠️ اشتراک کاربر {user_id} منقضی شد، اما حذف از کانال انجام نشد؛ لطفاً بررسی کنید.")
            except Exception:
                log.warning("Could not notify admin about expired user %s", user_id)


async def test_expire(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: temporarily expire a customer's subscription for a live removal test."""
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) != 1:
        await update.message.reply_text(
            "روش استفاده: /test_expire شناسه_کاربر\n"
            "این دستور فقط برای آزمایش است و تاریخ اصلی را برای بازگردانی ذخیره می‌کند."
        )
        return
    try:
        user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("شناسه کاربر باید عددی باشد.")
        return
    if user_id == ADMIN_ID:
        await update.message.reply_text("برای جلوگیری از قطع دسترسی مدیر، اشتراک مدیر قابل آزمایش نیست.")
        return

    sub = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (user_id,)).fetchone()
    if not sub:
        await update.message.reply_text("برای این شناسه اشتراک ثبت‌شده‌ای پیدا نشد.")
        return
    backup = db.execute(
        "SELECT user_id FROM test_expiry_backup WHERE user_id=?", (user_id,)
    ).fetchone()
    if backup:
        await update.message.reply_text(
            "برای این کاربر آزمایش قبلی هنوز بازگردانی نشده است. ابتدا /restore_test را اجرا کنید."
        )
        return
    if sub["status"] != "active":
        await update.message.reply_text("اشتراک این کاربر فعال نیست؛ آزمایش انجام نشد.")
        return

    db.execute(
        """INSERT INTO test_expiry_backup(user_id,original_start_date,original_end_date)
           VALUES(?,?,?)""",
        (user_id, sub["start_date"], sub["end_date"])
    )
    db.execute(
        "UPDATE subscriptions SET end_date=?, status='active' WHERE user_id=?",
        (stamp(now() - timedelta(seconds=5)), user_id)
    )
    db.commit()

    await expire_subscriptions(context)
    result = db.execute(
        "SELECT status FROM subscriptions WHERE user_id=?", (user_id,)
    ).fetchone()
    if result and result["status"] == "expired":
        await update.message.reply_text(
            f"✅ آزمایش انقضا برای کاربر {user_id} اجرا شد. "
            "ربات عملیات حذف از کانال را انجام داد. برای بازگرداندن تاریخ اصلی و دسترسی، "
            f"دستور /restore_test {user_id} را اجرا کنید."
        )
    else:
        await update.message.reply_text(
            "⚠️ اشتراک برای آزمایش منقضی شد، اما حذف از کانال تأیید نشد. "
            "مجوز Ban Users و شناسه کانال را بررسی کنید. "
            f"برای بازگرداندن تاریخ اصلی: /restore_test {user_id}"
        )


async def restore_test(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin-only: restore the original subscription after the expiry test."""
    if not is_admin(update.effective_user.id):
        return
    if len(context.args) != 1:
        await update.message.reply_text("روش استفاده: /restore_test شناسه_کاربر")
        return
    try:
        user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("شناسه کاربر باید عددی باشد.")
        return

    backup = db.execute(
        "SELECT * FROM test_expiry_backup WHERE user_id=?", (user_id,)
    ).fetchone()
    if not backup:
        await update.message.reply_text("نسخه پشتیبان آزمایش برای این کاربر پیدا نشد.")
        return

    # Restore dates first, but keep the backup until Telegram creates the invite.
    # This makes /restore_test retryable if Telegram rejects link creation.
    db.execute(
        """UPDATE subscriptions
           SET start_date=?, end_date=?, status='active'
           WHERE user_id=?""",
        (backup["original_start_date"], backup["original_end_date"], user_id)
    )
    db.commit()

    invite_text = ""
    if CHANNEL_ID:
        try:
            link = await context.bot.create_chat_invite_link(
                chat_id=CHANNEL_ID,
                member_limit=1,
                expire_date=now() + timedelta(days=1)
            )
            invite_text = f"\nلینک ورود جدید و یک‌بارمصرف: {link.invite_link}"
        except Exception:
            log.exception("Could not create renewed test invite for user %s", user_id)
            await update.message.reply_text(
                "تاریخ اشتراک بازگردانده شد، اما ساخت لینک ناموفق بود. "
                "نسخه پشتیبان نگه داشته شده است؛ پس از رفع مشکل، همین دستور را دوباره اجرا کنید."
            )
            return

    db.execute("DELETE FROM test_expiry_backup WHERE user_id=?", (user_id,))
    db.commit()

    try:
        await context.bot.send_message(
            user_id,
            "✅ اشتراک آزمایشی به حالت اصلی بازگردانده شد.\n"
            f"اعتبار تا: {format_jalali_date(backup['original_end_date'])}"
            f"{invite_text}"
        )
    except Exception:
        log.warning("Could not send restore notification to user %s", user_id)

    await update.message.reply_text(
        f"✅ تاریخ اصلی اشتراک کاربر {user_id} بازگردانده شد.{invite_text}"
    )


async def report_channel_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Report the configured channel ID; channel posts are not auto-imported."""
    chat = update.effective_chat
    if chat is None:
        return
    channel_id = str(chat.id)
    log.info("CHANNEL_POST chat_id=%s title=%s", channel_id, chat.title or "")
    if not CHANNEL_ID:
        try:
            await context.bot.send_message(
                ADMIN_ID,
                f"شناسه عددی کانال دریافت شد:\n{channel_id}\n"
                "این مقدار را در FadeHost برای VIP_CHANNEL_ID تنظیم کن."
            )
        except Exception:
            log.exception("Could not send channel ID to admin")
        return
    if int(chat.id) != int(CHANNEL_ID):
        return
    # Channel media is not imported as a movie or auto-delivered. New series
    # and episodes must be registered explicitly through the Admin panel.
    return


async def _verify_diamond_owner_lock():
    """Fail closed unless this token belongs to the official Diamond VIP bot."""
    if ADMIN_ID != DIAMOND_OWNER_ID:
        raise RuntimeError(
            "Diamond VIP owner lock: ADMIN_ID does not match the authorized owner."
        )

    bot = Bot(TOKEN)
    await bot.initialize()
    try:
        identity = await bot.get_me()
    finally:
        await bot.shutdown()

    actual_username = (identity.username or "").lstrip("@").casefold()
    expected_username = DIAMOND_OFFICIAL_BOT_USERNAME.casefold()
    if actual_username != expected_username:
        raise RuntimeError(
            "Diamond VIP owner lock: this source is authorized only for "
            f"@{DIAMOND_OFFICIAL_BOT_USERNAME}; received bot identity "
            f"@{identity.username or 'unknown'}."
        )


# ---------------- Optional self-update from GitHub ----------------
# Off by default. Set AUTO_UPDATE_ENABLED=1 on the host to let the running bot pull
# main.py from GitHub, validate it, back up code and database, swap the file and
# restart itself. Because only the process restarts, the hosting plan's deploy
# quota is not used. A version that keeps crashing is rolled back automatically.
import json as _json
import shutil as _shutil
import subprocess as _subprocess
import tempfile as _tempfile
import urllib.error as _urlerror
import urllib.request as _urlrequest


def _env_flag(name):
    return os.getenv(name, "0").strip().lower() in ("1", "true", "yes", "on")


def _env_int(name, default, minimum):
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


AUTO_UPDATE_ENABLED = _env_flag("AUTO_UPDATE_ENABLED")
AUTO_UPDATE_REPO = os.getenv("AUTO_UPDATE_REPO", "mdoost88-ux/Diamond-VIP-Bot").strip()
AUTO_UPDATE_BRANCH = os.getenv("AUTO_UPDATE_BRANCH", "main").strip()
AUTO_UPDATE_TOKEN = os.getenv("AUTO_UPDATE_TOKEN", "").strip()  # only for a private repo (read-only token)
AUTO_UPDATE_INTERVAL = _env_int("AUTO_UPDATE_INTERVAL_SECONDS", 600, 300)
_SELFUPDATE_ETAG = {"value": None}


def _selfupdate_path(path=None):
    return path or os.path.abspath(__file__)


def _selfupdate_sha(data):
    return hashlib.sha256(data).hexdigest()


def _selfupdate_read_json(file_path):
    try:
        with open(file_path, encoding="utf-8") as fh:
            return _json.load(fh)
    except (OSError, ValueError):
        return None


def _selfupdate_write_json(file_path, payload):
    tmp = file_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        _json.dump(payload, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, file_path)


def _selfupdate_state_file(path=None):
    return _selfupdate_path(path) + ".update-state.json"


def _selfupdate_blocked_file(path=None):
    return _selfupdate_path(path) + ".update-blocked.json"


def _selfupdate_clear_state(path=None):
    state_path = _selfupdate_state_file(path)
    state = _selfupdate_read_json(state_path) or {}
    db_backup = state.get("db_backup")
    if db_backup:
        try:
            os.remove(db_backup)
        except OSError:
            pass
    try:
        os.remove(state_path)
    except OSError:
        pass


def _selfupdate_fetch(repo, branch, token="", etag=None):
    """Download main.py from GitHub. Returns (bytes or None when unchanged, etag)."""
    url = f"https://api.github.com/repos/{repo}/contents/main.py?ref={branch}"
    headers = {"Accept": "application/vnd.github.raw+json", "User-Agent": "diamond-vip-bot-updater"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if etag:
        headers["If-None-Match"] = etag
    try:
        with _urlrequest.urlopen(_urlrequest.Request(url, headers=headers), timeout=30) as response:
            return response.read(), response.headers.get("ETag")
    except _urlerror.HTTPError as exc:
        if exc.code == 304:
            return None, etag
        raise


def selfupdate_validate(data):
    """Cheap structural checks before anything is written. Returns (ok, reason)."""
    if not 200_000 <= len(data) <= 5_000_000:
        return False, "size"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return False, "encoding"
    for marker in ("def build_application", "def run():", "CREATE TABLE IF NOT EXISTS users",
                   "DIAMOND_OFFICIAL_BOT_USERNAME", "DIAMOND_UPDATE_COMPATIBILITY_MARKER",
                   "diamond-vip-queue-v2-persist-before-count"):
        if marker not in text:
            return False, f"missing {marker}"
    try:
        compile(text, "main.py", "exec")
    except SyntaxError as exc:
        return False, f"syntax error: {exc}"
    return True, "ok"


def selfupdate_smoke_test(data):
    """Import the candidate in a separate process with a throw-away database."""
    with _tempfile.TemporaryDirectory() as tmp:
        candidate = os.path.join(tmp, "candidate_main.py")
        with open(candidate, "wb") as fh:
            fh.write(data)
        env = dict(os.environ, DB_PATH=os.path.join(tmp, "smoke.db"),
                   TELEGRAM_BOT_TOKEN="0:SMOKETEST", AUTO_UPDATE_ENABLED="0")
        code = ("import importlib.util,sys;"
                "spec=importlib.util.spec_from_file_location('candidate_main',sys.argv[1]);"
                "m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);"
                "m.build_application();print('SMOKE_OK')")
        try:
            proc = _subprocess.run([sys.executable, "-c", code, candidate], env=env,
                                   capture_output=True, text=True, timeout=90)
        except Exception as exc:  # timeout or spawn failure
            return False, str(exc)
        return ("SMOKE_OK" in proc.stdout and proc.returncode == 0), (proc.stderr or proc.stdout)[-400:]


def selfupdate_backup_db(keep=3):
    """Create an ephemeral rollback snapshot outside the persistent Gerdoo volume."""
    fd, target = _db_tempfile.mkstemp(
        prefix="diamond-selfupdate-db-", suffix=".sqlite3", dir="/tmp"
    )
    os.close(fd)
    destination = sqlite3.connect(target)
    try:
        db.backup(destination)
    except Exception:
        destination.close()
        try:
            os.remove(target)
        except OSError:
            pass
        raise
    else:
        destination.close()
    valid, reason = _db_validate_file(target)
    if not valid:
        try:
            os.remove(target)
        except OSError:
            pass
        raise RuntimeError("Self-update database snapshot failed validation: " + reason)
    return target


def _selfupdate_restart():
    log.warning("Restarting the process to load the updated main.py")
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    os.execv(sys.executable, [sys.executable] + sys.argv)


def selfupdate_apply(data, path=None, restart=None):
    """Back up code and database, record state, swap main.py atomically, then restart."""
    path = _selfupdate_path(path)
    stamp_text = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup_code = f"{path}.bak-{stamp_text}"
    _shutil.copy2(path, backup_code)
    db_backup = selfupdate_backup_db()
    _selfupdate_write_json(_selfupdate_state_file(path), {
        "backup": backup_code, "db_backup": db_backup, "starts": 0,
        "to": _selfupdate_sha(data), "at": stamp_text})
    staged = path + ".new"
    try:
        with open(staged, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(staged, path)
    except Exception:
        _selfupdate_clear_state(path)
        raise
    (restart or _selfupdate_restart)()
    return backup_code


def selfupdate_startup_guard(path=None, restart=None):
    """Roll back when a freshly installed version restarts repeatedly without becoming healthy."""
    path = _selfupdate_path(path)
    state = _selfupdate_read_json(_selfupdate_state_file(path))
    if not state or state.get("rolled_back"):
        return
    state["starts"] = int(state.get("starts", 0)) + 1
    if state["starts"] < 3:
        _selfupdate_write_json(_selfupdate_state_file(path), state)
        return
    backup = state.get("backup")
    if backup and os.path.exists(backup):
        _shutil.copy2(backup, path + ".rollback.tmp")
        os.replace(path + ".rollback.tmp", path)
        _selfupdate_write_json(_selfupdate_blocked_file(path), {"sha": state.get("to")})
        _selfupdate_write_json(_selfupdate_state_file(path), {"rolled_back": True, "from": state.get("to")})
        log.error("Updated version never became healthy; rolled back to %s", backup)
        (restart or _selfupdate_restart)()
    else:
        log.error("Updated version is unhealthy but no code backup exists; clearing update state")
        _selfupdate_clear_state(path)


async def selfupdate_confirm_health(context, path=None):
    """Runs one minute after start: tells the owner how the last update ended."""
    state = _selfupdate_read_json(_selfupdate_state_file(path))
    if not state:
        return
    _selfupdate_clear_state(path)
    db_backup = state.get("db_backup")
    if db_backup:
        try:
            if os.path.exists(db_backup):
                os.remove(db_backup)
        except OSError:
            log.warning("Could not remove temporary self-update database snapshot")
    text = ("⚠️ نسخهٔ جدید بعد از نصب مشکل داشت و ربات به نسخهٔ قبلی برگشت. نسخهٔ معیوب دوباره نصب نمی‌شود."
            if state.get("rolled_back") else "✅ نسخهٔ جدید از GitHub نصب شد و ربات سالم بالا آمد.")
    try:
        await context.bot.send_message(ADMIN_ID, text)
    except Exception:
        log.warning("Could not notify the owner about the update result")


async def selfupdate_check(context, manual=False, path=None, fetch=None, restart=None):
    """One update cycle. Returns a short status code; restarts the process on success."""
    path = _selfupdate_path(path)
    fetch = fetch or _selfupdate_fetch
    try:
        data, etag = await asyncio.to_thread(
            fetch, AUTO_UPDATE_REPO, AUTO_UPDATE_BRANCH, AUTO_UPDATE_TOKEN,
            None if manual else _SELFUPDATE_ETAG["value"])
    except _urlerror.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        log.warning(
            "Self-update GitHub HTTP failure: status=%s repo=%s branch=%s token_configured=%s",
            status, AUTO_UPDATE_REPO, AUTO_UPDATE_BRANCH, bool(AUTO_UPDATE_TOKEN)
        )
        if status == 404:
            return "fetch_not_found"
        if status in (401, 403):
            return "fetch_forbidden"
        return "fetch_failed"
    except Exception as exc:
        log.warning("Self-update fetch failed: %s", exc)
        return "fetch_failed"
    if data is None:
        return "up_to_date"
    _SELFUPDATE_ETAG["value"] = etag
    remote_hash = _selfupdate_sha(data)
    with open(path, "rb") as fh:
        if remote_hash == _selfupdate_sha(fh.read()):
            return "up_to_date"
    blocked = _selfupdate_read_json(_selfupdate_blocked_file(path)) or {}
    if blocked.get("sha") == remote_hash:
        return "blocked"
    ok, reason = selfupdate_validate(data)
    if not ok:
        log.warning("Self-update rejected the downloaded file: %s", reason)
        return "invalid"
    ok, detail = await asyncio.to_thread(selfupdate_smoke_test, data)
    if not ok:
        log.warning("Self-update smoke test failed: %s", detail)
        return "smoke_failed"
    try:
        await context.bot.send_message(ADMIN_ID, "🔄 نسخهٔ جدید از GitHub پیدا شد؛ ربات چند ثانیه دوباره راه‌اندازی می‌شود.")
    except Exception:
        pass
    try:
        selfupdate_apply(data, path, restart)
    except Exception:
        log.exception("Self-update could not install the new file")
        return "install_failed"
    return "restarting"


_SELFUPDATE_LAST_ERROR = {"value": None}


async def selfupdate_job(context: ContextTypes.DEFAULT_TYPE):
    """Notify the owner once when automatic GitHub updates are blocked or fail."""
    result = await selfupdate_check(context)
    notices = {
        "fetch_not_found": (
            "⛔ GitHub پاسخ ۴۰۴ داد. نام مخزن/شاخه را بررسی کنید؛ برای مخزن خصوصی "
            "توکن AUTO_UPDATE_TOKEN باید دسترسی Contents: Read داشته باشد. مقدار توکن را ارسال نکنید."
        ),
        "fetch_forbidden": (
            "⛔ GitHub دسترسی ۴۰۱/۴۰۳ داد. اعتبار توکن و مجوز Contents: Read را در تنظیمات هاست بررسی کنید؛ "
            "مقدار توکن را در گفتگو نفرستید."
        ),
        "fetch_failed": "⚠️ دریافت خودکار از GitHub به‌دلیل خطای شبکه یا سرور ناموفق بود؛ در نوبت بعد دوباره تلاش می‌شود.",
        "blocked": "⛔ نسخه‌ای که قبلاً در راه‌اندازی ناموفق بوده دوباره نصب نشد؛ نسخهٔ اصلاح‌شده باید در شاخهٔ اصلی قرار گیرد.",
        "invalid": "⛔ فایل دریافت‌شده از GitHub از بررسی ساختار عبور نکرد؛ نسخهٔ فعلی حفظ شد.",
        "smoke_failed": "⛔ آزمون راه‌اندازی نسخهٔ جدید ناموفق بود؛ نسخهٔ فعلی و پایگاه داده حفظ شدند.",
        "install_failed": "⛔ نصب خودکار نسخهٔ جدید ناموفق بود؛ نسخهٔ فعلی و پایگاه داده حفظ شدند.",
    }
    if result in notices:
        if _SELFUPDATE_LAST_ERROR["value"] != result:
            try:
                await context.bot.send_message(ADMIN_ID, notices[result])
            except Exception:
                log.warning("Could not notify the owner about automatic self-update failure")
        _SELFUPDATE_LAST_ERROR["value"] = result
    elif result in ("up_to_date", "restarting"):
        _SELFUPDATE_LAST_ERROR["value"] = None


async def selfupdate_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner-only: check GitHub right now."""
    if update.effective_user.id != ADMIN_ID:
        return
    if not AUTO_UPDATE_ENABLED:
        await update.message.reply_text("به‌روزرسانی از GitHub خاموش است؛ متغیر AUTO_UPDATE_ENABLED=1 را روی هاست تنظیم کنید.")
        return
    await update.message.reply_text("در حال بررسی GitHub…")
    result = await selfupdate_check(context, manual=True)
    messages = {
        "up_to_date": "✅ ربات همین حالا با آخرین نسخهٔ GitHub یکی است.",
        "fetch_failed": "❌ دریافت از GitHub به‌دلیل خطای شبکه یا سرور ناموفق بود.",
        "fetch_not_found": "❌ GitHub پاسخ ۴۰۴ داد؛ نام مخزن/شاخه و دسترسی Contents: Read توکن AUTO_UPDATE_TOKEN را بررسی کنید.",
        "fetch_forbidden": "❌ GitHub دسترسی ۴۰۱/۴۰۳ داد؛ اعتبار توکن و دسترسی Contents: Read را بررسی کنید.",
        "blocked": "⛔ این نسخه قبلاً مشکل داشته و نصب نمی‌شود؛ نسخهٔ اصلاح‌شده را در GitHub بگذارید.",
        "invalid": "❌ فایل GitHub ساختار معتبر ندارد و نصب نشد.",
        "smoke_failed": "❌ فایل GitHub در آزمون راه‌اندازی رد شد و نصب نشد؛ نسخهٔ فعلی دست‌نخورده است.",
        "install_failed": "❌ نوشتن فایل جدید ممکن نبود؛ شاید پوشهٔ برنامه فقط‌خواندنی است. نسخهٔ فعلی دست‌نخورده است.",
    }
    if result in messages:
        await update.message.reply_text(messages[result])


async def selfupdate_post_init(application, path=None):
    """Schedule update health confirmation on the application loop, without JobQueue."""
    if not os.path.exists(_selfupdate_state_file(path)):
        return
    loop = asyncio.get_running_loop()
    context = type("_SelfUpdateContext", (), {"bot": application.bot})()
    loop.call_later(
        60,
        lambda: asyncio.create_task(selfupdate_confirm_health(context, path=path)),
    )


def build_application():
    """Build and wire the Telegram application without starting network polling."""
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN (or BOT_TOKEN) environment variable is missing.")
    app = Application.builder().token(TOKEN).post_init(selfupdate_post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("menu", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("update", selfupdate_command))
    app.add_error_handler(on_error)
    app.add_handler(CommandHandler("test_expire", test_expire))
    app.add_handler(CommandHandler("restore_test", restore_test))
    # Capture channel posts before generic media/text handlers.
    app.add_handler(MessageHandler(filters.ChatType.CHANNEL, report_channel_id))
    app.add_handler(CallbackQueryHandler(callbacks))
    # Route every ordinary text message through one dispatcher. Restricting this
    # handler to a hand-maintained label regex caused legitimate keyboard taps to
    # miss the router when Telegram/Android altered Persian glyphs or spacing;
    # the dispatcher now normalizes known labels and delegates non-menu text to
    # admin_text itself.
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, persistent_menu_text), group=0)
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, receipt))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, admin_media))
    if app.job_queue:
        app.job_queue.run_repeating(expire_subscriptions, interval=900, first=30)
        app.job_queue.run_repeating(expire_unpaid_pending_orders, interval=300, first=45)
        app.job_queue.run_repeating(send_subscription_reminders, interval=3600, first=90)
        app.job_queue.run_repeating(send_vip_selection_reminders, interval=3600, first=150)
        app.job_queue.run_repeating(retry_vip_deliveries, interval=300, first=120)
        app.job_queue.run_repeating(refresh_episode_batch_statuses, interval=15, first=15)
        app.job_queue.run_repeating(refresh_telegram_database_backup, interval=10, first=20)
        if AUTO_UPDATE_ENABLED:
            app.job_queue.run_repeating(selfupdate_job, interval=AUTO_UPDATE_INTERVAL, first=120)
        # Health confirmation is scheduled by Application.post_init, independently
        # of JobQueue availability. Keep only recurring business jobs here.
    else:
        log.warning("JobQueue unavailable; expiry, reminders and delivery retries are disabled.")
    return app


def run():
    if not TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN (or BOT_TOKEN) environment variable is missing.")
    selfupdate_startup_guard()
    # Verify ownership before opening polling or serving users.
    # asyncio.run() closes the temporary loop it creates. Python 3.13 no longer
    # implicitly creates a current loop, while PTB run_polling() expects one.
    asyncio.run(_verify_diamond_owner_lock())
    asyncio.set_event_loop(asyncio.new_event_loop())
    app = build_application()
    app.run_polling()


if __name__ == "__main__":
    run()
