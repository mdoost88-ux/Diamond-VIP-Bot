#!/usr/bin/env python3
"""Admin-operated, read-only teaser builder for Diamond VIP.

Reads episode metadata from diamond.db in SQLite read-only mode, downloads
Telegram-hosted episode media using the bot token from the environment, and
uses ffmpeg/ffprobe to create a 9:16 teaser. It never writes to the database
and never imports or modifies main.py.
"""
from __future__ import annotations
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

OWNER_ID = 9286109408
BOT_USERNAME = "MyVIPMovieCenterBot"
API = "https://api.telegram.org"
MAX_BOT_DOWNLOAD = 20 * 1024 * 1024  # Telegram cloud Bot API getFile limit


def fail(msg: str, code: int = 1):
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(code)


def api_json(token: str, method: str, params=None):
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(f"{API}/bot{token}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram API {method}: {payload.get('description', 'unknown error')}")
    return payload["result"]


def download_file(token: str, file_id: str, target: Path):
    info = api_json(token, "getFile", {"file_id": file_id})
    size = int(info.get("file_size") or 0)
    if size and size > MAX_BOT_DOWNLOAD:
        raise RuntimeError(
            f"فایل {size/1024/1024:.1f}MB است و از سقف ۲۰MB دانلود Bot API ابری بیشتر است."
        )
    file_path = info.get("file_path")
    if not file_path:
        raise RuntimeError("Telegram getFile مسیر فایل را برنگرداند.")
    url = f"{API}/file/bot{token}/{file_path}"
    with urllib.request.urlopen(url, timeout=180) as resp, target.open("wb") as out:
        shutil.copyfileobj(resp, out)
    if not target.exists() or target.stat().st_size == 0:
        raise RuntimeError("فایل دانلودشده خالی است.")


def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout)[-3000:])
    return p.stdout.strip()


