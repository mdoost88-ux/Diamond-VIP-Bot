#!/usr/bin/env python3
"""Read-only Diamond VIP teaser builder.
Scans every episode's Telegram file metadata, uses downloadable files (<=20 MB),
and makes an approximately 36-second 9:16 teaser with timed Persian promo titles.
"""
from __future__ import annotations
import json, os, re, shutil, sqlite3, subprocess, sys, tempfile, textwrap, urllib.parse, urllib.request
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
            run(["ffmpeg", "-y", "-ss", f"{start:.3f}", "-i", str(src["path"]), "-t", f"{SEGMENT_SECONDS:.2f}",
                 "-vf", "scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,setsar=1,fps=30",
                 "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
                 "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-pix_fmt", "yuv420p", str(clip)])
            clips.append(clip)

        concat_list = temp / "clips.txt"
        concat_list.write_text("".join(f"file '{p.as_posix()}'\n" for p in clips), encoding="utf-8")
        joined = temp / "joined.mp4"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(joined)])

        # Large, bold Persian headlines occupy the upper half of the frame.
        # Use DejaVu Sans: a broadly available Unicode font with Persian glyphs.
        # Keep TEASER_FONT as an optional override for hosts with another font.
        # Bold styling, larger type and extra line spacing improve readability.
        ass = output.with_suffix(".ass")
        font_name = os.getenv("TEASER_FONT", "DejaVu Sans")
        ass_lines = [
            "[Script Info]", "ScriptType: v4.00+", "PlayResX: 720", "PlayResY: 1280",
            "WrapStyle: 2", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
            # Larger bold headline; preserve the previously approved upper-half
            # position and gold color while adding a little more line spacing.
            f"Style: Promo,{font_name},76,&H0000BFFF,&H0000BFFF,&H00101010,&H70000000,-1,0,0,0,100,100,3,0,1,4.5,2.0,8,72,72,105,1",
            # Large final call-to-action, fixed in the lower portion for the
            # final nine seconds; address is not allowed to shrink or move.
            f"Style: CTA,{font_name},56,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,4.5,2.0,2,65,65,190,1",
            "", "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
        ]
        # Show a large centered headline on each scene; each headline is
        # constrained to three lines and kept away from both side edges.
        for i in range(segment_count):
            start = i * SEGMENT_SECONDS + 0.20
            end = (i + 1) * SEGMENT_SECONDS - 0.20
            if i == 0:
                line = series["name"]
            elif i >= segment_count - 2:
                continue
            else:
                line = PROMO_LINES[(i - 1) % len(PROMO_LINES)]
            safe_line = wrap_persian_title(line, max_chars=17, max_lines=3)
            ass_lines.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Promo,,72,72,105,,{safe_line}")
        # The bot address stays large, centered, and fixed for the final 9 sec.
        cta_start = max(0.0, TARGET_SECONDS - 9.0)
        cta_text = wrap_persian_title("ادامه سریال و تماشای قسمت‌های کامل", max_chars=19, max_lines=2)
        cta_text += r"\N@MyVIPMovieCenterBot"
        ass_lines.append(
            f"Dialogue: 1,{ass_time(cta_start)},{ass_time(TARGET_SECONDS)},CTA,,65,65,190,,{cta_text}"
        )
        ass.write_text("\n".join(ass_lines) + "\n", encoding="utf-8-sig")
        try:
            escaped = str(ass).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")
            run(["ffmpeg", "-y", "-i", str(joined), "-vf", f"subtitles='{escaped}'",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "128k",
                 "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)])
            ass.unlink(missing_ok=True)
            print("تیترهای درشت سه‌خطی با فونت DejaVu Sans ضخیم روی نیمه بالایی تصویر قرار گرفتند؛ آدرس ربات در ۹ ثانیه پایانی بزرگ و ثابت می‌ماند.")
        except Exception as exc:
            shutil.copy2(joined, output)
            print(f"هشدار: چسباندن تیترها روی ویدئو ممکن نشد: {exc}")
            print(f"فایل زیرنویس ASS جداگانه ذخیره شد: {ass}")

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
