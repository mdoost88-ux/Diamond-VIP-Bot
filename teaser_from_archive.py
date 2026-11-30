#!/usr/bin/env python3
"""Read-only Diamond VIP teaser builder.
Scans every episode's Telegram file metadata, uses downloadable files (<=20 MB),
and makes an approximately 36-second 9:16 teaser with timed Persian promo titles.
"""
from __future__ import annotations
import json, os, re, shutil, sqlite3, subprocess, sys, tempfile, textwrap, urllib.parse, urllib.request
from PIL import Image, ImageDraw, ImageFont, features
from pathlib import Path

OWNER_ID = 9286109408
BOT_USERNAME = "MyVIPMovieCenterBot"
API = "https://api.telegram.org"
MAX_BOT_DOWNLOAD = 20 * 1024 * 1024
TARGET_SECONDS = 36.0
SEGMENT_SECONDS = 4.5
MAX_DOWNLOAD_CANDIDATES = 12
PROMO_LINES = [
    "سرنوشت او با یک راز تاریک گره خورده...",
    "اما هیچ‌چیز آن‌طور که به نظر می‌رسد نیست!",
    "عشق، قدرت و نبردی نفس‌گیر در انتظار توست",
    "هر قسمت، پرده‌ای تازه از حقیقت را آشکار می‌کند",
    "داستانی که نمی‌توانی نیمه‌کاره رهایش کنی!",
    "ادامه داستان را از دست نده",
]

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

def get_file_info(token: str, file_id: str):
    info = api_json(token, "getFile", {"file_id": file_id})
    size = int(info.get("file_size") or 0)
    path = info.get("file_path")
    if size > MAX_BOT_DOWNLOAD:
        raise RuntimeError(f"حجم {size/1024/1024:.1f}MB؛ بیشتر از سقف ۲۰MB")
    if not path:
        raise RuntimeError("تلگرام مسیر فایل را برنگرداند")
    return path, size

def download_file(token: str, file_path: str, target: Path):
    url = f"{API}/file/bot{token}/{file_path}"
    with urllib.request.urlopen(url, timeout=240) as resp, target.open("wb") as out:
        shutil.copyfileobj(resp, out)
    if not target.exists() or target.stat().st_size == 0:
        raise RuntimeError("فایل دانلودشده خالی است")

def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode:
        raise RuntimeError((p.stderr or p.stdout)[-2500:])
    return p.stdout.strip()

def duration(path: Path) -> float:
    value = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
    return float(value)

