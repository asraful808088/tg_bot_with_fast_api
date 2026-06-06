"""
Telegram Bot — multi-session auth:

  Phone sent  →  check DB (phone_number_exists)
                   EXISTS  →  reject with "already registered" message
                   NOT EXISTS  →  proceed
                 connect in-memory StringSession client
                 send OTP, store temp state, keep client alive

  OTP sent    →  sign_in with in-memory client
                 export session string
                 DISCONNECT client
                 copy session data → SQLiteSession file on disk
                 encrypt & INSERT new session row in DB

  SESSION FILES:
                 data/sessions/<telegram_id>/<phone_number>.session
                 One file per phone number, never overwritten.
"""
import logging, asyncio, sys, os, re
from pathlib import Path
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
from telegram.ext import (Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters, ConversationHandler)
from telegram.constants import ParseMode
from telethon import TelegramClient
from telethon.sessions import StringSession, SQLiteSession
from telethon.errors import (
    FloodWaitError, SessionPasswordNeededError,
    PhoneCodeInvalidError, PhoneCodeExpiredError
)

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import database

logger = logging.getLogger(__name__)

# Conversation states
PHONE_NUMBER, AUTH_CODE = range(2)

# In-memory state: {user_id: {"phone": str, "code_hash": str, "retry_count": int}}
temp_auth_data: dict = {}
# Live in-memory Telethon clients waiting for OTP: {user_id: TelegramClient}
temp_clients: dict = {}

API_ID   = 
API_HASH = 

SESSIONS_DIR = Path("data/sessions")
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)


# ─────────────────────────────────────────────
# Session file path helper
# ─────────────────────────────────────────────

def get_session_path(telegram_id: int, phone: str) -> Path:
    """
    data/sessions/<telegram_id>/<sanitised_phone>
    Telethon appends .session automatically.
    """
    d = SESSIONS_DIR / str(telegram_id)
    d.mkdir(parents=True, exist_ok=True)
    safe_phone = re.sub(r'[^\d]', '', phone)
    return d / safe_phone


# ─────────────────────────────────────────────
# Cleanup helper
# ─────────────────────────────────────────────

async def _cleanup_temp(telegram_id: int):
    client = temp_clients.pop(telegram_id, None)
    if client:
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass
    temp_auth_data.pop(telegram_id, None)


# ─────────────────────────────────────────────
# Utility
# ─────────────────────────────────────────────

def is_phone_number(text: str) -> bool:
    cleaned = re.sub(r'[^\d\+]', '', text)
    return len(re.sub(r'\D', '', cleaned)) >= 8

def clean_phone_number(raw: str) -> str:
    cleaned = re.sub(r'[\s\-\(\)\.]', '', raw)
    if not cleaned.startswith('+'):
        cleaned = '+' + cleaned
    return cleaned

def escape_html(text: str) -> str:
    if not text:
        return ""
    return (str(text)
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
            .replace('"', '&quot;'))


# ─────────────────────────────────────────────
# Keyboards
# ─────────────────────────────────────────────

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🚀 Add Number",   callback_data="getstarted"),
         InlineKeyboardButton("ℹ️ About",         callback_data="about")],
        [InlineKeyboardButton("📖 Help",           callback_data="help"),
         InlineKeyboardButton("⚙️ Settings",       callback_data="settings")],
        [InlineKeyboardButton("📊 My Sessions",    callback_data="mystats"),
         InlineKeyboardButton("📞 Contact",        callback_data="contact")],
    ])

def back_btn():
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Back to Menu", callback_data="menu")]])


# ─────────────────────────────────────────────
# DB shortcut
# ─────────────────────────────────────────────

async def _upsert(user) -> str:
    return await database.upsert_user({
        "telegram_id":       user.id,
        "telegram_username": user.username or "",
        "telegram_name":     user.full_name or "",
    })


# ─────────────────────────────────────────────
# Telethon helpers
# ─────────────────────────────────────────────

def _make_client(session) -> TelegramClient:
    """
    Single factory for TelegramClient — always uses keyword args for api_id/api_hash
    so we never accidentally pass a 4th positional arg to the base class.
    """
    return TelegramClient(
        session,
        api_id=API_ID,
        api_hash=API_HASH,
    )


