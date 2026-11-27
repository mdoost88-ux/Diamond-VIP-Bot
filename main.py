import os
import sqlite3
import logging
from datetime import datetime, timedelta, timezone

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

# Required environment variables:
# BOT_TOKEN, ADMIN_ID, CARD_NUMBER, VIP_CHANNEL_ID
TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "9286109408"))
CARD_NUMBER = os.getenv("CARD_NUMBER", "شماره کارت تنظیم نشده")
CHANNEL_ID = os.getenv("VIP_CHANNEL_ID")
DB_PATH = os.getenv("DB_PATH", "/data/diamond.db" if os.path.isdir("/data") else "diamond.db")
os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
if CHANNEL_ID and CHANNEL_ID.lstrip("-").isdigit():
    CHANNEL_ID = int(CHANNEL_ID)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO
)
log = logging.getLogger("diamond")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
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
    category TEXT NOT NULL CHECK(category IN ('movie','series','episode')),
    price INTEGER NOT NULL DEFAULT 0,
    file_id TEXT,
    file_type TEXT DEFAULT 'video',
    parent_id INTEGER,
    active INTEGER NOT NULL DEFAULT 1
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
CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admin_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    details TEXT,
    created TEXT NOT NULL
);
""")

# Safe, additive migrations: preserve the existing SQLite database and its records.
def ensure_column(table, column, declaration):
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

ensure_column("products", "file_type", "TEXT NOT NULL DEFAULT 'video'")
ensure_column("orders", "receipt_type", "TEXT")
ensure_column("subscriptions", "status", "TEXT NOT NULL DEFAULT 'active'")
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA busy_timeout=5000")

for months, price in ((3, 250000), (6, 450000), (12, 800000)):
    db.execute(
        "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
        (f"vip_{months}", str(price))
    )
for months in range(1, 13):
    db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (f"vip_enabled_{months}", "1" if months in (3,6,12) else "0"))
db.commit()


def log_admin(admin_id, action, details=""):
    db.execute("INSERT INTO admin_logs(admin_id,action,details,created) VALUES(?,?,?,?)",
               (admin_id, action, details, stamp()))
    db.commit()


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


def is_admin(user_id):
    return user_id == ADMIN_ID


def money(value):
    return f"{int(value):,} تومان"


def main_keyboard(admin=False):
    rows = [
        [InlineKeyboardButton("🎬 فیلم‌ها", callback_data="movies")],
        [InlineKeyboardButton("📺 سریال‌ها", callback_data="series")],
        [InlineKeyboardButton("👑 اشتراک VIP", callback_data="vip")],
        [InlineKeyboardButton("🧾 سوابق خرید", callback_data="history")]
    ]
    if admin:
        rows.append([InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")])
    return InlineKeyboardMarkup(rows)


def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ افزودن فیلم", callback_data="add_movie"),
         InlineKeyboardButton("➕ افزودن سریال", callback_data="add_series")],
        [InlineKeyboardButton("➕ افزودن قسمت", callback_data="add_episode")],
        [InlineKeyboardButton("🗂 مدیریت محتوا", callback_data="manage_products")],
        [InlineKeyboardButton("💰 مدیریت قیمت فیلم و سریال", callback_data="product_prices")],
        [InlineKeyboardButton("👑 قیمت و پلن‌های VIP", callback_data="prices")],
        [InlineKeyboardButton("👑 مدیریت اشتراک‌ها", callback_data="manage_subscriptions")],
        [InlineKeyboardButton("➕ افزودن/تمدید دستی VIP", callback_data="manualsub")],
        [InlineKeyboardButton("📋 سفارش‌های در انتظار", callback_data="orders")],
        [InlineKeyboardButton("👥 مشتریان", callback_data="customers")],
        [InlineKeyboardButton("📊 گزارش فروش", callback_data="reports")],
        [InlineKeyboardButton("📈 داشبورد مدیریتی", callback_data="dashboard")],
        [InlineKeyboardButton("🔙 منوی اصلی", callback_data="home")]
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    db.execute(
        """INSERT INTO users(id,username,created) VALUES(?,?,?)
        ON CONFLICT(id) DO UPDATE SET username=excluded.username""",
        (user.id, user.username, stamp())
    )
    db.commit()
    context.user_data.clear()
    await update.message.reply_text(
        "💎 به مرکز Diamond خوش آمدید.\nیکی از بخش‌ها را انتخاب کنید:",
        reply_markup=main_keyboard(is_admin(user.id))
    )


async def show_catalog(query, category, parent_id=None):
    if category == "movie":
        rows = db.execute(
            "SELECT * FROM products WHERE category='movie' AND active=1 ORDER BY id DESC"
        ).fetchall()
        title = "🎬 فهرست فیلم‌ها"
    elif category == "series":
        rows = db.execute(
            "SELECT * FROM products WHERE category='series' AND active=1 ORDER BY id DESC"
        ).fetchall()
        title = "📺 فهرست سریال‌ها"
    else:
        rows = db.execute(
            "SELECT * FROM products WHERE category='episode' AND parent_id=? AND active=1 ORDER BY id",
            (parent_id,)
        ).fetchall()
        parent = db.execute("SELECT name FROM products WHERE id=?", (parent_id,)).fetchone()
        title = f"قسمت‌های {parent['name']}" if parent else "قسمت‌ها"

    buttons = []
    for row in rows:
        label = row["name"] if row["category"] == "series" else f"{row['name']} — {money(row['price'])}"
        buttons.append([InlineKeyboardButton(label, callback_data=f"product_{row['id']}")])
    if not rows:
        title += "\nمحتوایی ثبت نشده است."
    buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="home" if category != "episode" else "series")])
    await query.edit_message_text(title, reply_markup=InlineKeyboardMarkup(buttons))


async def deliver_media(bot, chat_id, product, caption):
    if product["file_type"] == "document":
        await bot.send_document(chat_id, product["file_id"], caption=caption)
    else:
        await bot.send_video(chat_id, product["file_id"], caption=caption)


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid, action = q.from_user.id, q.data

    if action == "home":
        context.user_data.clear()
        await q.edit_message_text("💎 منوی اصلی:", reply_markup=main_keyboard(is_admin(uid)))
        return

    if action == "admin":
        if not is_admin(uid):
            return
        await q.edit_message_text("⚙️ پنل مدیریت Diamond", reply_markup=admin_keyboard())
        return

    if action in ("movies", "series"):
        await show_catalog(q, "movie" if action == "movies" else "series")
        return

    if action.startswith("episodes_"):
        await show_catalog(q, "episode", int(action.split("_", 1)[1]))
        return

    if action.startswith("product_"):
        pid = int(action.split("_", 1)[1])
        p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            await q.edit_message_text("این محتوا در دسترس نیست.")
            return
        if p["category"] == "series":
            await q.edit_message_text(
                f"📺 {p['name']}",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("مشاهده قسمت‌ها", callback_data=f"episodes_{pid}")],
                    [InlineKeyboardButton("🔙 بازگشت", callback_data="series")]
                ])
            )
            return
        await q.edit_message_text(
            f"🎬 {p['name']}\n💰 قیمت: {money(p['price'])}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💳 خرید", callback_data=f"buy_{pid}")],
                [InlineKeyboardButton("🔙 بازگشت", callback_data="movies" if p["category"] == "movie" else f"episodes_{p['parent_id']}")]
            ])
        )
        return

    if action.startswith("buy_"):
        pid = int(action.split("_", 1)[1])
        p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p or p["category"] == "series" or not p["file_id"]:
            await q.message.reply_text("این محتوا هنوز برای خرید آماده نیست.")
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

    if action == "vip":
        buttons = []
        row_buttons = []
        for months in range(1, 13):
            price_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_{months}",)).fetchone()
            enabled_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_enabled_{months}",)).fetchone()
            if not price_row or int(price_row["value"]) <= 0 or not enabled_row or enabled_row["value"] != "1":
                continue
            row_buttons.append(InlineKeyboardButton(f"{months} ماه", callback_data=f"plan_{months}"))
            if len(row_buttons) == 3:
                buttons.append(row_buttons); row_buttons = []
        if row_buttons:
            buttons.append(row_buttons)
        if not buttons:
            await q.edit_message_text("در حال حاضر پلن فعالی برای خرید وجود ندارد.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔙 بازگشت", callback_data="home")]]))
            return
        buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="home")])
        await q.edit_message_text("👑 اشتراک Diamond VIP\nمدت اشتراک را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action.startswith("plan_"):
        months = int(action.split("_", 1)[1])
        if months not in range(1, 13):
            return
        price_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_{months}",)).fetchone()
        enabled_row = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_enabled_{months}",)).fetchone()
        if not price_row or int(price_row["value"]) <= 0 or not enabled_row or enabled_row["value"] != "1":
            await q.message.reply_text("این پلن در حال حاضر فعال نیست.")
            return
        price = int(price_row["value"])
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

    if action == "history":
        rows = db.execute("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 30", (uid,)).fetchall()
        lines = ["🧾 سوابق خرید شما:"]
        if not rows:
            lines.append("هنوز سفارشی ثبت نکرده‌اید.")
        for o in rows:
            status = {"pending": "در انتظار بررسی", "approved": "تأیید شده", "rejected": "رد شده"}.get(o["status"], o["status"])
            lines.append(f"سفارش {o['id']} | {money(o['amount'])} | {status}")
        sub = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (uid,)).fetchone()
        if sub:
            lines.append(f"پایان اشتراک VIP: {parse_date(sub['end_date']).strftime('%Y-%m-%d')}")
        await q.message.reply_text("\n".join(lines))
        return

    if action in ("add_movie", "add_series", "add_episode"):
        if not is_admin(uid):
            return
        if action == "add_episode":
            series = db.execute("SELECT id,name FROM products WHERE category='series' AND active=1 ORDER BY id DESC").fetchall()
            if not series:
                await q.message.reply_text("ابتدا یک سریال ثبت کنید.")
                return
            buttons = [[InlineKeyboardButton(s["name"], callback_data=f"choose_series_{s['id']}")] for s in series]
            await q.message.reply_text("سریال را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(buttons))
            return
        context.user_data["admin_state"] = "new_name"
        context.user_data["new_kind"] = "movie" if action == "add_movie" else "series"
        await q.message.reply_text("نام فیلم یا سریال را بفرستید.")
        return

    if action.startswith("choose_series_"):
        if not is_admin(uid):
            return
        context.user_data["parent_series"] = int(action.rsplit("_", 1)[1])
        context.user_data["new_kind"] = "episode"
        context.user_data["admin_state"] = "new_name"
        await q.message.reply_text("نام یا شماره قسمت را بفرستید.")
        return

    if action == "prices":
        if not is_admin(uid): return
        buttons = []
        for m in range(1,13):
            pr = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_{m}",)).fetchone()
            en = db.execute("SELECT value FROM settings WHERE key=?", (f"vip_enabled_{m}",)).fetchone()
            label = f"{m} ماه | {money(pr['value']) if pr and int(pr['value'])>0 else 'قیمت ثبت نشده'} | {'فعال' if en and en['value']=='1' else 'غیرفعال'}"
            buttons.append([InlineKeyboardButton(label, callback_data=f"vip_edit_{m}")])
        buttons.append([InlineKeyboardButton("🔙 پنل مدیریت", callback_data="admin")])
        await q.message.reply_text("مدیریت ۱۲ پلن VIP؛ برای ویرایش قیمت یا وضعیت انتخاب کنید:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action.startswith("vip_edit_"):
        if not is_admin(uid): return
        m=int(action.rsplit("_",1)[1])
        pr=db.execute("SELECT value FROM settings WHERE key=?",(f"vip_{m}",)).fetchone()
        en=db.execute("SELECT value FROM settings WHERE key=?",(f"vip_enabled_{m}",)).fetchone()
        buttons=[[InlineKeyboardButton("✏️ تغییر قیمت",callback_data=f"vip_setprice_{m}")],
                 [InlineKeyboardButton("🔄 فعال/غیرفعال",callback_data=f"vip_toggle_{m}")],
                 [InlineKeyboardButton("🔙 فهرست پلن‌ها",callback_data="prices")]]
        await q.message.reply_text(f"پلن {m} ماهه\nقیمت: {money(pr['value']) if pr else 'ثبت نشده'}\nوضعیت: {'فعال' if en and en['value']=='1' else 'غیرفعال'}",reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action.startswith("vip_setprice_"):
        if not is_admin(uid): return
        context.user_data['admin_state']='vip_price_value'; context.user_data['vip_months']=int(action.rsplit('_',1)[1])
        await q.message.reply_text("قیمت جدید را به تومان و فقط با عدد مثبت بفرستید.")
        return

    if action.startswith("vip_toggle_"):
        if not is_admin(uid): return
        m=int(action.rsplit('_',1)[1]); row=db.execute("SELECT value FROM settings WHERE key=?",(f"vip_enabled_{m}",)).fetchone()
        new='0' if row and row['value']=='1' else '1'
        db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(f"vip_enabled_{m}",new))
        log_admin(uid,"vip_plan_toggle",f"months={m}, enabled={new}")
        await q.message.reply_text(f"پلن {m} ماهه {'فعال' if new=='1' else 'غیرفعال'} شد.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("بازگشت",callback_data=f"vip_edit_{m}")]]))
        return

    if action == "product_prices":
        if not is_admin(uid): return
        buttons=[[InlineKeyboardButton("همه فیلم‌ها",callback_data="bulkprice_movie"),InlineKeyboardButton("انتخاب فیلم‌ها",callback_data="pickprice_movie")],
                 [InlineKeyboardButton("همه سریال‌ها",callback_data="bulkprice_series"),InlineKeyboardButton("انتخاب سریال‌ها",callback_data="pickprice_series")],
                 [InlineKeyboardButton("قسمت‌های یک سریال",callback_data="pickprice_episode")],
                 [InlineKeyboardButton("🔙 پنل مدیریت",callback_data="admin")]]
        await q.message.reply_text("مدیریت قیمت محتوا: دامنه اعمال قیمت را انتخاب کنید.",reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action.startswith("bulkprice_"):
        if not is_admin(uid): return
        cat=action.split('_',1)[1]
        context.user_data['admin_state']='bulk_price_value'; context.user_data['bulk_category']=cat
        await q.message.reply_text("قیمت جدید را به تومان و فقط عدد مثبت بفرستید. پیش از اعمال، تعداد موارد برای تأیید نمایش داده می‌شود.")
        return

    if action.startswith("pickprice_"):
        if not is_admin(uid): return
        cat=action.split('_',1)[1]
        if cat=='episode':
            rows=db.execute("SELECT id,name FROM products WHERE category='series' AND active=1 ORDER BY id DESC LIMIT 50").fetchall()
            buttons=[[InlineKeyboardButton(r['name'],callback_data=f"episodeprice_series_{r['id']}")] for r in rows]
            await q.message.reply_text("سریال را برای مدیریت قیمت قسمت‌ها انتخاب کنید:",reply_markup=InlineKeyboardMarkup(buttons)); return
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
        await q.message.reply_text(f"تعداد موارد انتخاب‌شده: {len(selected)}. قیمت جدید را به تومان بفرستید."); return

    if action.startswith("episodeprice_series_"):
        if not is_admin(uid): return
        sid=int(action.rsplit('_',1)[1]); rows=db.execute("SELECT id,name,price FROM products WHERE category='episode' AND parent_id=? AND active=1 ORDER BY id",(sid,)).fetchall()
        buttons=[[InlineKeyboardButton(f"{r['name']} | {money(r['price'])}",callback_data=f"selectprice_episode_{r['id']}")] for r in rows]
        context.user_data['price_selection']=[]; context.user_data['price_category']='episode'
        buttons.append([InlineKeyboardButton("اتمام انتخاب",callback_data="finish_price_selection")])
        await q.message.reply_text("قسمت‌ها را انتخاب کنید:",reply_markup=InlineKeyboardMarkup(buttons)); return

    if action.startswith("manualsub"):
        if not is_admin(uid): return
        context.user_data['admin_state']='manual_user_id'
        await q.message.reply_text("شناسه عددی تلگرام مشتری را بفرستید.")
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
            await q.message.reply_text("هنوز اشتراک VIP ثبت نشده است.")
            return
        lines = ["👑 مدیریت اشتراک‌های VIP (۳۰ مورد آخر):"]
        current = now()
        for sub in rows:
            active = sub["status"] == "active" and parse_date(sub["end_date"]) > current
            status = "فعال" if active else "منقضی"
            username = f"@{sub['username']}" if sub["username"] else "بدون نام کاربری"
            end = parse_date(sub["end_date"]).strftime("%Y-%m-%d")
            lines.append(
                f"کاربر: {sub['user_id']} ({username}) | {status} | پایان: {end}"
            )
        await q.message.reply_text("\n".join(lines))
        return

    if action == "orders":
        if not is_admin(uid):
            return
        rows = db.execute("SELECT * FROM orders WHERE status='pending' ORDER BY id").fetchall()
        if not rows:
            await q.message.reply_text("سفارش در انتظار بررسی وجود ندارد.")
            return
        for o in rows:
            receipt_note = "رسید دریافت شده" if o["receipt_file_id"] else "⚠️ هنوز رسیدی ارسال نشده"
            await q.message.reply_text(
                f"سفارش {o['id']} | کاربر {o['user_id']} | {money(o['amount'])}\n{receipt_note}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ تأیید", callback_data=f"approve_{o['id']}"),
                    InlineKeyboardButton("❌ رد", callback_data=f"reject_{o['id']}")
                ]]) if o["receipt_file_id"] else None
            )
        return

    if action == "customers":
        if not is_admin(uid):
            return
        count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        active = db.execute(
            "SELECT COUNT(*) FROM subscriptions WHERE status='active' AND end_date>?",
            (stamp(),)
        ).fetchone()[0]
        await q.message.reply_text(f"👥 کل مشتریان: {count}\nاشتراک‌های فعال: {active}")
        return

    if action == "dashboard":
        if not is_admin(uid): return
        users=db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        products=db.execute("SELECT COUNT(*) FROM products WHERE active=1").fetchone()[0]
        pending=db.execute("SELECT COUNT(*) FROM orders WHERE status='pending'").fetchone()[0]
        active=db.execute("SELECT COUNT(*) FROM subscriptions WHERE status='active' AND end_date>?",(stamp(),)).fetchone()[0]
        sales=db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0]
        await q.message.reply_text(f"📈 داشبورد Diamond\nکاربران: {users}\nمحتوای فعال: {products}\nسفارش‌های در انتظار: {pending}\nاشتراک‌های فعال: {active}\nفروش تأییدشده: {money(sales)}")
        return

    if action == "reports":
        if not is_admin(uid):
            return
        today = now()
        month_start = today.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        year_start = today.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        month = db.execute("SELECT COUNT(*) n, COALESCE(SUM(amount),0) total FROM orders WHERE status='approved' AND created>=?", (month_start,)).fetchone()
        year = db.execute("SELECT COUNT(*) n, COALESCE(SUM(amount),0) total FROM orders WHERE status='approved' AND created>=?", (year_start,)).fetchone()
        await q.message.reply_text(
            f"📊 گزارش فروش\nاین ماه: {month['n']} سفارش | {money(month['total'])}\n"
            f"امسال: {year['n']} سفارش | {money(year['total'])}"
        )
        return

    if action == "manage_products":
        if not is_admin(uid):
            return
        rows = db.execute("SELECT * FROM products WHERE active=1 ORDER BY id DESC LIMIT 30").fetchall()
        if not rows:
            await q.message.reply_text("محتوایی ثبت نشده است.")
            return
        for p in rows:
            await q.message.reply_text(
                f"{p['id']} | {p['name']} | {p['category']} | {money(p['price'])}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("⛔ غیرفعال‌سازی", callback_data=f"deactivate_{p['id']}")
                ]])
            )
        return

    if action.startswith("deactivate_"):
        if not is_admin(uid):
            return
        pid = int(action.split("_", 1)[1])
        db.execute("UPDATE products SET active=0 WHERE id=?", (pid,))
        db.commit()
        await q.message.reply_text("محتوا از فهرست مشتریان خارج شد.")
        return

    if action.startswith(("approve_", "reject_")):
        if not is_admin(uid):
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
            db.commit()
            await context.bot.send_message(order["user_id"], f"❌ پرداخت سفارش {oid} تأیید نشد.")
            await q.message.reply_text("پرداخت رد شد.")
            return

        # Keep order pending if fulfillment fails, so admin can retry safely.
        if order["product_id"] < 0:
            months = abs(order["product_id"])
            existing = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (order["user_id"],)).fetchone()
            start_date = now()
            if existing and parse_date(existing["end_date"]) > now():
                start_date = parse_date(existing["end_date"])
            end_date = add_calendar_months(start_date, months)
            invite_text = ""
            if CHANNEL_ID:
                try:
                    link = await context.bot.create_chat_invite_link(
                        chat_id=CHANNEL_ID, member_limit=1, expire_date=now() + timedelta(days=1)
                    )
                    invite_text = f"\nلینک ورود یک‌بارمصرف کانال VIP:\n{link.invite_link}"
                except Exception:
                    log.exception("VIP invite creation failed")
                    await q.message.reply_text("ساخت لینک VIP ناموفق بود؛ سفارش هنوز تأیید نشده است.")
                    return
            db.execute(
                """INSERT INTO subscriptions(user_id,start_date,end_date) VALUES(?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    start_date=excluded.start_date,
                    end_date=excluded.end_date,
                    status='active'""",
                (order["user_id"], stamp(start_date), stamp(end_date))
            )
            db.execute("UPDATE orders SET status='approved' WHERE id=?", (oid,))
            db.commit()
            await context.bot.send_message(
                order["user_id"],
                f"✅ اشتراک تأیید شد.\nاعتبار تا: {end_date.strftime('%Y-%m-%d')}{invite_text}"
            )
        else:
            p = db.execute("SELECT * FROM products WHERE id=?", (order["product_id"],)).fetchone()
            if not p or not p["file_id"]:
                await q.message.reply_text("فایل محتوا پیدا نشد؛ سفارش تأیید نشد.")
                return
            try:
                await deliver_media(context.bot, order["user_id"], p, f"✅ خرید شما: {p['name']}")
            except Exception:
                log.exception("Media delivery failed")
                await q.message.reply_text("ارسال فایل ناموفق بود؛ سفارش تأیید نشد تا دوباره تلاش شود.")
                return
            db.execute("UPDATE orders SET status='approved' WHERE id=?", (oid,))
            db.commit()
        await q.message.reply_text("✅ سفارش تأیید و تحویل شد.")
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
    db.commit()
    context.user_data.pop("waiting_receipt", None)
    buttons = [[InlineKeyboardButton("✅ تأیید", callback_data=f"approve_{oid}"),
                InlineKeyboardButton("❌ رد", callback_data=f"reject_{oid}")]]
    caption = f"🧾 رسید سفارش {oid}\nمشتری: {order['user_id']}\nمبلغ: {money(order['amount'])}"
    if file_type == "photo":
        await context.bot.send_photo(ADMIN_ID, file_id, caption=caption, reply_markup=InlineKeyboardMarkup(buttons))
    else:
        await context.bot.send_document(ADMIN_ID, file_id, caption=caption, reply_markup=InlineKeyboardMarkup(buttons))
    await msg.reply_text("رسید دریافت و برای مدیریت ارسال شد. پس از بررسی نتیجه اعلام می‌شود.")


async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    state = context.user_data.get("admin_state")
    if not state:
        return
    text_value = (update.message.text or "").strip()

    if state == "vip_price_value":
        try: value=int(text_value.replace(",","")); assert value>0
        except Exception:
            await update.message.reply_text("قیمت باید عددی مثبت باشد."); return
        m=context.user_data.pop('vip_months'); db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(f"vip_{m}",str(value)))
        log_admin(update.effective_user.id,"vip_price_change",f"months={m}, price={value}")
        db.commit(); context.user_data.pop('admin_state',None)
        await update.message.reply_text(f"قیمت پلن {m} ماهه ثبت شد: {money(value)}"); return

    if state in ("bulk_price_value", "selected_price_value"):
        try: value=int(text_value.replace(",","")); assert value>0
        except Exception:
            await update.message.reply_text("قیمت باید عددی مثبت باشد."); return
        if state=="bulk_price_value":
            cat=context.user_data['bulk_category']; rows=db.execute("SELECT id FROM products WHERE category=? AND active=1",(cat,)).fetchall(); ids=[r['id'] for r in rows]
        else: ids=context.user_data.get('price_selection',[]); cat=context.user_data.get('price_category','')
        if not ids:
            context.user_data.clear(); await update.message.reply_text("مورد فعالی برای تغییر قیمت پیدا نشد."); return
        context.user_data['pending_price_ids']=ids; context.user_data['pending_price_value']=value; context.user_data['admin_state']='confirm_bulk_price'
        await update.message.reply_text(f"⚠️ تأیید تغییر قیمت\nتعداد: {len(ids)}\nقیمت جدید برای هر مورد: {money(value)}\nبرای اجرا «تأیید» و برای لغو /cancel را بفرستید.")
        return

    if state == "confirm_bulk_price":
        if text_value not in ("تأیید","تایید","بله"):
            await update.message.reply_text("برای اجرای تغییر دقیقاً «تأیید» را بفرستید یا /cancel کنید."); return
        ids=context.user_data['pending_price_ids']; value=context.user_data['pending_price_value']
        db.executemany("UPDATE products SET price=? WHERE id=?",[(value,pid) for pid in ids]); log_admin(update.effective_user.id,"bulk_price_change",f"ids={ids}, price={value}"); db.commit(); context.user_data.clear()
        await update.message.reply_text(f"✅ قیمت {len(ids)} مورد به {money(value)} تغییر کرد. سفارش‌های قبلی بدون تغییر ماندند."); return

    if state == "manual_user_id":
        try: user_id=int(text_value)
        except ValueError:
            await update.message.reply_text("شناسه باید عددی باشد."); return
        context.user_data['manual_user_id']=user_id; context.user_data['admin_state']='manual_months'
        await update.message.reply_text("مدت اشتراک را به ماه (۱ تا ۱۲) بفرستید."); return

    if state == "manual_months":
        try: months=int(text_value); assert 1<=months<=12
        except Exception:
            await update.message.reply_text("مدت باید عددی بین ۱ تا ۱۲ باشد."); return
        user_id=context.user_data['manual_user_id']; current=now(); sub=db.execute("SELECT * FROM subscriptions WHERE user_id=?",(user_id,)).fetchone()
        start=parse_date(sub['end_date']) if sub and sub['status']=='active' and parse_date(sub['end_date'])>current else current
        end=add_calendar_months(start,months)
        db.execute("INSERT INTO subscriptions(user_id,start_date,end_date,status) VALUES(?,?,?,'active') ON CONFLICT(user_id) DO UPDATE SET start_date=excluded.start_date,end_date=excluded.end_date,status='active'",(user_id,stamp(start),stamp(end)))
        log_admin(update.effective_user.id,"manual_vip_grant",f"user={user_id}, months={months}, end={stamp(end)}"); db.commit(); context.user_data.clear()
        invite_text=''
        if CHANNEL_ID:
            try:
                link=await context.bot.create_chat_invite_link(chat_id=CHANNEL_ID,member_limit=1,expire_date=now()+timedelta(days=1)); invite_text=f"\nلینک ورود یک‌بارمصرف: {link.invite_link}"
            except Exception:
                log.exception("Manual VIP invite failed")
                await update.message.reply_text("اشتراک در دیتابیس ثبت شد، اما ساخت لینک دعوت ناموفق بود. مجوز ربات و شناسه کانال را بررسی کنید."); return
        try: await context.bot.send_message(user_id,f"✅ اشتراک VIP شما به‌صورت دستی فعال/تمدید شد تا {end.strftime('%Y-%m-%d')}.{invite_text}")
        except Exception: pass
        await update.message.reply_text(f"✅ اشتراک کاربر {user_id} تا {end.strftime('%Y-%m-%d')} ثبت شد.{invite_text}"); return

    if state == "new_name":
        if not text_value:
            await update.message.reply_text("نام خالی است؛ دوباره بفرستید.")
            return
        context.user_data["new_product_name"] = text_value
        kind = context.user_data.get("new_kind")
        if kind == "series":
            cur = db.execute(
                "INSERT INTO products(name,category,price) VALUES(?,?,0)", (text_value, "series")
            )
            db.commit()
            context.user_data.clear()
            await update.message.reply_text("✅ سریال ثبت شد. حالا از پنل «افزودن قسمت» را انتخاب کنید.",
                                            reply_markup=main_keyboard(True))
            return
        context.user_data["admin_state"] = "new_price"
        await update.message.reply_text("قیمت را فقط به عدد و به تومان بفرستید.")
        return

    if state == "new_price":
        try:
            price = int(text_value.replace(",", ""))
            if price < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت معتبر نیست؛ عدد صفر یا بیشتر بفرستید.")
            return
        kind = context.user_data.get("new_kind")
        parent = context.user_data.get("parent_series")
        category = "episode" if parent else kind
        cur = db.execute(
            "INSERT INTO products(name,category,price,parent_id) VALUES(?,?,?,?)",
            (context.user_data["new_product_name"], category, price, parent)
        )
        db.commit()
        context.user_data["pending_file_product"] = cur.lastrowid
        context.user_data["admin_state"] = "product_file"
        await update.message.reply_text("اکنون فایل ویدئویی یا فایل به‌صورت Document را ارسال کنید.")
        return

    if state == "price_months":
        if text_value not in ("3", "6", "12"):
            await update.message.reply_text("فقط 3 یا 6 یا 12 را بفرستید.")
            return
        context.user_data["price_months"] = int(text_value)
        context.user_data["admin_state"] = "price_value"
        await update.message.reply_text("قیمت جدید را به تومان و فقط به عدد بفرستید.")
        return

    if state == "price_value":
        try:
            value = int(text_value.replace(",", ""))
            if value < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("عدد قیمت معتبر نیست.")
            return
        months = context.user_data.pop("price_months")
        db.execute("UPDATE settings SET value=? WHERE key=?", (str(value), f"vip_{months}"))
        db.commit()
        context.user_data.clear()
        await update.message.reply_text(f"قیمت اشتراک {months} ماهه به {money(value)} تغییر کرد.")
        return


async def admin_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or context.user_data.get("admin_state") != "product_file":
        return
    msg = update.message
    if msg.video:
        file_id, file_type = msg.video.file_id, "video"
    elif msg.document:
        file_id, file_type = msg.document.file_id, "document"
    else:
        await msg.reply_text("لطفاً ویدئو یا فایل را به‌صورت Document بفرستید.")
        return
    pid = context.user_data.get("pending_file_product")
    db.execute("UPDATE products SET file_id=?,file_type=? WHERE id=?", (file_id, file_type, pid))
    db.commit()
    context.user_data.clear()
    await msg.reply_text("✅ محتوا و فایل آن ثبت شد.", reply_markup=main_keyboard(True))


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("عملیات لغو شد.", reply_markup=main_keyboard(is_admin(update.effective_user.id)))


async def expire_subscriptions(context: ContextTypes.DEFAULT_TYPE):
    """Remove expired subscribers from the VIP channel and preserve their history."""
    if not CHANNEL_ID:
        log.warning("VIP_CHANNEL_ID is missing; expiry check skipped.")
        return

    rows = db.execute(
        """SELECT user_id FROM subscriptions
           WHERE status='active' AND end_date<=?""",
        (stamp(),)
    ).fetchall()

    for row in rows:
        user_id = row["user_id"]
        try:
            # Ban + unban removes the member while allowing a later renewed subscription.
            await context.bot.ban_chat_member(CHANNEL_ID, user_id)
            await context.bot.unban_chat_member(CHANNEL_ID, user_id, only_if_banned=True)
            db.execute(
                "UPDATE subscriptions SET status='expired' WHERE user_id=?",
                (user_id,)
            )
            db.commit()
            log.info("Expired VIP access removed for user %s", user_id)
            try:
                await context.bot.send_message(
                    user_id,
                    "⏰ اشتراک VIP شما به پایان رسیده است. برای تمدید، از منوی اشتراک VIP اقدام کنید."
                )
            except Exception:
                log.warning("Could not notify expired subscriber %s", user_id)
        except Exception:
            log.exception("Could not remove expired VIP user %s", user_id)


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
            invite_text = f"\\nلینک ورود جدید و یک‌بارمصرف: {link.invite_link}"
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
            f"اعتبار تا: {parse_date(backup['original_end_date']).strftime('%Y-%m-%d')}"
            f"{invite_text}"
        )
    except Exception:
        log.warning("Could not send restore notification to user %s", user_id)

    await update.message.reply_text(
        f"✅ تاریخ اصلی اشتراک کاربر {user_id} بازگردانده شد.{invite_text}"
    )


async def report_channel_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Report the private channel numeric ID when the bot receives a channel post."""
    chat = update.effective_chat
    if chat is None:
        return
    channel_id = str(chat.id)
    log.info("VIP_CHANNEL_ID_DISCOVERED chat_id=%s title=%s", channel_id, chat.title or "")
    try:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=f"شناسه عددی کانال دریافت شد:\n{channel_id}\n\nاین مقدار را در FadeHost برای VIP_CHANNEL_ID قرار بده."
        )
    except Exception:
        log.exception("Could not send channel ID to admin")


def run():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is missing.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("test_expire", test_expire))
    app.add_handler(CommandHandler("restore_test", restore_test))
    # Capture channel posts before generic media/text handlers.
    app.add_handler(MessageHandler(filters.ChatType.CHANNEL, report_channel_id))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, receipt))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, admin_media))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_text))
    if app.job_queue:
        app.job_queue.run_repeating(expire_subscriptions, interval=3600, first=60)
    else:
        log.warning("JobQueue unavailable; automatic VIP expiry is disabled.")
    app.run_polling()


if __name__ == "__main__":
    run()
