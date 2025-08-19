# bot.py
# Requirements:
#   pip install python-telegram-bot==21.4 aiosqlite
# Run:
#   export BOT_TOKEN=YOUR_BOT_TOKEN   # Windows: set BOT_TOKEN=YOUR_BOT_TOKEN
#   python bot.py
#
# Features:
# - /oyin (organizer only): dialog to create a match (fee, start, end, opponent, place)
# - /hisobot: shows report for latest open match or lets you pick if multiple
# - /yopish (organizer only): closes latest open match (or a selected one)
# - Inline buttons on the main message:
#     Boradiganman ✅, Borolmayman ❌, Beraman 💚, Hisobot 📋, (Organizer) O‘yinni yopish 🔒
# - Labels: Boradiganlar, Borolmaydiganlar, Beradiganlar, Berolmaydiganlar
# - Payment status counts ONLY participants who are in Boradiganlar
# - Opponent & end time included
# - Single edited "main" message per match to keep the chat clean

from dotenv import load_dotenv
load_dotenv()


import os
import asyncio
import aiosqlite
from datetime import datetime
from typing import Optional

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
)

DB_PATH = "football_bot.sqlite"

# Conversation states for /oyin creation flow
(
    ASK_FEE,
    ASK_START,
    ASK_END,
    ASK_OPPONENT,
    ASK_PLACE,
) = range(5)


def mention_name(u) -> str:
    if getattr(u, "username", None):
        return f"@{u.username}"
    full = (u.full_name or "").strip()
    return full if full else str(u.id)


# ---------- DB ----------

SCHEMA_MATCHES = """
CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id INTEGER NOT NULL,
    organizer_id INTEGER NOT NULL,
    organizer_name TEXT NOT NULL,
    fee INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    opponent TEXT NOT NULL,
    place TEXT NOT NULL,
    message_id INTEGER,           -- main message (to edit)
    status TEXT NOT NULL,         -- 'open' or 'closed'
    created_at TEXT NOT NULL
);
"""

SCHEMA_PARTICIPANTS = """
CREATE TABLE IF NOT EXISTS participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    status TEXT NOT NULL,         -- 'boradigan' or 'borolmaydigan'
    joined_at TEXT NOT NULL,
    UNIQUE(match_id, user_id)
);
"""

SCHEMA_PAYMENTS = """
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    confirmed INTEGER NOT NULL,   -- 1=Beradigan, 0=Berolmaydigan
    confirmed_at TEXT NOT NULL,
    UNIQUE(match_id, user_id)
);
"""


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(SCHEMA_MATCHES)
        await db.execute(SCHEMA_PARTICIPANTS)
        await db.execute(SCHEMA_PAYMENTS)
        await db.commit()


# ---------- Helpers ----------

def main_kb(match_id: int, is_organizer: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("Boradiganman ✅", callback_data=f"join:{match_id}"),
            InlineKeyboardButton("Borolmayman ❌", callback_data=f"leave:{match_id}"),
        ],
        [
            InlineKeyboardButton("Beraman 💚", callback_data=f"pay:{match_id}"),
            InlineKeyboardButton("Hisobot 📋", callback_data=f"report:{match_id}"),
        ],
    ]
    if is_organizer:
        rows.append([InlineKeyboardButton("O‘yinni yopish 🔒", callback_data=f"close:{match_id}")])
    return InlineKeyboardMarkup(rows)


async def get_open_matches(group_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, organizer_id FROM matches WHERE group_id=? AND status='open' ORDER BY id DESC",
            (group_id,),
        )
        return await cur.fetchall()


async def get_match_by_id(match_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id, group_id, organizer_id, organizer_name, fee, start_time, end_time, opponent, place, message_id, status FROM matches WHERE id=?",
            (match_id,),
        )
        return await cur.fetchone()


async def upsert_participant(match_id: int, user_id: int, display_name: str, status: str):
    now = datetime.utcnow().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            await db.execute(
                "INSERT INTO participants(match_id,user_id,display_name,status,joined_at) VALUES (?,?,?,?,?)",
                (match_id, user_id, display_name, status, now),
            )
        except aiosqlite.IntegrityError:
            await db.execute(
                "UPDATE participants SET display_name=?, status=?, joined_at=? WHERE match_id=? AND user_id=?",
                (display_name, status, now, match_id, user_id),
            )
        await db.commit()