def _write_session_file(session_string: str, session_path: Path):
    """
    Copy auth data from a decoded StringSession into a SQLiteSession file.
    No network connection needed — purely local data copy.

    StringSession encodes: dc_id, server_address, port, auth_key.
    We read those four fields and write them into a fresh SQLiteSession.
    """
    src = StringSession(session_string)

    dst = SQLiteSession(str(session_path))
    dst.set_dc(src.dc_id, src.server_address, src.port)
    dst.auth_key = src.auth_key
    dst.save()
    dst.close()

    final = Path(str(session_path) + ".session")
    if final.exists() and final.stat().st_size > 100:
        logger.info(f"✅ Session file written: {final} ({final.stat().st_size} B)")
    else:
        raise Exception(f"SESSION_FILE_EMPTY: {final}")


async def _request_code(phone: str, telegram_id: int) -> str:
    """
    Connect an in-memory StringSession client and request OTP.
    Nothing written to disk. Client kept alive in temp_clients.
    """
    client = _make_client(StringSession())
    await client.connect()
    try:
        result = await client.send_code_request(phone)
        temp_clients[telegram_id] = client
        return result.phone_code_hash
    except Exception:
        try:
            await client.disconnect()
        except Exception:
            pass
        raise


async def _complete_auth(telegram_id: int, phone: str, code: str, code_hash: str) -> str:
    """
    Sign in with the in-memory client, export session string,
    disconnect, then write a permanent .session file to disk.
    Returns the session string for DB storage.
    Always disconnects the client before returning.
    """
    client = temp_clients.get(telegram_id)
    if not client:
        raise Exception("CLIENT_MISSING")

    try:
        # 1. Sign in
        await client.sign_in(phone, code, phone_code_hash=code_hash)

        # 2. Export string from in-memory session
        session_string = client.session.save()

        # 3. Disconnect temp client
        await client.disconnect()
        temp_clients.pop(telegram_id, None)

        if not session_string or len(session_string) < 50:
            raise Exception("SESSION_STRING_EMPTY")

        # 4. Write permanent .session file (no reconnect needed)
        session_path = get_session_path(telegram_id, phone)
        _write_session_file(session_string, session_path)

        return session_string

    except SessionPasswordNeededError:
        raise Exception("2FA_REQUIRED")
    except PhoneCodeInvalidError:
        raise Exception("CODE_INVALID")
    except PhoneCodeExpiredError:
        raise Exception("CODE_EXPIRED")
    except Exception:
        try:
            if client.is_connected():
                await client.disconnect()
        except Exception:
            pass
        temp_clients.pop(telegram_id, None)
        raise


# ─────────────────────────────────────────────
# /start
# ─────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid  = await _upsert(user)
    await database.log_message(uid, "telegram", "/start", "in")
    await _cleanup_temp(user.id)

    safe = escape_html(user.first_name)
    text = (
        f"👋 <b>Hello, {safe}!</b>\n\n"
        "Welcome to <b>MyBot</b>!\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "<b>🔐 Authentication:</b>\n"
        "Send a phone number to add a session.\n\n"
        "<b>Example:</b> <code>+8801913222929</code>\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "You can register <b>multiple numbers</b> — each gets its own session file."
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML,
                                    reply_markup=main_menu())


# ─────────────────────────────────────────────
# /help  /stats  /cancel
# ─────────────────────────────────────────────

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 <b>Help & Guide</b>\n\n"
        "• /start  — Main menu\n"
        "• /stats  — Your sessions\n"
        "• /cancel — Cancel in-progress auth\n\n"
        "<b>How to add a session:</b>\n"
        "1️⃣ Send a phone number with country code\n"
        "   e.g. <code>+8801913222929</code>\n"
        "2️⃣ Enter the OTP Telegram sends\n"
        "3️⃣ Done — session file saved, connection closed\n\n"
        "<b>💡 Notes:</b>\n"
        "• Each phone number can only be registered once globally.\n"
        "• You can register as many different numbers as you like.\n"
        "• Adding a new number never removes existing sessions.\n"
        "• Session files: <code>data/sessions/&lt;your_id&gt;/</code>"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML,
                                    reply_markup=back_btn())


