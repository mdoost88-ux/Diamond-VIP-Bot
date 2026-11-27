import os
import sqlite3
import logging
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "9286109408"))
CARD_NUMBER = os.getenv("CARD_NUMBER", "شماره کارت تنظیم نشده")
CHANNEL_ID = os.getenv("VIP_CHANNEL_ID")  # مثال: -1001234567890

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
log = logging.getLogger(__name__)

DB_PATH = os.getenv("DB_PATH", "diamond.db")
db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT,
    created TEXT
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    price INTEGER NOT NULL DEFAULT 0,
    file_id TEXT,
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
    receipt_file_id TEXT
);
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
""")
for months, price in ((3, 250000), (6, 450000), (12, 800000)):
    db.execute(
        "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
        (f"vip_{months}", str(price))
    )
db.commit()


def now():
    return datetime.now()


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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    db.execute(
        """INSERT INTO users(id,username,created) VALUES(?,?,?)
        ON CONFLICT(id) DO UPDATE SET username=excluded.username""",
        (user.id, user.username, now().isoformat())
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
            "SELECT * FROM products WHERE category='series' AND parent_id IS NULL AND active=1 ORDER BY id DESC"
        ).fetchall()
        title = "📺 فهرست سریال‌ها"
    else:
        rows = db.execute(
            "SELECT * FROM products WHERE category='episode' AND parent_id=? AND active=1 ORDER BY id",
            (parent_id,)
        ).fetchall()
        parent = db.execute("SELECT name FROM products WHERE id=?", (parent_id,)).fetchone()
        title = f"قسمت‌های {parent['name']}" if parent else "قسمت‌ها"

    buttons = [
        [InlineKeyboardButton(
            f"{row['name']} — {money(row['price'])}",
            callback_data=f"product_{row['id']}"
        )]
        for row in rows
    ]
    if category == "series" and not rows:
        title += "\nهنوز سریالی ثبت نشده است."
    if category == "episode" and not rows:
        title += "\nهنوز قسمتی ثبت نشده است."
    buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="home")])
    await query.edit_message_text(title, reply_markup=InlineKeyboardMarkup(buttons))


async def admin_panel(query):
    keyboard = [
        [InlineKeyboardButton("➕ افزودن فیلم", callback_data="add_movie")],
        [InlineKeyboardButton("➕ افزودن سریال", callback_data="add_series")],
        [InlineKeyboardButton("➕ افزودن قسمت به سریال", callback_data="add_episode")],
        [InlineKeyboardButton("💰 تغییر قیمت اشتراک", callback_data="prices")],
        [InlineKeyboardButton("📋 سفارش‌های در انتظار", callback_data="orders")],
        [InlineKeyboardButton("👥 تعداد مشتریان", callback_data="customers")],
        [InlineKeyboardButton("🔙 منوی اصلی", callback_data="home")]
    ]
    await query.edit_message_text(
        "⚙️ پنل مدیریت Diamond",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    action = q.data

    if action == "home":
        context.user_data.clear()
        await q.edit_message_text(
            "💎 منوی اصلی:",
            reply_markup=main_keyboard(is_admin(uid))
        )
        return

    if action == "admin":
        if not is_admin(uid):
            return
        await admin_panel(q)
        return

    if action in ("movies", "series"):
        await show_catalog(q, "movie" if action == "movies" else "series")
        return

    if action.startswith("episodes_"):
        await show_catalog(q, "episode", int(action.split("_")[1]))
        return

    if action.startswith("product_"):
        pid = int(action.split("_")[1])
        p = db.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (pid,)
        ).fetchone()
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
        pid = int(action.split("_")[1])
        p = db.execute(
            "SELECT * FROM products WHERE id=? AND active=1", (pid,)
        ).fetchone()
        if not p or not p["file_id"]:
            await q.message.reply_text("فایل این محتوا هنوز توسط مدیریت ثبت نشده است.")
            return
        cur = db.execute(
            "INSERT INTO orders(user_id,product_id,amount,created) VALUES(?,?,?,?)",
            (uid, pid, p["price"], now().isoformat())
        )
        db.commit()
        oid = cur.lastrowid
        context.user_data["waiting_receipt"] = oid
        await q.message.reply_text(
            f"💳 اطلاعات پرداخت سفارش {oid}\n\n"
            f"شماره کارت: {CARD_NUMBER}\n"
            f"مبلغ: {money(p['price'])}\n\n"
            "پس از پرداخت، تصویر رسید را همین‌جا ارسال کنید."
        )
        return

    if action == "vip":
        buttons = []
        for months in (3, 6, 12):
            price = int(db.execute(
                "SELECT value FROM settings WHERE key=?", (f"vip_{months}",)
            ).fetchone()["value"])
            buttons.append([InlineKeyboardButton(
                f"{months} ماهه — {money(price)}",
                callback_data=f"plan_{months}"
            )])
        buttons.append([InlineKeyboardButton("🔙 بازگشت", callback_data="home")])
        await q.edit_message_text(
            "👑 اشتراک Diamond VIP\nمدت اشتراک را انتخاب کنید:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
        return

    if action.startswith("plan_"):
        months = int(action.split("_")[1])
        if months not in (3, 6, 12):
            return
        price = int(db.execute(
            "SELECT value FROM settings WHERE key=?", (f"vip_{months}",)
        ).fetchone()["value"])
        cur = db.execute(
            "INSERT INTO orders(user_id,product_id,amount,created) VALUES(?,?,?,?)",
            (uid, -months, price, now().isoformat())
        )
        db.commit()
        oid = cur.lastrowid
        context.user_data["waiting_receipt"] = oid
        await q.message.reply_text(
            f"👑 اشتراک {months} ماهه\nشماره سفارش: {oid}\n"
            f"مبلغ: {money(price)}\nشماره کارت: {CARD_NUMBER}\n\n"
            "پس از پرداخت، تصویر رسید را ارسال کنید."
        )
        return

    if action == "history":
        rows = db.execute(
            "SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 20",
            (uid,)
        ).fetchall()
        if not rows:
            await q.message.reply_text("هنوز سفارشی ثبت نکرده‌اید.")
            return
        lines = ["🧾 سوابق خرید شما:"]
        for o in rows:
            status = {"pending": "در انتظار بررسی", "approved": "تأیید شده", "rejected": "رد شده"}.get(o["status"], o["status"])
            lines.append(f"سفارش {o['id']} | {money(o['amount'])} | {status}")
        sub = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (uid,)).fetchone()
        if sub:
            lines.append(f"\nپایان اشتراک VIP: {sub['end_date'][:10]}")
        await q.message.reply_text("\n".join(lines))
        return

    if action in ("add_movie", "add_series", "add_episode"):
        if not is_admin(uid):
            return
        if action == "add_movie":
            context.user_data["admin_state"] = "movie_name"
            await q.message.reply_text("نام فیلم را بفرستید.")
        elif action == "add_series":
            context.user_data["admin_state"] = "series_name"
            await q.message.reply_text("نام سریال را بفرستید.")
        else:
            series = db.execute(
                "SELECT id,name FROM products WHERE category='series' AND active=1 ORDER BY id DESC"
            ).fetchall()
            if not series:
                await q.message.reply_text("ابتدا یک سریال ثبت کنید.")
                return
            buttons = [[InlineKeyboardButton(s["name"], callback_data=f"choose_series_{s['id']}")] for s in series]
            await q.message.reply_text("سریال موردنظر را انتخاب کنید:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if action.startswith("choose_series_"):
        if not is_admin(uid):
            return
        context.user_data["parent_series"] = int(action.split("_")[-1])
        context.user_data["admin_state"] = "episode_name"
        await q.message.reply_text("نام یا شماره قسمت را بفرستید (مثلاً قسمت ۱).")
        return

    if action == "prices":
        if not is_admin(uid):
            return
        context.user_data["admin_state"] = "price_months"
        await q.message.reply_text("برای تغییر قیمت، مدت را به‌صورت 3 یا 6 یا 12 بفرستید.")
        return

    if action == "orders":
        if not is_admin(uid):
            return
        rows = db.execute("SELECT * FROM orders WHERE status='pending' ORDER BY id").fetchall()
        if not rows:
            await q.message.reply_text("سفارش در انتظار بررسی وجود ندارد.")
            return
        for o in rows:
            await q.message.reply_text(
                f"سفارش {o['id']} | کاربر {o['user_id']} | {money(o['amount'])}",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("✅ تأیید", callback_data=f"approve_{o['id']}"),
                    InlineKeyboardButton("❌ رد", callback_data=f"reject_{o['id']}")
                ]])
            )
        return

    if action == "customers":
        if not is_admin(uid):
            return
        count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        await q.message.reply_text(f"👥 تعداد مشتریان ثبت‌شده: {count}")
        return

    if action.startswith(("approve_", "reject_")):
        if not is_admin(uid):
            return
        approve = action.startswith("approve_")
        oid = int(action.split("_")[1])
        order = db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not order or order["status"] != "pending":
            await q.message.reply_text("این سفارش قبلاً بررسی شده یا وجود ندارد.")
            return
        if not approve:
            db.execute("UPDATE orders SET status='rejected' WHERE id=?", (oid,))
            db.commit()
            await context.bot.send_message(order["user_id"], f"❌ پرداخت سفارش {oid} تأیید نشد. لطفاً با مدیریت تماس بگیرید.")
            await q.message.reply_text("پرداخت رد شد.")
            return

        db.execute("UPDATE orders SET status='approved' WHERE id=?", (oid,))
        if order["product_id"] < 0:
            months = abs(order["product_id"])
            existing = db.execute("SELECT * FROM subscriptions WHERE user_id=?", (order["user_id"],)).fetchone()
            start_date = now()
            if existing:
                old_end = datetime.fromisoformat(existing["end_date"])
                if old_end > now():
                    start_date = old_end
            end_date = start_date + timedelta(days=30 * months)
            db.execute(
                """INSERT INTO subscriptions(user_id,start_date,end_date) VALUES(?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET start_date=excluded.start_date,end_date=excluded.end_date""",
                (order["user_id"], start_date.isoformat(), end_date.isoformat())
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
                    invite_text = f"\nلینک ورود به کانال VIP (یک‌بارمصرف):\n{link.invite_link}"
                except Exception:
                    log.exception("Could not create VIP invite link")
                    invite_text = "\nبرای دریافت لینک ورود به کانال با مدیریت تماس بگیرید."
            await context.bot.send_message(
                order["user_id"],
                f"✅ پرداخت اشتراک تأیید شد.\nاعتبار تا: {end_date.strftime('%Y-%m-%d')}{invite_text}"
            )
        else:
            p = db.execute("SELECT * FROM products WHERE id=?", (order["product_id"],)).fetchone()
            if p and p["file_id"]:
                try:
                    await context.bot.send_video(order["user_id"], p["file_id"], caption=f"✅ خرید شما تأیید شد: {p['name']}")
                except Exception:
                    log.exception("Media delivery failed")
                    await context.bot.send_message(order["user_id"], "پرداخت تأیید شد، اما ارسال فایل با خطا روبه‌رو شد. با مدیریت تماس بگیرید.")
            else:
                await context.bot.send_message(order["user_id"], "پرداخت تأیید شد، اما فایل محتوا ثبت نشده است. با مدیریت تماس بگیرید.")
        db.commit()
        await q.message.reply_text("✅ سفارش تأیید شد.")
        return


async def receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    oid = context.user_data.get("waiting_receipt")
    if not oid:
        return
    if not update.message.photo:
        await update.message.reply_text("لطفاً تصویر رسید پرداخت را ارسال کنید.")
        return
    order = db.execute(
        "SELECT * FROM orders WHERE id=? AND user_id=? AND status='pending'",
        (oid, update.effective_user.id)
    ).fetchone()
    if not order:
        context.user_data.pop("waiting_receipt", None)
        await update.message.reply_text("سفارش معتبر یا در انتظار بررسی پیدا نشد. دوباره از منو اقدام کنید.")
        return
    photo_id = update.message.photo[-1].file_id
    db.execute("UPDATE orders SET receipt_file_id=? WHERE id=?", (photo_id, oid))
    db.commit()
    context.user_data.pop("waiting_receipt", None)
    buttons = [[
        InlineKeyboardButton("✅ تأیید", callback_data=f"approve_{oid}"),
        InlineKeyboardButton("❌ رد", callback_data=f"reject_{oid}")
    ]]
    await context.bot.send_photo(
        ADMIN_ID, photo_id,
        caption=f"🧾 رسید سفارش {oid}\nمشتری: {order['user_id']}\nمبلغ: {money(order['amount'])}",
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    await update.message.reply_text("رسید دریافت شد و برای مدیریت ارسال شد. پس از بررسی، نتیجه اعلام می‌شود.")


async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    state = context.user_data.get("admin_state")
    if not state:
        return
    text = (update.message.text or "").strip()

    if state in ("movie_name", "series_name", "episode_name"):
        context.user_data["new_product_name"] = text
        context.user_data["pending_kind"] = {
            "movie_name": "movie",
            "series_name": "series",
            "episode_name": "episode"
        }[state]
        context.user_data["admin_state"] = "product_price"
        await update.message.reply_text("قیمت را فقط به عدد و به تومان بفرستید. برای سریال مادر، قیمت را صفر وارد کنید.")
        return

    if state == "product_price":
        try:
            price = int(text.replace(",", ""))
            if price < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("قیمت معتبر نیست؛ فقط عدد مثبت بفرستید.")
            return
        name = context.user_data.pop("new_product_name")
        if context.user_data.get("admin_state") == "product_price":
            # نوع محصول از حالت اولیه ذخیره شده است.
            kind = context.user_data.pop("new_product_kind", None)
        else:
            kind = None
        # سازگاری: نوع از مرحله نام‌گذاری ذخیره می‌شود.
        if not kind:
            kind = context.user_data.pop("pending_kind", "movie")
        parent = context.user_data.pop("parent_series", None)
        category = "episode" if parent else kind
        cur = db.execute(
            "INSERT INTO products(name,category,price,parent_id) VALUES(?,?,?,?)",
            (name, category, price, parent)
        )
        db.commit()
        pid = cur.lastrowid
        context.user_data["pending_file_product"] = pid
        context.user_data["admin_state"] = "product_file"
        await update.message.reply_text("حالا خود فایل ویدئویی را به‌صورت ویدئو برای ربات ارسال کنید تا ثبت شود.")
        return

    if state == "price_months":
        if text not in ("3", "6", "12"):
            await update.message.reply_text("فقط یکی از اعداد 3 یا 6 یا 12 را بفرستید.")
            return
        context.user_data["price_months"] = int(text)
        context.user_data["admin_state"] = "price_value"
        await update.message.reply_text("قیمت جدید را به تومان و فقط به عدد بفرستید.")
        return

    if state == "price_value":
        try:
            value = int(text.replace(",", ""))
            if value < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("عدد قیمت معتبر نیست.")
            return
        months = context.user_data.pop("price_months")
        db.execute(
            "UPDATE settings SET value=? WHERE key=?",
            (str(value), f"vip_{months}")
        )
        db.commit()
        context.user_data.pop("admin_state", None)
        await update.message.reply_text(f"قیمت اشتراک {months} ماهه به {money(value)} تغییر کرد.")
        return


async def admin_video(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if context.user_data.get("admin_state") != "product_file":
        return
    if not update.message.video:
        await update.message.reply_text("لطفاً فایل را به‌صورت Video ارسال کنید.")
        return
    pid = context.user_data.get("pending_file_product")
    db.execute("UPDATE products SET file_id=? WHERE id=?", (update.message.video.file_id, pid))
    db.commit()
    context.user_data.clear()
    await update.message.reply_text("✅ محتوا و فایل آن با موفقیت ثبت شد.", reply_markup=main_keyboard(True))


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("عملیات لغو شد.", reply_markup=main_keyboard(is_admin(update.effective_user.id)))


def run():
    if not TOKEN:
        raise RuntimeError("متغیر محیطی BOT_TOKEN تنظیم نشده است.")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CallbackQueryHandler(callbacks))
    app.add_handler(MessageHandler(filters.PHOTO, receipt))
    app.add_handler(MessageHandler(filters.VIDEO, admin_video))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, admin_text))
    app.run_polling()


if __name__ == "__main__":
    run()
