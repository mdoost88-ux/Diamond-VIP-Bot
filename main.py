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

CHANNEL_ID = os.getenv("VIP_CHANNEL_ID")

logging.basicConfig(level=logging.INFO)

db = sqlite3.connect("diamond.db", check_same_thread=False)
db.row_factory = sqlite3.Row

db.executescript("""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT
);

CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT,
    category TEXT,
    price INTEGER,
    file_id TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    product_id INTEGER,
    amount INTEGER,
    status TEXT DEFAULT 'pending',
    created TEXT
);

CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    start_date TEXT,
    end_date TEXT
);
""")
db.commit()


def is_admin(user_id):
    return user_id == ADMIN_ID


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    db.execute(
        "INSERT OR REPLACE INTO users VALUES (?, ?)",
        (user.id, user.username)
    )
    db.commit()

    keyboard = [
        [InlineKeyboardButton("🎬 فیلم‌ها", callback_data="movies")],
        [InlineKeyboardButton("📺 سریال‌ها", callback_data="series")],
        [InlineKeyboardButton("👑 اشتراک VIP", callback_data="vip")],
        [InlineKeyboardButton("🧾 سوابق خرید", callback_data="history")],
    ]

    if is_admin(user.id):
        keyboard.append([
            InlineKeyboardButton("⚙️ پنل مدیریت", callback_data="admin")
        ])

    await update.message.reply_text(
        "💎 به مرکز Diamond خوش آمدید\n\n"
        "لطفاً یکی از بخش‌های زیر را انتخاب کنید:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def menu(update, context):
    query = update.callback_query
    await query.answer()

    user_id = query.from_user.id
    action = query.data

    if action == "admin" and not is_admin(user_id):
        return

    if action in ["movies", "series"]:
        category = "movie" if action == "movies" else "series"

        rows = db.execute(
            "SELECT * FROM products WHERE category=?",
            (category,)
        ).fetchall()

        buttons = [
            [InlineKeyboardButton(
                f"{p['name']} | {p['price']:,} تومان",
                callback_data=f"product_{p['id']}"
            )]
            for p in rows
        ]

        buttons.append([
            InlineKeyboardButton("🔙 بازگشت", callback_data="home")
        ])

        await query.edit_message_text(
            "🎬 فهرست محتوا:",
            reply_markup=InlineKeyboardMarkup(buttons)
        )

    elif action.startswith("product_"):
        product_id = int(action.split("_")[1])

        product = db.execute(
            "SELECT * FROM products WHERE id=?",
            (product_id,)
        ).fetchone()

        if not product:
            await query.message.reply_text("محتوا پیدا نشد.")
            return

        keyboard = [[
            InlineKeyboardButton(
                "💳 خرید و پرداخت",
                callback_data=f"buy_{product_id}"
            )
        ]]

        await query.edit_message_text(
            f"🎬 {product['name']}\n\n"
            f"💰 قیمت: {product['price']:,} تومان",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif action.startswith("buy_"):
        product_id = int(action.split("_")[1])

        product = db.execute(
            "SELECT * FROM products WHERE id=?",
            (product_id,)
        ).fetchone()

        if not product:
            return

        cursor = db.execute(
            """INSERT INTO orders
            (user_id, product_id, amount, created)
            VALUES (?, ?, ?, ?)""",
            (
                user_id,
                product_id,
                product["price"],
                datetime.now().isoformat()
            )
        )
        db.commit()

        order_id = cursor.lastrowid

        context.user_data["waiting_receipt"] = order_id

        await query.message.reply_text(
            f"💳 اطلاعات پرداخت\n\n"
            f"شماره کارت:\n{CARD_NUMBER}\n\n"
            f"مبلغ: {product['price']:,} تومان\n\n"
            f"شماره سفارش: {order_id}\n\n"
            "پس از پرداخت، تصویر رسید را ارسال کنید."
        )

    elif action == "vip":
        keyboard = [
            [InlineKeyboardButton("👑 سه ماهه", callback_data="plan_3")],
            [InlineKeyboardButton("👑 شش ماهه", callback_data="plan_6")],
            [InlineKeyboardButton("👑 یک ساله", callback_data="plan_12")],
        ]

        await query.edit_message_text(
            "💎 اشتراک Diamond VIP\n\n"
            "مدت اشتراک موردنظر را انتخاب کنید:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif action.startswith("plan_"):
        months = int(action.split("_")[1])

        prices = {
            3: 250000,
            6: 450000,
            12: 800000
        }

        price = prices[months]

        cursor = db.execute(
            """INSERT INTO orders
            (user_id, product_id, amount, created)
            VALUES (?, ?, ?, ?)""",
            (
                user_id,
                -months,
                price,
                datetime.now().isoformat()
            )
        )
        db.commit()

        order_id = cursor.lastrowid
        context.user_data["waiting_receipt"] = order_id

        await query.message.reply_text(
            f"👑 اشتراک {months} ماهه VIP\n\n"
            f"💰 مبلغ: {price:,} تومان\n\n"
            f"شماره کارت:\n{CARD_NUMBER}\n\n"
            "پس از پرداخت، رسید را ارسال کنید."
        )

    elif action == "history":
        rows = db.execute(
            """SELECT * FROM orders
            WHERE user_id=? ORDER BY id DESC LIMIT 20""",
            (user_id,)
        ).fetchall()

        if not rows:
            await query.message.reply_text("هنوز خریدی ثبت نشده است.")
            return

        text = "🧾 سوابق خرید شما:\n\n"

        for order in rows:
            text += (
                f"سفارش {order['id']}\n"
                f"مبلغ: {order['amount']:,} تومان\n"
                f"وضعیت: {order['status']}\n\n"
            )

        await query.message.reply_text(text)

    elif action == "admin":
        keyboard = [
            [InlineKeyboardButton("➕ افزودن فیلم", callback_data="add_movie")],
            [InlineKeyboardButton("➕ افزودن سریال", callback_data="add_series")],
            [InlineKeyboardButton("📋 سفارش‌ها", callback_data="orders")],
            [InlineKeyboardButton("👥 مشتریان", callback_data="customers")],
            [InlineKeyboardButton("🔙 بازگشت", callback_data="home")]
        ]

        await query.edit_message_text(
            "⚙️ پنل مدیریت Diamond",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )

    elif action == "orders":
        rows = db.execute(
            "SELECT * FROM orders WHERE status='pending'"
        ).fetchall()

        for order in rows:
            keyboard = [[
                InlineKeyboardButton(
                    "✅ تأیید",
                    callback_data=f"approve_{order['id']}"
                ),
                InlineKeyboardButton(
                    "❌ رد",
                    callback_data=f"reject_{order['id']}"
                )
            ]]

            await query.message.reply_text(
                f"سفارش: {order['id']}\n"
                f"مشتری: {order['user_id']}\n"
                f"مبلغ: {order['amount']:,} تومان",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )

    elif action.startswith("approve_"):
        order_id = int(action.split("_")[1])

        order = db.execute(
            "SELECT * FROM orders WHERE id=?",
            (order_id,)
        ).fetchone()

        if not order or order["status"] != "pending":
            return

        db.execute(
            "UPDATE orders SET status='approved' WHERE id=?",
            (order_id,)
        )

        if order["product_id"] < 0:
            months = abs(order["product_id"])

            db.execute(
                """INSERT OR REPLACE INTO subscriptions
                VALUES (?, ?, ?)""",
                (
                    order["user_id"],
                    datetime.now().isoformat(),
                    (datetime.now() + timedelta(days=30*months)).isoformat()
                )
            )

        db.commit()

        await context.bot.send_message(
            order["user_id"],
            "✅ پرداخت شما تأیید شد.\n"
            "از خرید شما سپاسگزاریم."
        )

        await query.message.reply_text("سفارش تأیید شد.")

    elif action.startswith("reject_"):
        order_id = int(action.split("_")[1])

        order = db.execute(
            "SELECT * FROM orders WHERE id=?",
            (order_id,)
        ).fetchone()

        if not order or order["status"] != "pending":
            return

        db.execute(
            "UPDATE orders SET status='rejected' WHERE id=?",
            (order_id,)
        )
        db.commit()

        await context.bot.send_message(
            order["user_id"],
            "❌ پرداخت شما تأیید نشد. لطفاً با مدیریت تماس بگیرید."
        )

        await query.message.reply_text("پرداخت رد شد.")

    elif action == "home":
        await query.message.reply_text(
            "برای بازگشت، دستور /start را ارسال کنید."
        )


async def receipt(update: Update, context: ContextTypes.DEFAULT_TYPE):
    order_id = context.user_data.get("waiting_receipt")

    if not order_id:
        return

    if not update.message.photo:
        await update.message.reply_text("لطفاً تصویر رسید را ارسال کنید.")
        return

    order = db.execute(
        "SELECT * FROM orders WHERE id=? AND status='pending'",
        (order_id,)
    ).fetchone()

    if not order or order["user_id"] != update.effective_user.id:
        return

    context.user_data.pop("waiting_receipt", None)

    photo = update.message.photo[-1].file_id

    keyboard = [[
        InlineKeyboardButton(
            "✅ تأیید",
            callback_data=f"approve_{order_id}"
        ),
        InlineKeyboardButton(
            "❌ رد",
            callback_data=f"reject_{order_id}"
        )
    ]]

    await context.bot.send_photo(
        ADMIN_ID,
        photo,
        caption=f"🧾 رسید سفارش {order_id}\n"
                f"مشتری: {order['user_id']}\n"
                f"مبلغ: {order['amount']:,} تومان",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

    await update.message.reply_text(
        "رسید دریافت شد. پس از بررسی مدیریت، نتیجه اعلام می‌شود."
    )


async def main_menu(update, context):
    await update.callback_query.answer()

    if update.callback_query.data == "add_movie":
        await update.callback_query.message.reply_text(
            "مدیریت افزودن فیلم در مرحله بعد فعال می‌شود."
        )

    elif update.callback_query.data == "add_series":
        await update.callback_query.message.reply_text(
            "مدیریت افزودن سریال در مرحله بعد فعال می‌شود."
        )

    elif update.callback_query.data == "customers":
        if not is_admin(update.effective_user.id):
            return

        count = db.execute(
            "SELECT COUNT(*) FROM users"
        ).fetchone()[0]

        await update.callback_query.message.reply_text(
            f"👥 تعداد مشتریان ثبت‌شده: {count}"
        )


def run():
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN تنظیم نشده است.")

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))

    app.add_handler(
        CallbackQueryHandler(menu)
    )

    app.add_handler(
        CallbackQueryHandler(
            main_menu,
            pattern="^(add_movie|add_series|customers)$"
        )
    )

    app.add_handler(
        MessageHandler(
            filters.PHOTO,
            receipt
        )
    )

    app.run_polling()


if __name__ == "__main__":
    run()