async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user     = update.effective_user
    uid      = await _upsert(user)
    sessions = await database.get_user_sessions(str(user.id))

    if sessions:
        lines = "\n".join(
            f"  {i+1}. <code>{escape_html(s['phone_number'])}</code>  "
            f"<i>(added {s['created_at'][:10]})</i>"
            for i, s in enumerate(sessions)
        )
        text = (
            f"📊 <b>Your Sessions</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Name:</b> {escape_html(user.full_name)}\n"
            f"📱 <b>Active sessions:</b> {len(sessions)}\n"
            f"━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"{lines}\n\n"
            "Send another phone number to add a new session."
        )
    else:
        text = (
            "📊 <b>No Sessions Yet</b>\n\n"
            "Send a phone number to add your first session!"
        )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML,
                                    reply_markup=back_btn())


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await _cleanup_temp(user.id)
    await update.message.reply_text(
        "❌ <b>Authentication Cancelled</b>\n\nSend a phone number to start over.",
        parse_mode=ParseMode.HTML, reply_markup=main_menu())
    return ConversationHandler.END


# ─────────────────────────────────────────────
# Shared phone validation + OTP send
# ─────────────────────────────────────────────

async def _validate_and_send_otp(update: Update, raw_phone: str) -> bool | str:
    user  = update.effective_user
    phone = clean_phone_number(raw_phone)

    # 1. Format check
    if not re.match(r'^\+\d{10,15}$', phone):
        await update.message.reply_text(
            "❌ <b>Invalid phone number!</b>\n\n"
            "Please include the country code.\n"
            "Format: <code>+8801913222929</code>\n\n"
            "Type /cancel to abort.",
            parse_mode=ParseMode.HTML)
        return "INVALID"

    # 2. Global duplicate check
    if await database.phone_number_exists(phone):
        await update.message.reply_text(
            "❌ <b>Phone number already registered!</b>\n\n"
            "This number already has an active session in the system.\n"
            "Please use a different phone number.",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu())
        return "DUPLICATE"

    # 3. Send OTP
    await update.message.reply_text(
        f"📤 <b>Sending verification code…</b>\n\nNumber: <code>{phone}</code>",
        parse_mode=ParseMode.HTML)

    try:
        code_hash = await _request_code(phone, user.id)
        temp_auth_data[user.id] = {
            "phone":       phone,
            "code_hash":   code_hash,
            "retry_count": 0,
        }
        await update.message.reply_text(
            "📲 <b>Code Sent!</b>\n\n"
            "Enter the verification code Telegram sent you.\n"
            "Example: <code>12345</code>\n\n"
            "Type /cancel to abort.",
            parse_mode=ParseMode.HTML)
        return True

    except FloodWaitError as e:
        await update.message.reply_text(
            f"⚠️ <b>Too many attempts!</b>\n\nWait {e.seconds} seconds then try again.",
            parse_mode=ParseMode.HTML)
        return "FLOOD"

    except Exception as e:
        logger.error(f"send_code error for {user.id}: {e}")
        await update.message.reply_text(
            f"❌ <b>Failed to send code.</b>\n\n{str(e)[:200]}\n\nTry again with your number.",
            parse_mode=ParseMode.HTML)
        return "ERROR"


# ─────────────────────────────────────────────
# ConversationHandler steps
# ─────────────────────────────────────────────