def duration(path: Path) -> float:
    value = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    return float(value)


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN")
    db_path = Path(os.getenv("DB_PATH", "/data/diamond.db" if Path("/data").is_dir() else "diamond.db"))
    admin = os.getenv("ADMIN_ID", "")
    if admin != str(OWNER_ID):
        fail("ADMIN_ID باید دقیقاً 9286109408 باشد؛ ابزار متوقف شد.")
    if not token:
        fail("توکن در محیط سرور تنظیم نشده است. آن را در چت وارد نکنید.")
    if not db_path.is_file():
        fail(f"دیتابیس در مسیر {db_path} پیدا نشد.")
    for binary in ("ffmpeg", "ffprobe"):
        if not shutil.which(binary):
            fail(f"{binary} روی هاست نصب نیست؛ تولید MP4 ممکن نیست.")

    # Verify token belongs to the expected bot before touching any media.
    me = api_json(token, "getMe")
    if (me.get("username") or "").lstrip("@").casefold() != BOT_USERNAME.casefold():
        fail("توکن متعلق به @MyVIPMovieCenterBot نیست؛ عملیات لغو شد.")

    series_name = " ".join(sys.argv[1:]).strip()
    if not series_name:
        fail('نام کامل یا بخشی از نام سریال را بعد از دستور وارد کنید؛ مثال: python teaser_from_archive.py "Forsaken Princess"', 2)

    # SQLite URI mode=ro guarantees no schema creation or writes.
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "products" not in tables:
            fail("جدول products در دیتابیس پیدا نشد.")
        cols = {r[1] for r in con.execute("PRAGMA table_info(products)")}
        needed = {"id", "name", "category", "file_id", "file_type", "parent_id", "active"}
        if not needed.issubset(cols):
            fail("ساختار جدول products با نسخه شناخته‌شده ربات مطابقت ندارد؛ هیچ تغییری انجام نشد.")
        series_filter = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
        matches = con.execute(
            "SELECT id,name FROM products WHERE category='series' AND active=1" + series_filter +
            " AND lower(name) LIKE lower(?) ORDER BY id DESC",
            (f"%{series_name}%",)
        ).fetchall()
        if not matches:
            fail(f"سریال فعالی با نام «{series_name}» پیدا نشد.")
        if len(matches) > 1:
            print("چند سریال پیدا شد؛ نام دقیق‌تری وارد کنید:")
            for row in matches:
                print(f"- {row['id']}: {row['name']}")
            raise SystemExit(3)
        series = matches[0]
        episode_filter = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
        episode_rows = con.execute(
            "SELECT id,name,file_id,file_type FROM products "
            "WHERE category='episode' AND parent_id=? AND active=1 "
            "AND file_id IS NOT NULL AND trim(file_id)<>''" + episode_filter + " ORDER BY id",
            (series["id"],)
        ).fetchall()
        if not episode_rows:
            fail("برای این سریال قسمت فعال دارای file_id پیدا نشد.")
        # Keep the initial run bounded and predictable: first six episodes.
        episode_rows = episode_rows[:6]
    finally:
        con.close()

    output_dir = Path(os.getenv("TEASER_OUTPUT_DIR", str(Path.cwd() / "teaser_output")))
    output_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", series["name"]).strip("_")[:60] or "Diamond_VIP"
    output = output_dir / f"{safe}_Diamond_VIP_Teaser.mp4"

    with tempfile.TemporaryDirectory(prefix="diamond_teaser_") as td:
        temp = Path(td)
        clips = []
        for index, row in enumerate(episode_rows, 1):
            raw = temp / f"episode_{index}.mp4"
            try:
                download_file(token, row["file_id"], raw)
                dur = duration(raw)
                if dur < 2:
                    print(f"رد شد: قسمت {index} کوتاه یا نامعتبر است.")
                    continue
                # Extract a short sample from each episode; no source files are modified.
                start = max(0.0, min(dur * 0.35, dur - 4.5))
                clip = temp / f"clip_{index}.mp4"
                run(["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(raw), "-t", "4.5",
                     "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1,fps=30",
                     "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                     "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-pix_fmt", "yuv420p", str(clip)])
                clips.append(clip)
            except Exception as exc:
                print(f"قسمت {index} ({row['name']}) استفاده نشد: {exc}")
        if not clips:
            fail("هیچ قسمتی قابل دانلود و تبدیل نبود. احتمالاً حجم فایل‌ها بیش از سقف Bot API است یا فرمت پشتیبانی نمی‌شود.")

        concat_list = temp / "clips.txt"
        concat_list.write_text("".join(f"file '{p.as_posix()}'\n" for p in clips), encoding="utf-8")
        # Persian call-to-action cards are delivered as an SRT sidecar. Burn-in
        # is attempted with libass; if unavailable, still produce the clean MP4
        # and retain the SRT next to it for a final mobile edit.
        srt = output.with_suffix(".srt")
        total = len(clips) * 4.5
        srt.write_text(
            "1\n00:00:00,000 --> 00:00:04,000\n"
            f"{series['name']}\n\n"
            f"2\n00:00:{max(0,int(total)-6):02d},000 --> 00:00:{int(total):02d},000\n"
            "ادامه این سریال را تماشا کنید!\n\n"
            f"3\n00:00:{max(0,int(total)-3):02d},000 --> 00:00:{int(total):02d},000\n"
            f"تماشای قسمت‌های کامل در Diamond VIP\n@MyVIPMovieCenterBot\n",
            encoding="utf-8"
        )
        joined = temp / "joined.mp4"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
             "-c", "copy", str(joined)])
        try:
            # libass generally handles RTL if the host has an Arabic-capable font.
            escaped = str(srt).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
            run(["ffmpeg", "-y", "-i", str(joined), "-vf",
                 f"subtitles='{escaped}':force_style='FontName=DejaVu Sans,FontSize=22,Outline=2,Shadow=1,Alignment=2,MarginV=90'",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "128k",
                 "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)])
            srt.unlink(missing_ok=True)
            print("زیرنویس فارسی روی ویدئو چسبانده شد.")
        except Exception as exc:
            shutil.copy2(joined, output)
            print(f"هشدار: چسباندن زیرنویس فارسی در این هاست ممکن نشد: {exc}")
            print(f"فایل زیرنویس جداگانه کنار MP4 ذخیره شد: {srt}")

    print(f"سریال: {series['name']}")
    print(f"قسمت‌های استفاده‌شده: {len(clips)}")
    print(f"خروجی: {output}")
    print("توجه: این نسخه نمونه‌گیری خودکار از قسمت‌هاست، نه انتخاب هوشمند دیالوگ/صحنه؛ پیش از انتشار بازبینی شود.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        fail(f"خطای HTTP از تلگرام: {e.code} {e.reason}")
    except Exception as e:
        fail(str(e))