async def toggle_payment(match_id: int, user_id: int) -> int:
    """
    Returns new confirmed value (1 or 0).
    """
    now = datetime.utcnow().isoformat()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT confirmed FROM payments WHERE match_id=? AND user_id=?",
            (match_id, user_id),
        )
        row = await cur.fetchone()
        if row is None:
            await db.execute(
                "INSERT INTO payments(match_id,user_id,confirmed,confirmed_at) VALUES (?,?,1,?)",
                (match_id, user_id, now),
            )
            await db.commit()
            return 1
        else:
            new_val = 0 if row[0] == 1 else 1
            await db.execute(
                "UPDATE payments SET confirmed=?, confirmed_at=? WHERE match_id=? AND user_id=?",
                (new_val, now, match_id, user_id),
            )
            await db.commit()
            return new_val


async def fetch_lists(match_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        # participants
        cur = await db.execute(
            "SELECT user_id, display_name, status FROM participants WHERE match_id=?",
            (match_id,),
        )
        rows = await cur.fetchall()
        boradigan = [r for r in rows if r[2] == "boradigan"]
        borolmaydigan = [r for r in rows if r[2] == "borolmaydigan"]

        # payments
        cur2 = await db.execute(
            "SELECT user_id, confirmed FROM payments WHERE match_id=?",
            (match_id,),
        )
        pays = await cur2.fetchall()
        pay_map = {p[0]: p[1] for p in pays}

    # Payments must be counted ONLY for participants in boradigan
    beradigan = []
    berolmaydigan = []
    for uid, name, _ in boradigan:
        if pay_map.get(uid, 0) == 1:
            beradigan.append(name)
        else:
            berolmaydigan.append(name)

    return [n for _, n, _ in boradigan], [n for _, n, _ in borolmaydigan], beradigan, berolmaydigan


async def build_report_text(match_id: int) -> str:
    m = await get_match_by_id(match_id)
    if not m:
        return "O‘yin topilmadi."
    (
        _id,
        _group_id,
        organizer_id,
        organizer_name,
        fee,
        start_time,
        end_time,
        opponent,
        place,
        _message_id,
        status,
    ) = m

    boradigan, borolmaydigan, beradigan, berolmaydigan = await fetch_lists(match_id)
    going_count = len(boradigan)
    ulush = (fee if going_count == 0 else -(-fee // max(going_count, 1)))  # ceiling division

    def fmt(lst):
        return "\n".join(f"- {x}" for x in lst) if lst else "—"

    status_line = "🔓 Ochiq" if status == "open" else "🔒 Yopiq"

    text = (
        f"⚽ O‘yin: {start_time} → {end_time}\n"
        f"📍 Stadion: {place}\n"
        f"👥 Qarshi jamoa: {opponent}\n"
        f"👤 Taklif qiluvchi: {organizer_name}\n"
        f"📌 Holat: {status_line}\n\n"
        f"✅ Boradiganlar:\n{fmt(boradigan)}\n\n"
        f"🚫 Borolmaydiganlar:\n{fmt(borolmaydigan)}\n\n"
        f"💵 Stadion ijarasi: {fee:,} so‘m\n"
        f"👥 Ishtirokchilar: {going_count} ta\n"
        f"➗ Har biriga ulush: {ulush:,} so‘m\n\n"
        f"💚 Beradiganlar:\n{fmt(beradigan)}\n\n"
        f"🕓 Berolmaydiganlar:\n{fmt(berolmaydigan)}"
    )
    return text


async def edit_main_message(context: ContextTypes.DEFAULT_TYPE, match_id: int):
    m = await get_match_by_id(match_id)
    if not m:
        return
    _id, group_id, organizer_id, organizer_name, fee, start_time, end_time, opponent, place, message_id, status = m

    text = await build_report_text(match_id)
    is_org = False
    # Can't check the current user here; show organizer button always for convenience?
    # We'll show the close button always, but protect action server-side by checking organizer.
    # Better: show it always -> but only organizer can execute it; others get warning.
    # If you'd like to hide it from others, remove it here and add only for organizer in creation.
    kb = main_kb(match_id, is_organizer=True)

    try:
        await context.bot.editMessageText(
            chat_id=group_id,
            message_id=message_id,
            text=text,
            reply_markup=kb,
        )
    except Exception:
        # In case original message not found (deleted/purged), send a fresh one and update message_id
        sent = await context.bot.send_message(chat_id=group_id, text=text, reply_markup=kb)
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE matches SET message_id=? WHERE id=?", (sent.message_id, match_id))
            await db.commit()


# ---------- /oyin flow ----------

async def cmd_oyin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Start conversation: only in groups ideally
    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Iltimos, bu buyruqni guruh ichida ishlating.")
        return ConversationHandler.END

    context.user_data["create_match"] = {"group_id": update.effective_chat.id, "organizer_id": update.effective_user.id,
                                         "organizer_name": mention_name(update.effective_user)}
    await update.message.reply_text("💵 Stadion ijarasi narxini kiriting (so‘mda, masalan: 200000):")
    return ASK_FEE


async def ask_fee(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = (update.message.text or "").strip().replace(",", "")
    if not txt.isdigit() or int(txt) <= 0:
        await update.message.reply_text("Raqam kiriting, masalan: 200000")
        return ASK_FEE
    context.user_data["create_match"]["fee"] = int(txt)
    await update.message.reply_text("⏱ O‘yin boshlanish vaqtini kiriting (masalan: 2025-08-20 20:00):")
    return ASK_START


async def ask_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["create_match"]["start_time"] = (update.message.text or "").strip()
    await update.message.reply_text("⏱ O‘yin tugash vaqtini kiriting (masalan: 2025-08-20 21:30):")
    return ASK_END


async def ask_end(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["create_match"]["end_time"] = (update.message.text or "").strip()
    await update.message.reply_text("👥 Qarshi jamoa nomi:")
    return ASK_OPPONENT


async def ask_opponent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["create_match"]["opponent"] = (update.message.text or "").strip() or "Aniqlanadi"
    await update.message.reply_text("📍 Stadion nomi:")
    return ASK_PLACE


async def ask_place(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["create_match"]["place"] = (update.message.text or "").strip() or "Aniqlanadi"

    data = context.user_data["create_match"]
    now = datetime.utcnow().isoformat()

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """
            INSERT INTO matches (group_id, organizer_id, organizer_name, fee, start_time, end_time, opponent, place, status, created_at)
            VALUES (?,?,?,?,?,?,?,?, 'open', ?)
            """,
            (
                data["group_id"],
                data["organizer_id"],
                data["organizer_name"],
                data["fee"],
                data["start_time"],
                data["end_time"],
                data["opponent"],
                data["place"],
                now,
            ),
        )
        match_id = cur.lastrowid
        await db.commit()

    # Initial message
    text = await build_report_text(match_id)
    sent = await update.effective_chat.send_message(text, reply_markup=main_kb(match_id, is_organizer=True))

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE matches SET message_id=? WHERE id=?", (sent.message_id, match_id))
        await db.commit()

    await update.message.reply_text("O‘yin yaratildi ✅")
    context.user_data.pop("create_match", None)
    return ConversationHandler.END


async def cancel_creation(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("create_match", None)
    await update.message.reply_text("Bekor qilindi.")
    return ConversationHandler.END


# ---------- /hisobot ----------

async def cmd_hisobot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    group_id = update.effective_chat.id
    matches = await get_open_matches(group_id)
    if not matches:
        await update.message.reply_text("Ochiq o‘yin topilmadi.")
        return

    if len(matches) == 1:
        match_id = matches[0][0]
        text = await build_report_text(match_id)
        await update.message.reply_text(text)
        return

    # Let user choose which open match
    buttons = [
        [InlineKeyboardButton(f"Ochiq o‘yin #{mid}", callback_data=f"show:{mid}")]
        for (mid, _org) in matches
    ]
    await update.message.reply_text("Qaysi o‘yin hisobotini ko‘rasiz?", reply_markup=InlineKeyboardMarkup(buttons))


# ---------- /yopish ----------

async def cmd_yopish(update: Update, context: ContextTypes.DEFAULT_TYPE):
    group_id = update.effective_chat.id
    user_id = update.effective_user.id
    matches = await get_open_matches(group_id)
    if not matches:
        await update.message.reply_text("Ochiq o‘yin yo‘q.")
        return

    # Close the latest open match (or let them choose)
    if len(matches) > 1:
        # Ask to pick one
        buttons = []
        for (mid, org_id) in matches:
            suffix = " (siz yaratgansiz)" if org_id == user_id else ""
            buttons.append([InlineKeyboardButton(f"Yopish: #{mid}{suffix}", callback_data=f"close_cmd:{mid}")])
        await update.message.reply_text("Qaysi o‘yinni yopamiz?", reply_markup=InlineKeyboardMarkup(buttons))
        return

    match_id, org_id = matches[0]
    if org_id != user_id:
        await update.message.reply_text("Faqat tashkilotchi o‘yinni yopishi mumkin.")
        return

    await do_close_match(context, match_id)
    await update.message.reply_text(f"O‘yin #{match_id} yopildi 🔒")


async def do_close_match(context: ContextTypes.DEFAULT_TYPE, match_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE matches SET status='closed' WHERE id=?", (match_id,))
        await db.commit()
    await edit_main_message(context, match_id)


# ---------- Callbacks ----------

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user = update.effective_user
    display_name = mention_name(user)

    def parse_id(prefix: str) -> Optional[int]:
        if not data.startswith(prefix + ":"):
            return None
        try:
            return int(data.split(":", 1)[1])
        except Exception:
            return None

    # Show report for selected match (/hisobot)
    if data.startswith("show:"):
        match_id = parse_id("show")
        if match_id is None:
            return
        text = await build_report_text(match_id)
        await query.message.reply_text(text)
        return

    # From main buttons
    for prefix in ("join", "leave", "pay", "report", "close", "close_cmd"):
        if data.startswith(prefix + ":"):
            match_id = parse_id(prefix)
            if match_id is None:
                return

            if prefix == "report":
                # just refresh the main message
                await edit_main_message(context, match_id)
                return

            if prefix in ("close", "close_cmd"):
                m = await get_match_by_id(match_id)
                if not m:
                    await query.message.reply_text("O‘yin topilmadi.")
                    return
                organizer_id = m[2]
                if organizer_id != user.id:
                    await query.message.reply_text("Faqat tashkilotchi yopishi mumkin.")
                    return
                await do_close_match(context, match_id)
                await query.message.reply_text(f"O‘yin #{match_id} yopildi 🔒")
                return

            if prefix == "join":
                await upsert_participant(match_id, user.id, display_name, "boradigan")
                # Auto-mark payment state remains as-is (default: not paying (0))
                await edit_main_message(context, match_id)
                return

            if prefix == "leave":
                await upsert_participant(match_id, user.id, display_name, "borolmaydigan")
                # If user had payment record, keep it but it won't appear (since only Boradiganlar count)
                await edit_main_message(context, match_id)
                return

            if prefix == "pay":
                # Toggle only if user is in Boradiganlar
                async with aiosqlite.connect(DB_PATH) as db:
                    cur = await db.execute(
                        "SELECT status FROM participants WHERE match_id=? AND user_id=?",
                        (match_id, user.id),
                    )
                    row = await cur.fetchone()
                if not row or row[0] != "boradigan":
                    await query.message.reply_text("To‘lov holatini faqat Boradiganlar belgila oladi.")
                    return
                new_val = await toggle_payment(match_id, user.id)
                await edit_main_message(context, match_id)
                await query.answer("Belgilandi: Beraman ✅" if new_val == 1 else "Endi Berolmayman ❌", show_alert=False)
                return

    # unknown
    await query.answer("Noma’lum amal.")


# ---------- Main ----------

async def on_startup(app: Application):
    await init_db()
    print("DB inited ✅")


def build_application() -> Application:
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN env variable not set")

    app = Application.builder().token(token).build()

    # /oyin conversation
    conv = ConversationHandler(
        entry_points=[CommandHandler("oyin", cmd_oyin)],
        states={
            ASK_FEE: [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_fee)],
            ASK_START: [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_start)],
            ASK_END: [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_end)],
            ASK_OPPONENT: [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_opponent)],
            ASK_PLACE: [MessageHandler(filters.TEXT & ~filters.COMMAND, ask_place)],
        },
        fallbacks=[CommandHandler("cancel", cancel_creation)],
        name="create_match",
        persistent=False,
    )

    app.add_handler(conv)
    app.add_handler(CommandHandler("hisobot", cmd_hisobot))
    app.add_handler(CommandHandler("yopish", cmd_yopish))
    app.add_handler(CallbackQueryHandler(on_callback))

    app.post_init = on_startup
    return app


if __name__ == "__main__":
    application = build_application()
    application.run_polling(allowed_updates=Update.ALL_TYPES)