def ass_time(seconds: float) -> str:
    cs = int(round(seconds * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    sec, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{sec:02d}.{cs:02d}"

def wrap_persian_title(value: str, max_chars: int = 17, max_lines: int = 3) -> str:
    """Wrap Persian promo copy into a maximum of three centered lines."""
    words = str(value).split()
    lines = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if current and len(candidate) > max_chars:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    # Keep the title within three lines; distribute any overflow across them.
    if len(lines) > max_lines:
        lines = lines[:max_lines-1] + [" ".join(lines[max_lines-1:])]
    return r"\N".join(line.replace("\\", r"\\\\").replace("{", r"\{").replace("}", r"\}") for line in lines)


def find_persian_font():
    """Choose a bold font with Arabic/Persian glyphs; Pillow RAQM shapes RTL text."""
    candidates = [
        os.getenv("TEASER_FONT_FILE", ""),
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansArabic-Bold.ttf",
    ]
    for item in candidates:
        if item and Path(item).is_file():
            return item
    fail("فونت فارسی پیدا نشد. لطفاً Noto Sans Arabic Bold یا DejaVu Sans Bold را روی هاست نصب کنید.")

def wrap_for_image(text: str, font, max_width: int, max_lines: int = 3):
    words = str(text).split()
    lines, current = [], ""
    probe = Image.new("RGBA", (4, 4))
    draw = ImageDraw.Draw(probe)
    for word in words:
        candidate = (current + " " + word).strip()
        box = draw.textbbox((0, 0), candidate, font=font, direction="rtl", language="fa", stroke_width=2)
        if current and box[2] - box[0] > max_width:
            lines.append(current); current = word
        else:
            current = candidate
    if current: lines.append(current)
    if len(lines) > max_lines:
        # Keep all words; merge overflow into the final line and shrink-to-fit later.
        lines = lines[:max_lines-1] + [" ".join(lines[max_lines-1:])]
    return lines

def make_text_overlay(path: Path, title: str = "", cta: bool = False):
    """Render correctly shaped Persian RTL text to a transparent PNG with bold stroke and shadow."""
    if not features.check("raqm"):
        fail("پشتیبانی شکل‌دهی فارسی/عربی (RAQM) در Pillow هاست فعال نیست؛ متن را برای جلوگیری از حروف جداجدا متوقف کردم.")
    font_file = find_persian_font()
    canvas = Image.new("RGBA", (720, 1280), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    if title:
        size = 86
        while size >= 48:
            font = ImageFont.truetype(font_file, size, layout_engine=ImageFont.Layout.RAQM)
            lines = wrap_for_image(title, font, 590, 3)
            text = "\n".join(lines)
            box = draw.multiline_textbbox((360, 0), text, font=font, anchor="ma", align="center", direction="rtl", language="fa", spacing=20, stroke_width=3)
            if box[2] - box[0] <= 600 and box[3] - box[1] <= 520:
                break
            size -= 4
        y = 265
        draw.multiline_text((360+5, y+7), text, font=font, anchor="ma", align="center", direction="rtl", language="fa", spacing=20, fill=(0,0,0,210), stroke_width=8, stroke_fill=(0,0,0,235))
        draw.multiline_text((360, y), text, font=font, anchor="ma", align="center", direction="rtl", language="fa", spacing=20, fill=(255,190,25,255), stroke_width=5, stroke_fill=(10,8,5,255))
    if cta:
        # Put the call-to-action and bot address together in the same central
        # title area, using the same safe side margins and centered alignment.
        # The address is the final line of this single composition, not a footer.
        cta_text = "ادامه سریال و تماشای قسمت‌های کامل"
        handle_text = "@MyVIPMovieCenterBot"
        cta_size = 78
        while cta_size >= 48:
            cta_font = ImageFont.truetype(font_file, cta_size, layout_engine=ImageFont.Layout.RAQM)
            cta_lines = wrap_for_image(cta_text, cta_font, 590, 2)
            cta_render = "\n".join(cta_lines + [handle_text])
            cta_box = draw.multiline_textbbox((360, 0), cta_render, font=cta_font, anchor="ma", align="center", direction="rtl", language="fa", spacing=24, stroke_width=4)
            if cta_box[2] - cta_box[0] <= 600 and cta_box[3] - cta_box[1] <= 520:
                break
            cta_size -= 4
        # Match the opening title's central placement (y=265) and margins.
        y = 265
        draw.multiline_text((365, y+8), cta_render, font=cta_font, anchor="ma", align="center", direction="rtl", language="fa", spacing=24, fill=(0,0,0,235), stroke_width=10, stroke_fill=(0,0,0,255))
        draw.multiline_text((360, y), cta_render, font=cta_font, anchor="ma", align="center", direction="rtl", language="fa", spacing=24, fill=(255,195,35,255), stroke_width=6, stroke_fill=(10,8,5,255))
    canvas.save(path)

def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN")
    db_path = Path(os.getenv("DB_PATH", "/data/diamond.db" if Path("/data").is_dir() else "diamond.db"))
    if os.getenv("ADMIN_ID", "") != str(OWNER_ID):
        fail("ADMIN_ID باید دقیقاً 9286109408 باشد؛ ابزار متوقف شد.")
    if not token:
        fail("توکن در محیط سرور تنظیم نشده است؛ توکن را در چت وارد نکنید.")
    if not db_path.is_file():
        fail(f"دیتابیس در مسیر {db_path} پیدا نشد.")
    for binary in ("ffmpeg", "ffprobe"):
        if not shutil.which(binary):
            fail(f"{binary} روی هاست نصب نیست.")
    me = api_json(token, "getMe")
    if (me.get("username") or "").lstrip("@").casefold() != BOT_USERNAME.casefold():
        fail("توکن متعلق به ربات مورد انتظار نیست؛ عملیات لغو شد.")
    series_name = " ".join(sys.argv[1:]).strip()
    if not series_name:
        fail('نام سریال را بعد از دستور وارد کنید؛ مثال: python teaser_from_archive.py "Forsaken Princess"', 2)

    # Open database strictly read-only. No database writes or schema changes.
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "products" not in tables:
            fail("جدول products پیدا نشد.")
        cols = {r[1] for r in con.execute("PRAGMA table_info(products)")}
        needed = {"id", "name", "category", "file_id", "file_type", "parent_id", "active"}
        if not needed.issubset(cols):
            fail("ساختار جدول products با نسخه شناخته‌شده ربات مطابقت ندارد.")
        deleted = " AND deleted_at IS NULL" if "deleted_at" in cols else ""
        matches = con.execute("SELECT id,name FROM products WHERE category='series' AND active=1" + deleted + " AND lower(name) LIKE lower(?) ORDER BY id DESC", (f"%{series_name}%",)).fetchall()
        if not matches:
            fail(f"سریال فعالی با نام «{series_name}» پیدا نشد.")
        if len(matches) > 1:
            print("چند سریال پیدا شد؛ نام دقیق‌تری وارد کنید:")
            for r in matches: print(f"- {r['id']}: {r['name']}")
            raise SystemExit(3)
        series = matches[0]
        episodes = con.execute("SELECT id,name,file_id,file_type FROM products WHERE category='episode' AND parent_id=? AND active=1 AND file_id IS NOT NULL AND trim(file_id)<>''" + deleted + " ORDER BY id", (series["id"],)).fetchall()
        episodes = list(episodes)
    finally:
        con.close()
    if not episodes:
        fail("هیچ قسمت فعال دارای file_id پیدا نشد.")

    print(f"سریال: {series['name']}")
    print(f"تعداد کل قسمت‌های ثبت‌شده برای بررسی: {len(episodes)}")
    output_dir = Path(os.getenv("TEASER_OUTPUT_DIR", str(Path.cwd() / "teaser_output")))
    output_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", series["name"]).strip("_")[:60] or "Diamond_VIP"
    output = output_dir / f"{safe}_Diamond_VIP_Teaser.mp4"

    with tempfile.TemporaryDirectory(prefix="diamond_teaser_") as td:
        temp = Path(td)
        eligible = []
        oversized = 0
        metadata_errors = 0
        # Inspect metadata for EVERY episode, not just the first six.
        for ix, row in enumerate(episodes, 1):
            try:
                remote_path, size = get_file_info(token, row["file_id"])
                eligible.append({"row": row, "path": remote_path, "size": size})
                print(f"قابل بررسی: قسمت {ix} ({size/1024/1024:.1f}MB)")
            except Exception as exc:
                if "بیشتر از سقف ۲۰MB" in str(exc): oversized += 1
                else: metadata_errors += 1
                print(f"قسمت {ix} ({row['name']}) رد شد: {exc}")
        if not eligible:
            fail("هیچ فایل زیر ۲۰MB و قابل دریافت از تلگرام پیدا نشد.")

        # Download a spread of up to 12 eligible episodes; if one fails, try the next.
        if len(eligible) <= MAX_DOWNLOAD_CANDIDATES:
            ordered = eligible
        else:
            indexes = sorted(set(round(i * (len(eligible)-1)/(MAX_DOWNLOAD_CANDIDATES-1)) for i in range(MAX_DOWNLOAD_CANDIDATES)))
            ordered = [eligible[i] for i in indexes]
        downloaded = []
        for cand in ordered:
            row = cand["row"]
            target = temp / f"source_{int(row['id'])}.bin"
            try:
                download_file(token, cand["path"], target)
                dur = duration(target)
                if dur < SEGMENT_SECONDS:
                    raise RuntimeError(f"مدت فایل فقط {dur:.1f} ثانیه است")
                downloaded.append({"path": target, "duration": dur, "name": row["name"], "id": int(row["id"])})
                print(f"آماده استفاده: {row['name']} ({dur:.1f} ثانیه)")
            except Exception as exc:
                print(f"دانلود/خواندن ناموفق برای {row['name']}: {exc}")
        if not downloaded:
            fail("فایل‌های زیر ۲۰MB پیدا شدند، اما هیچ‌کدام قابل دانلود یا پردازش نبودند.")

        # Make exactly eight 4.5-second cuts (36 seconds). Use a spread
        # of sources when more than eight files were downloaded; when fewer
        # are available, take multiple distinct scenes from each source.
        segment_count = int(TARGET_SECONDS / SEGMENT_SECONDS)
        if len(downloaded) > segment_count:
            chosen_indexes = [round(i * (len(downloaded)-1) / (segment_count-1)) for i in range(segment_count)]
            sources_for_clips = [downloaded[i] for i in chosen_indexes]
        else:
            sources_for_clips = downloaded
        specs = []
        for n in range(segment_count):
            src_index = n % len(sources_for_clips)
            occurrence = n // len(sources_for_clips)
            src = sources_for_clips[src_index]
            max_start = max(0.0, src["duration"] - SEGMENT_SECONDS - 0.25)
            start = max_start * ((occurrence + 1) / (segment_count // len(downloaded) + 1))
            specs.append((src, start))

        clips = []
        for n, (src, start) in enumerate(specs, 1):
            clip = temp / f"clip_{n:02d}.mp4"
            if n == 1:
                title = series["name"]
            elif n >= segment_count - 1:
                title = ""
            else:
                title = PROMO_LINES[(n - 2) % len(PROMO_LINES)]
            overlay = temp / f"overlay_{n:02d}.png"
            make_text_overlay(overlay, title=title, cta=(n >= segment_count - 1))
            run(["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(src["path"]), "-loop", "1", "-i", str(overlay),
                 "-t", f"{SEGMENT_SECONDS:.2f}", "-filter_complex",
                 "[0:v]scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1,fps=30[base];[base][1:v]overlay=0:0:format=auto[v]",
                 "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                 "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-pix_fmt", "yuv420p", "-shortest", str(clip)])
            clips.append(clip)

        concat_list = temp / "clips.txt"
        concat_list.write_text("".join(f"file '{p.as_posix()}'\n" for p in clips), encoding="utf-8")
        joined = temp / "joined.mp4"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(joined)])

        # Persian titles have already been rendered as transparent PNG overlays
        # using Pillow's RAQM engine, which correctly shapes RTL Arabic-script text.
        run(["ffmpeg", "-y", "-i", str(joined), "-c", "copy", "-movflags", "+faststart", str(output)])
        print("تیترهای فارسی با شکل‌دهی صحیح حروف، فونت ضخیم، سایه و حاشیه امن روی تصویر قرار گرفتند؛ لینک ربات در ۹ ثانیه پایانی ثابت است.")

    print(f"قسمت‌های بررسی‌شده: {len(episodes)}")
    print(f"فایل‌های بیشتر از ۲۰MB: {oversized}")
    print(f"خطاهای بررسی مشخصات: {metadata_errors}")
    print(f"فایل‌های دانلود و پردازش‌شده: {len(downloaded)}")
    print(f"تعداد صحنه‌های استفاده‌شده: {len(clips)}")
    print(f"مدت هدف تیزر: حدود {TARGET_SECONDS:.0f} ثانیه")
    print(f"خروجی: {output}")
    print("این ابزار صحنه‌ها را خودکار و بر اساس زمان‌بندی انتخاب می‌کند؛ پیش از انتشار، ویدئو را بازبینی کنید.")

if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        fail(f"خطای HTTP از تلگرام: {e.code} {e.reason}")
    except Exception as e:
        fail(str(e))