async def receive_phone(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    raw_phone = update.message.text.strip()
    result    = await _validate_and_send_otp(update, raw_phone)

    if result is True:
        return AUTH_CODE
    elif result == "INVALID":
        return PHONE_NUMBER
    else:
        return ConversationHandler.END


async def receive_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    code = update.message.text.strip()

    if user.id not in temp_auth_data:
        await update.message.reply_text(
            "❌ <b>No active authentication!</b>\n\nSend your phone number to start.",
            parse_mode=ParseMode.HTML)
        return ConversationHandler.END

    if not code.isdigit():
        await update.message.reply_text(
            "❌ <b>Invalid code!</b>\n\nSend only the numeric OTP. "
            "Example: <code>12345</code>",
            parse_mode=ParseMode.HTML)
        return AUTH_CODE

    data      = temp_auth_data[user.id]
    phone     = data["phone"]
    code_hash = data["code_hash"]

    await update.message.reply_text(
        "🔄 <b>Verifying…</b>\n\n<i>Please wait…</i>",
        parse_mode=ParseMode.HTML)

    try:
        session_string = await _complete_auth(user.id, phone, code, code_hash)

        # INSERT new row — never overwrites existing sessions
        await database.store_user_session(
            telegram_id=str(user.id),
            phone_number=phone,
            session_string=session_string,
        )

        await _cleanup_temp(user.id)

        sessions   = await database.get_user_sessions(str(user.id))
        count      = len(sessions)
        safe_phone = re.sub(r'[^\d]', '', phone)

        await update.message.reply_text(
            f"✅ <b>Session Added!</b>\n\n"
            f"📱 <b>{escape_html(phone)}</b> is now active.\n"
            f"💾 File: <code>data/sessions/{user.id}/{safe_phone}.session</code>\n"
            f"🗂 You now have <b>{count}</b> active session{'s' if count != 1 else ''}.\n\n"
            "Send another phone number to add more, or /stats to see all sessions.",
            parse_mode=ParseMode.HTML, reply_markup=main_menu())

        uid = await _upsert(user)
        await database.log_message(uid, "telegram", f"Auth success for {phone}", "auth")
        return ConversationHandler.END

    except Exception as e:
        err = str(e)
        logger.error(f"Auth error for {user.id}: {err}")

        if "CODE_INVALID" in err:
            data["retry_count"] = data.get("retry_count", 0) + 1
            left = 3 - data["retry_count"]
            if data["retry_count"] >= 3:
                await update.message.reply_text(
                    "⚠️ <b>Too many failed attempts.</b>\n\n"
                    "Send your phone number again to restart.",
                    parse_mode=ParseMode.HTML)
                await _cleanup_temp(user.id)
                return ConversationHandler.END
            await update.message.reply_text(
                f"❌ <b>Wrong code!</b>\n\n"
                f"Attempt {data['retry_count']}/3 — {left} remaining.\n\n"
                "Send the correct code or /cancel to quit.",
                parse_mode=ParseMode.HTML)
            return AUTH_CODE

        if "CODE_EXPIRED" in err:
            msg = ("⏰ <b>Code Expired!</b>\n\n"
                   "Send your phone number again to request a new code.")
        elif "2FA_REQUIRED" in err:
            msg = ("⚠️ <b>2FA Required!</b>\n\n"
                   "Two-step verification is not supported yet.")
        elif "CLIENT_MISSING" in err:
            msg = "❌ <b>Session lost.</b>\n\nSend your phone number to restart."
        elif "SESSION_STRING_EMPTY" in err:
            msg = ("❌ <b>Session Save Failed!</b>\n\n"
                   "Login succeeded but the session string was empty.\n"
                   "Please send your phone number again.")
        elif "SESSION_FILE_EMPTY" in err:
            msg = ("❌ <b>Session File Write Failed!</b>\n\n"
                   "Login succeeded but the file could not be written.\n"
                   "Check disk permissions and try again.")
        else:
            msg = f"❌ <b>Auth Failed!</b>\n\n{err[:200]}\n\nSend your number again."

        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        await _cleanup_temp(user.id)
        return ConversationHandler.END


# ─────────────────────────────────────────────
# Free-text message handler (outside ConversationHandler)
# ─────────────────────────────────────────────

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg  = update.message.text.strip()

    if msg.startswith('/'):
        return

    if user.id in temp_auth_data and "code_hash" in temp_auth_data[user.id]:
        await receive_code(update, ctx)
        return

    if is_phone_number(msg):
        await _validate_and_send_otp(update, msg)
        return

    uid = await _upsert(user)
    await database.log_message(uid, "telegram", msg, "in")
    reply = (
        f"✅ <b>Got it!</b>\n\nYou said: <i>{escape_html(msg)}</i>\n\n"
        "📱 Send a phone number to add a session.\n"
        "Example: <code>+8801913222929</code>"
    )
    await update.message.reply_text(reply, parse_mode=ParseMode.HTML,
                                    reply_markup=main_menu())
    await database.log_message(uid, "telegram", reply, "out")


# ─────────────────────────────────────────────
# Inline button handler
# ─────────────────────────────────────────────

async def button_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q    = update.callback_query
    await q.answer()
    user = update.effective_user
    d    = q.data

    if d == "menu":
        await q.edit_message_text(
            "🏠 <b>Main Menu</b>",
            parse_mode=ParseMode.HTML, reply_markup=main_menu())

    elif d == "getstarted":
        await q.edit_message_text(
            "🚀 <b>Add a Session</b>\n\n"
            "Send a phone number to authenticate!\n\n"
            "Example: <code>+8801913222929</code>\n\n"
            "💡 You can add as many numbers as you like.\n"
            "Each gets its own <code>.session</code> file.",
            parse_mode=ParseMode.HTML, reply_markup=back_btn())

    elif d == "about":
        await q.edit_message_text(
            "🤖 <b>About MyBot</b>\n\n"
            "A Telegram multi-session manager — add as many phone numbers as you need.\n\n"
            "Each phone gets its own <code>.session</code> file and DB record.",
            parse_mode=ParseMode.HTML, reply_markup=back_btn())

    elif d == "help":
        await q.edit_message_text(
            "📖 <b>Help</b>\n\n"
            "1️⃣ Send a phone number with country code\n"
            "2️⃣ Enter the OTP Telegram sends you\n"
            "3️⃣ Done — session file saved, connection closed\n\n"
            "<b>Commands:</b>\n"
            "• /stats  — See all your sessions\n"
            "• /cancel — Cancel in-progress auth\n\n"
            "💡 Adding a new number <b>never removes</b> existing sessions.",
            parse_mode=ParseMode.HTML, reply_markup=back_btn())

    elif d == "settings":
        await q.edit_message_text(
            "⚙️ <b>Settings</b>\n\nSettings panel coming soon!",
            parse_mode=ParseMode.HTML, reply_markup=back_btn())

    elif d == "contact":
        await q.edit_message_text(
            "📞 <b>Contact & Support</b>\n\n"
            "📧 support@mybot.com\n"
            "📱 @myBotSupport",
            parse_mode=ParseMode.HTML, reply_markup=back_btn())

    elif d == "mystats":
        sessions = await database.get_user_sessions(str(user.id))
        if sessions:
            lines = "\n".join(
                f"  {i+1}. <code>{escape_html(s['phone_number'])}</code>  "
                f"<i>(added {s['created_at'][:10]})</i>"
                for i, s in enumerate(sessions)
            )
            text = (
                f"📊 <b>Your Sessions</b>\n\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Name:</b> {escape_html(user.full_name)}\n"
                f"📝 <b>Username:</b> @{user.username or 'N/A'}\n"
                f"📱 <b>Active sessions:</b> {len(sessions)}\n"
                f"━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"{lines}\n\n"
                "Send another phone number to add a new session."
            )
        else:
            text = ("📊 <b>No Sessions Yet</b>\n\n"
                    "Send a phone number to add your first session!")
        await q.edit_message_text(text, parse_mode=ParseMode.HTML,
                                  reply_markup=back_btn())


# ─────────────────────────────────────────────
# App builder & runner
# ─────────────────────────────────────────────

def build_app(token: str) -> Application:
    app = Application.builder().token(token).build()

    app.add_handler(CommandHandler("start",  cmd_start))
    app.add_handler(CommandHandler("help",   cmd_help))
    app.add_handler(CommandHandler("stats",  cmd_stats))
    app.add_handler(CommandHandler("cancel", cmd_cancel))

    conv = ConversationHandler(
        entry_points=[
            MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone),
        ],
        states={
            PHONE_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_phone)],
            AUTH_CODE:    [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_code)],
        },
        fallbacks=[CommandHandler("cancel", cmd_cancel)],
    )
    app.add_handler(conv)

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(button_handler))

    return app


async def run_polling(token: str):
    logger.info("🤖 Starting bot…")
    app = build_app(token)
    await app.initialize()
    await app.bot.set_my_commands([
        BotCommand("start",  "Show main menu"),
        BotCommand("help",   "Help & guide"),
        BotCommand("stats",  "Your sessions"),
        BotCommand("cancel", "Cancel authentication"),
    ])
    await app.start()
    await app.updater.start_polling(drop_pending_updates=True)
    logger.info("✅ Bot running!")
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        pass
    finally:
        await app.updater.stop()
        await app.stop()
        await app.shutdown()