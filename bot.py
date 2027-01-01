"""
Advanced Telegram Channel Subscription Bot
Payment mode: Manual UPI + screenshot + admin approval
Hosting: Render Web Service + MongoDB Atlas

Run locally:
    pip install -r requirements.txt
    python bot.py
"""

import os
import re
import time
import logging
import html
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from threading import Thread
from urllib.parse import quote, urlsplit

import telebot
from telebot import types
from telebot.apihelper import ApiTelegramException
from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument
from pymongo.errors import PyMongoError, DuplicateKeyError
from bson import ObjectId
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify
from dotenv import load_dotenv

# Load local .env values for Windows development; Render environment variables
# continue to take precedence when explicitly supplied by the platform.
load_dotenv()

# ---------------------------------------------------------------------------
# LOGGING
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("subscription_bot")

# ---------------------------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------------------------

def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value.strip()


BOT_TOKEN = required_env("BOT_TOKEN")
MONGO_URI = required_env("MONGO_URI")
ADMIN_ID = int(required_env("ADMIN_ID"))
UPI_ID = required_env("UPI_ID")
CONTACT_USERNAME = os.getenv("CONTACT_USERNAME", "").strip().lstrip("@")
CURRENCY = os.getenv("CURRENCY", "INR").strip().upper()
PORT = int(os.getenv("PORT", "10000"))
TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Kolkata")
EXPIRY_CHECK_MINUTES = max(1, int(os.getenv("EXPIRY_CHECK_MINUTES", "1")))
PAYMENT_WINDOW_SECONDS = 300
QR_REFRESH_SECONDS = 15
PAYMENT_INSTRUCTIONS = os.getenv(
    "PAYMENT_INSTRUCTIONS",
    "UPI payment karne ke baad payment screenshot yahin upload karein."
).strip()

if CURRENCY != "INR":
    log.warning("UPI QR is configured for INR. CURRENCY=%s", CURRENCY)

# ---------------------------------------------------------------------------
# CLIENTS / DATABASE
# ---------------------------------------------------------------------------

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=8)
# Keep connection setup lazy, but use explicit timeouts so Render does not hang
# indefinitely when Atlas DNS/network settings are incorrect.
try:
    mongo = MongoClient(
        MONGO_URI,
        serverSelectionTimeoutMS=15000,
        connectTimeoutMS=15000,
        socketTimeoutMS=20000,
        retryWrites=True,
        tz_aware=True,
        appname="telegram-subscription-bot",
    )
except Exception as exc:
    raise RuntimeError(
        "MONGO_URI is invalid. Copy the complete MongoDB Atlas connection string "
        "into Render Environment without quotes or placeholder text."
    ) from exc

db = mongo[os.getenv("MONGO_DB_NAME", "sub_management").strip() or "sub_management"]


def connect_database(max_attempts: int = 5) -> None:
    """Verify Atlas connectivity and give actionable, credential-safe errors."""
    for attempt in range(1, max_attempts + 1):
        try:
            mongo.admin.command("ping")
            log.info("MongoDB connection established successfully")
            return
        except Exception as exc:
            # Never log MONGO_URI: it contains the database password.
            log.error(
                "MongoDB connection attempt %s/%s failed (%s): %s",
                attempt, max_attempts, type(exc).__name__, str(exc).split("\n", 1)[0]
            )
            if attempt < max_attempts:
                time.sleep(min(attempt * 3, 12))

    scheme = "mongodb+srv" if MONGO_URI.startswith("mongodb+srv://") else "mongodb"
    raise RuntimeError(
        f"MongoDB is unreachable after {max_attempts} attempts. "
        f"Connection type: {scheme}. Check Render MONGO_URI, Atlas Network Access "
        "(allow Render outbound IPs or temporarily 0.0.0.0/0 for testing), "
        "Atlas cluster status, and the hostname in the URI. "
        "'Name or service not known' usually means the hostname is misspelled, "
        "placeholder text was used, or DNS/SRV lookup is failing."
    )

channels_col = db["channels"]
users_col = db["users"]
payments_col = db["payments"]
audit_col = db["audit_logs"]

# ---------------------------------------------------------------------------
# FLASK HEALTH SERVER
# ---------------------------------------------------------------------------

app = Flask(__name__)


@app.get("/")
def home():
    return jsonify({"status": "ok", "service": "telegram-subscription-bot"})


@app.get("/health")
def health():
    try:
        mongo.admin.command("ping")
        return jsonify({"status": "healthy", "database": "connected"}), 200
    except Exception:
        log.exception("Health check failed")
        return jsonify({"status": "unhealthy", "database": "disconnected"}), 503


def run_web():
    app.run(host="0.0.0.0", port=PORT, use_reloader=False)


# ---------------------------------------------------------------------------
# COMMON HELPERS
# ---------------------------------------------------------------------------

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


def admin_only(call_or_message) -> bool:
    uid = call_or_message.from_user.id
    if not is_admin(uid):
        if isinstance(call_or_message, types.CallbackQuery):
            bot.answer_callback_query(call_or_message.id, "Not authorized.", show_alert=True)
        else:
            bot.reply_to(call_or_message, "⛔ You are not authorized to use this command.")
        return False
    return True


def contact_url() -> str:
    return f"https://t.me/{CONTACT_USERNAME}" if CONTACT_USERNAME else "https://t.me/"


def money(value) -> str:
    return f"₹{value}"


def audit(action: str, actor_id: int, details: dict | None = None):
    try:
        audit_col.insert_one({
            "action": action,
            "actor_id": actor_id,
            "details": details or {},
            "created_at": now_utc(),
        })
    except Exception:
        log.exception("Could not write audit log")


def safe_answer(call, text=""):
    try:
        bot.answer_callback_query(call.id, text)
    except Exception:
        log.debug("Callback answer failed", exc_info=True)


def get_channel(channel_id: int):
    return channels_col.find_one({"channel_id": channel_id, "active": True})


def format_duration(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes} minute(s)"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days} day(s)"
    if minutes % 60 == 0:
        return f"{minutes // 60} hour(s)"
    return f"{minutes} minute(s)"


def parse_plans(raw: str) -> dict:
    """
    Input format: 1440:99, 43200:299
    Key is duration in minutes, value is INR amount.
    """
    plans = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            raise ValueError("Each plan must be Minutes:Price")
        duration_raw, price_raw = item.split(":", 1)
        duration = int(duration_raw.strip())
        price = Decimal(price_raw.strip())
        if duration <= 0 or duration > 525600:
            raise ValueError("Duration must be between 1 and 525600 minutes.")
        if not price.is_finite() or price <= 0 or price > Decimal("10000000"):
            raise ValueError("Price must be a positive valid amount.")
        if price.as_tuple().exponent < -2:
            raise ValueError("Price can have at most 2 decimal places.")
        plans[str(duration)] = str(price.normalize())
    if not plans:
        raise ValueError("At least one plan is required.")
    return plans


def channel_join_link(channel_id: int) -> str:
    """Permanent purchase/renewal entry point; unlike personal invite links it is reusable."""
    username = bot.get_me().username
    return f"https://t.me/{username}?start={channel_id}"


def user_keyboard(channel_id: int):
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(
        "📞 Contact Admin", url=contact_url()
    ))
    return markup


def make_qr_url(price: str) -> str:
    # URL-encode UPI parameters so special characters in UPI ID are safe.
    upi_uri = f"upi://pay?pa={UPI_ID}&am={price}&cu=INR"
    return (
        "https://api.qrserver.com/v1/create-qr-code/"
        f"?size=320x320&data={quote(upi_uri, safe='')}"
    )


def get_payment(payment_id: str):
    if not re.fullmatch(r"[0-9a-fA-F]{24}", payment_id or ""):
        return None
    try:
        return payments_col.find_one({"_id": ObjectId(payment_id)})
    except Exception:
        return None


def notify_admin(text: str, markup=None):
    try:
        bot.send_message(ADMIN_ID, text, reply_markup=markup, parse_mode="HTML")
    except Exception:
        log.exception("Could not notify admin")


# ---------------------------------------------------------------------------
# DATABASE INDEXES
# ---------------------------------------------------------------------------

def setup_indexes():
    channels_col.create_index([("channel_id", ASCENDING)], unique=True)
    users_col.create_index(
        [("user_id", ASCENDING), ("channel_id", ASCENDING)], unique=True
    )
    users_col.create_index([("expiry", ASCENDING)])
    payments_col.create_index([("user_id", ASCENDING), ("status", ASCENDING)])

    # Migration/repair: terminal payment records must never retain active_key.
    # Older bot versions could leave stale keys behind, which then block every
    # future payment through the unique sparse index.
    payments_col.update_many(
        {"active_key": {"$exists": True},
         "status": {"$nin": ["awaiting_screenshot", "pending", "approving"]}},
        {"$unset": {"active_key": ""}},
    )
    payments_col.update_many(
        {"status": "awaiting_screenshot", "qr_expires_at": {"$lte": now_utc()}},
        {"$set": {"status": "expired", "updated_at": now_utc()},
         "$unset": {"active_key": ""}},
    )
    payments_col.create_index([("active_key", ASCENDING)], unique=True, sparse=True)
    payments_col.create_index([("qr_expires_at", ASCENDING), ("status", ASCENDING)])
    payments_col.create_index([("channel_id", ASCENDING), ("created_at", DESCENDING)])
    payments_col.create_index([("status", ASCENDING), ("created_at", ASCENDING)])
    payments_col.create_index([("status", ASCENDING), ("reviewed_at", DESCENDING)])
    audit_col.create_index([("created_at", DESCENDING)])
    log.info("Database indexes are ready")


# ---------------------------------------------------------------------------
# USER COMMANDS
# ---------------------------------------------------------------------------

@bot.message_handler(commands=["start"])
def start_handler(message):
    user_id = message.from_user.id
    parts = (message.text or "").split(maxsplit=1)

    if user_id == ADMIN_ID and len(parts) == 1:
        admin_home(message.chat.id)
        return

    if len(parts) == 2:
        try:
            channel_id = int(parts[1])
        except ValueError:
            bot.send_message(message.chat.id, "Invalid channel link.")
            return

        channel = get_channel(channel_id)
        if not channel:
            bot.send_message(message.chat.id, "This channel subscription is currently unavailable.")
            return

        markup = types.InlineKeyboardMarkup()
        for duration, price in sorted(channel["plans"].items(), key=lambda x: int(x[0])):
            markup.add(types.InlineKeyboardButton(
                f"💳 {format_duration(int(duration))} — {money(price)}",
                callback_data=f"plan:{channel_id}:{duration}"
            ))
        markup.add(types.InlineKeyboardButton("📞 Contact Admin", url=contact_url()))
        existing_sub = users_col.find_one({"user_id": user_id, "channel_id": channel_id})
        now = now_utc()
        if existing_sub and existing_sub.get("status") == "active" and existing_sub.get("expiry") and existing_sub["expiry"] > now:
            status_text = (
                f"Your current access is active until <b>{existing_sub['expiry'].strftime('%d %b %Y, %H:%M UTC')}</b>.\n"
                "Buying another plan will extend your current expiry.\n\n"
            )
        elif existing_sub:
            status_text = "Your previous plan has expired. You can purchase or renew again using this same link.\n\n"
        else:
            status_text = "Select a plan to purchase access.\n\n"
        bot.send_message(
            message.chat.id,
            f"Welcome!\n\nChannel: <b>{html.escape(channel['name'])}</b>\n\n"
            f"{status_text}Choose your plan:",
            reply_markup=markup,
            parse_mode="HTML",
        )
        return

    bot.send_message(
        message.chat.id,
        "Welcome!\nTo subscribe, open the invitation link provided by the channel admin."
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("plan:"))
def select_plan(call):
    safe_answer(call)
    try:
        _, channel_raw, duration_raw = call.data.split(":")
        channel_id, duration = int(channel_raw), int(duration_raw)
    except (ValueError, TypeError):
        bot.send_message(call.message.chat.id, "Invalid plan selection.")
        return

    channel = get_channel(channel_id)
    if not channel or str(duration) not in channel.get("plans", {}):
        bot.send_message(call.message.chat.id, "This plan is no longer available.")
        return

    # A payment key is unique per user/channel, not per plan. Repair stale
    # terminal rows before checking for an in-flight request.
    active_key = f"{call.from_user.id}:{channel_id}"
    now = now_utc()
    payments_col.update_many(
        {"active_key": active_key,
         "status": {"$nin": ["awaiting_screenshot", "pending", "approving"]}},
        {"$unset": {"active_key": ""}},
    )
    payments_col.update_many(
        {"active_key": active_key, "status": "awaiting_screenshot",
         "qr_expires_at": {"$lte": now}},
        {"$set": {"status": "expired", "updated_at": now},
         "$unset": {"active_key": ""}},
    )

    # Check both normal fields and active_key to support legacy payment rows.
    existing_request = payments_col.find_one({
        "$or": [
            {"user_id": call.from_user.id, "channel_id": channel_id},
            {"active_key": active_key},
        ],
        "status": {"$in": ["awaiting_screenshot", "pending", "approving"]},
    })
    if existing_request:
        status = existing_request.get("status")
        if status == "awaiting_screenshot":
            bot.send_message(
                call.message.chat.id,
                "A QR payment session is already active for this channel. Please use the existing QR, or wait until its 5-minute timer expires before selecting another plan.",
                reply_markup=user_keyboard(channel_id),
            )
        else:
            bot.send_message(
                call.message.chat.id,
                "Your payment screenshot is already submitted and is waiting for admin verification. Please wait or contact admin.",
                reply_markup=user_keyboard(channel_id),
            )
        return

    price = channel["plans"][str(duration)]
    payment_id = ObjectId()
    now = now_utc()
    expires = now + timedelta(seconds=PAYMENT_WINDOW_SECONDS)
    payment = {
        "_id": payment_id,
        "active_key": active_key,
        "user_id": call.from_user.id,
        "username": call.from_user.username,
        "first_name": call.from_user.first_name,
        "channel_id": channel_id,
        "channel_name": channel["name"],
        "duration_minutes": duration,
        "amount": price,
        "currency": "INR",
        "status": "awaiting_screenshot",
        "created_at": now,
        "updated_at": now,
        "qr_expires_at": expires,
        "qr_chat_id": call.message.chat.id,
        "qr_message_id": None,
        "last_countdown_bucket": None,
    }
    try:
        payments_col.insert_one(payment)
    except DuplicateKeyError:
        # A simultaneous double-tap can win the unique-key race. Re-read the
        # winner and only show the active-payment message if it really exists.
        active = payments_col.find_one({
            "active_key": active_key,
            "status": {"$in": ["awaiting_screenshot", "pending", "approving"]},
        })
        if active:
            bot.send_message(
                call.message.chat.id,
                "A payment for this channel is already in progress. Please use the existing QR or wait for admin verification.",
                reply_markup=user_keyboard(channel_id),
            )
        else:
            log.exception("Unique payment key conflict without an active payment: %s", active_key)
            bot.send_message(call.message.chat.id, "Could not start payment because of a database conflict. Please try again shortly or contact admin.")
        return
    except PyMongoError:
        log.exception("Could not create payment session")
        bot.send_message(call.message.chat.id, "Could not start payment. Please try again later.")
        return

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(
        "📤 I Have Paid — Upload Screenshot", callback_data=f"claim:{payment_id}"
    ))
    markup.add(types.InlineKeyboardButton("📞 Contact Admin", url=contact_url()))
    caption = (
        f"<b>{html.escape(channel['name'])}</b>\n"
        f"Plan: {format_duration(duration)}\n"
        f"Amount: <b>{money(price)}</b>\n\n"
        f"UPI ID: <code>{html.escape(UPI_ID)}</code>\n\n"
        f"{html.escape(PAYMENT_INSTRUCTIONS)}\n\n"
        "⏳ QR expires in <b>05:00</b>. Pay and submit your screenshot before the timer ends."
    )
    try:
        sent = bot.send_photo(
            call.message.chat.id, make_qr_url(price), caption=caption,
            reply_markup=markup, parse_mode="HTML"
        )
        payments_col.update_one(
            {"_id": payment_id, "status": "awaiting_screenshot"},
            {"$set": {"qr_message_id": sent.message_id}}
        )
    except Exception:
        log.exception("QR image send failed")
        payments_col.update_one(
            {"_id": payment_id},
            {"$set": {"status": "expired", "updated_at": now_utc()}, "$unset": {"active_key": ""}}
        )
        bot.send_message(call.message.chat.id, "Could not display the payment QR. Please try again.")


@bot.callback_query_handler(func=lambda c: c.data.startswith("claim:"))
def claim_payment(call):
    safe_answer(call)
    payment_id = call.data.split(":", 1)[1]
    payment = get_payment(payment_id)
    if not payment or payment.get("user_id") != call.from_user.id:
        bot.send_message(call.message.chat.id, "This payment session is invalid.")
        return
    if payment.get("status") != "awaiting_screenshot":
        bot.send_message(call.message.chat.id, "This QR session is no longer active.")
        return
    if payment.get("qr_expires_at") <= now_utc():
        expire_one_payment(payment)
        bot.send_message(call.message.chat.id, "⏰ QR expired. Please select the plan again to generate a new QR.")
        return

    prompt = bot.send_message(
        call.message.chat.id,
        "Please upload your UPI payment screenshot as a photo. The 5-minute QR timer is still running."
    )
    bot.register_next_step_handler(prompt, receive_payment_screenshot, payment_id)


def delete_qr_message(payment: dict):
    chat_id, message_id = payment.get("qr_chat_id"), payment.get("qr_message_id")
    if chat_id and message_id:
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            log.debug("QR message already deleted or inaccessible: %s", payment.get("_id"))


def expire_one_payment(payment: dict):
    result = payments_col.update_one(
        {"_id": payment["_id"], "status": "awaiting_screenshot", "qr_expires_at": {"$lte": now_utc()}},
        {"$set": {"status": "expired", "updated_at": now_utc()}, "$unset": {"active_key": ""}}
    )
    if result.modified_count:
        delete_qr_message(payment)
        try:
            bot.send_message(payment["user_id"], "⏰ Your payment QR expired after 5 minutes. Please select the plan again.")
        except Exception:
            pass
        audit("payment_qr_expired", 0, {"payment_id": str(payment["_id"]), "user_id": payment["user_id"]})


def qr_countdown_worker():
    now = now_utc()
    cursor = payments_col.find({"status": "awaiting_screenshot"})
    for payment in cursor:
        remaining = int((payment["qr_expires_at"] - now).total_seconds())
        if remaining <= 0:
            expire_one_payment(payment)
            continue
        # Update the visible countdown at most once per 15-second bucket.
        bucket = remaining // QR_REFRESH_SECONDS
        if bucket == payment.get("last_countdown_bucket"):
            continue
        if not payment.get("qr_message_id"):
            continue
        minutes, seconds = divmod(remaining, 60)
        try:
            channel_name = html.escape(payment.get("channel_name", "Subscription"))
            caption = (
                f"<b>{channel_name}</b>\n"
                f"Plan: {format_duration(int(payment['duration_minutes']))}\n"
                f"Amount: <b>{money(payment['amount'])}</b>\n\n"
                f"UPI ID: <code>{html.escape(UPI_ID)}</code>\n\n"
                f"{html.escape(PAYMENT_INSTRUCTIONS)}\n\n"
                f"⏳ QR expires in <b>{minutes:02d}:{seconds:02d}</b>. Pay and submit your screenshot before the timer ends."
            )
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton(
                "📤 I Have Paid — Upload Screenshot", callback_data=f"claim:{payment['_id']}"
            ))
            markup.add(types.InlineKeyboardButton("📞 Contact Admin", url=contact_url()))
            bot.edit_message_caption(
                caption, payment["qr_chat_id"], payment["qr_message_id"],
                reply_markup=markup, parse_mode="HTML"
            )
        except Exception:
            log.debug("QR countdown caption update failed", exc_info=True)
        finally:
            payments_col.update_one(
                {"_id": payment["_id"], "status": "awaiting_screenshot"},
                {"$set": {"last_countdown_bucket": bucket}}
            )


def receive_payment_screenshot(message, payment_id: str):
    payment = get_payment(payment_id)
    if not payment or payment.get("user_id") != message.from_user.id:
        bot.send_message(message.chat.id, "Payment session not found. Please start again.")
        return
    if payment.get("status") != "awaiting_screenshot":
        bot.send_message(message.chat.id, "This payment session is no longer active.")
        return
    if payment.get("qr_expires_at") <= now_utc():
        expire_one_payment(payment)
        bot.send_message(message.chat.id, "⏰ Time is over. QR expired. Please select the plan again.")
        return
    photo_file_id = None
    screenshot_type = None
    if message.photo:
        photo_file_id = message.photo[-1].file_id
        screenshot_type = "photo"
    elif getattr(message, "document", None) and (message.document.mime_type or "").startswith("image/"):
        photo_file_id = message.document.file_id
        screenshot_type = "document"
    if not photo_file_id:
        prompt = bot.send_message(
            message.chat.id,
            "❌ Please send the payment screenshot as a photo or image file. The QR timer is still running."
        )
        bot.register_next_step_handler(prompt, receive_payment_screenshot, payment_id)
        return
    updated = payments_col.update_one(
        {"_id": payment["_id"], "user_id": message.from_user.id,
         "status": "awaiting_screenshot", "qr_expires_at": {"$gt": now_utc()}},
        {"$set": {
            "screenshot_file_id": photo_file_id,
            "screenshot_type": screenshot_type,
            "status": "pending",
            "updated_at": now_utc(),
            "screenshot_received_at": now_utc(),
        }}
    )
    if updated.modified_count != 1:
        bot.send_message(message.chat.id, "The payment session expired or was already submitted. Please start again.")
        return

    delete_qr_message(payment)
    user = message.from_user
    markup = types.InlineKeyboardMarkup()
    markup.row(
        types.InlineKeyboardButton("✅ Approve", callback_data=f"approve:{payment_id}"),
        types.InlineKeyboardButton("❌ Reject", callback_data=f"reject:{payment_id}"),
    )
    user_label = f"@{user.username}" if user.username else "No username"
    admin_caption = (
        "🔔 <b>New payment verification</b>\n\n"
        f"Payment ID: <code>{payment_id}</code>\n"
        f"User: {html.escape(user.first_name or 'User')} ({user.id})\n"
        f"Username: {html.escape(user_label)}\n"
        f"Channel: {html.escape(payment.get('channel_name', str(payment['channel_id'])))}\n"
        f"Plan: {format_duration(int(payment['duration_minutes']))}\n"
        f"Amount: <b>{money(payment['amount'])}</b>\n\n"
        "Verify the transaction in your UPI app before approving."
    )
    try:
        if screenshot_type == "document":
            bot.send_document(ADMIN_ID, photo_file_id, caption=admin_caption, reply_markup=markup, parse_mode="HTML")
        else:
            bot.send_photo(ADMIN_ID, photo_file_id, caption=admin_caption, reply_markup=markup, parse_mode="HTML")
    except Exception:
        log.exception("Admin screenshot notification failed; request remains in pending queue")
    bot.send_message(
        message.chat.id,
        "✅ Payment screenshot submitted successfully. Your subscription will activate after admin verification.",
        reply_markup=user_keyboard(payment["channel_id"]),
    )
    audit("payment_submitted", user.id, {"payment_id": payment_id})


@bot.message_handler(commands=["grant"])
def grant_command(message):
    if not admin_only(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 4:
        bot.reply_to(message, "Usage: /grant USER_ID CHANNEL_ID MINUTES")
        return
    try:
        user_id, channel_id, minutes = map(int, parts[1:])
        if minutes <= 0 or minutes > 525600 or not get_channel(channel_id):
            raise ValueError
        expiry = now_utc() + timedelta(minutes=minutes)
        invite = bot.create_chat_invite_link(
            channel_id, creates_join_request=True, expire_date=int(expiry.timestamp()),
            name=f"grant-{user_id}-{int(time.time())}"
        )
        users_col.update_one(
            {"user_id": user_id, "channel_id": channel_id},
            {"$set": {"user_id": user_id, "channel_id": channel_id,
                      "channel_name": get_channel(channel_id)["name"], "expiry": expiry,
                      "status": "active", "invite_link": invite.invite_link,
                      "invite_used": False, "reminder_24h_sent": False,
                      "reminder_1h_sent": False, "updated_at": now_utc()},
             "$setOnInsert": {"created_at": now_utc()}}, upsert=True
        )
        bot.send_message(user_id, f"🎁 Admin granted you access. Your personal link: {invite.invite_link}")
        bot.reply_to(message, "Subscription granted and personal invite sent.")
        audit("subscription_granted", ADMIN_ID, {"user_id": user_id, "channel_id": channel_id, "minutes": minutes})
    except Exception:
        bot.reply_to(message, "Could not grant subscription. Check IDs, duration and bot permissions.")


@bot.message_handler(commands=["revoke"])
def revoke_command(message):
    if not admin_only(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 3:
        bot.reply_to(message, "Usage: /revoke USER_ID CHANNEL_ID")
        return
    try:
        user_id, channel_id = map(int, parts[1:])
        sub = users_col.find_one({"user_id": user_id, "channel_id": channel_id, "status": "active"})
        if not sub:
            bot.reply_to(message, "Active subscription not found.")
            return
        bot.ban_chat_member(channel_id, user_id)
        bot.unban_chat_member(channel_id, user_id, only_if_banned=True)
        users_col.update_one({"_id": sub["_id"]}, {"$set": {"status": "revoked", "revoked_at": now_utc(), "invite_link": None}})
        bot.reply_to(message, "Subscription revoked and channel access removed.")
        try:
            bot.send_message(user_id, "Your subscription access has been revoked by admin.")
        except Exception:
            pass
        audit("subscription_revoked", ADMIN_ID, {"user_id": user_id, "channel_id": channel_id})
    except Exception:
        log.exception("Revoke failed")
        bot.reply_to(message, "Could not revoke. Check bot permissions and IDs.")


@bot.message_handler(commands=["setplans"])
def setplans_command(message):
    if not admin_only(message):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3:
        bot.reply_to(message, "Usage: /setplans CHANNEL_ID MINUTES:PRICE,MINUTES:PRICE")
        return
    try:
        channel_id = int(parts[1])
        plans = parse_plans(parts[2])
        result = channels_col.update_one(
            {"channel_id": channel_id, "admin_id": ADMIN_ID},
            {"$set": {"plans": plans, "updated_at": now_utc(), "active": True}}
        )
        if result.matched_count != 1:
            bot.reply_to(message, "Channel not found. Add it first with /add.")
            return
        bot.reply_to(message, "✅ Channel plans updated.")
        audit("channel_plans_updated", ADMIN_ID, {"channel_id": channel_id, "plans": plans})
    except Exception as exc:
        bot.reply_to(message, f"Could not update plans: {html.escape(str(exc))}")


@bot.message_handler(commands=["removechannel"])
def remove_channel_command(message):
    if not admin_only(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        bot.reply_to(message, "Usage: /removechannel CHANNEL_ID")
        return
    try:
        channel_id = int(parts[1])
        result = channels_col.update_one(
            {"channel_id": channel_id, "admin_id": ADMIN_ID},
            {"$set": {"active": False, "updated_at": now_utc()}}
        )
        bot.reply_to(message, "Channel deactivated." if result.modified_count else "Channel not found or already inactive.")
        audit("channel_deactivated", ADMIN_ID, {"channel_id": channel_id})
    except ValueError:
        bot.reply_to(message, "Invalid channel ID.")


@bot.message_handler(commands=["user"])
def user_detail_command(message):
    if not admin_only(message):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        bot.reply_to(message, "Usage: /user TELEGRAM_USER_ID")
        return
    try:
        user_id = int(parts[1])
        records = list(users_col.find({"user_id": user_id}).sort("expiry", DESCENDING).limit(20))
        if not records:
            bot.reply_to(message, "No subscription records for this user.")
            return
        lines = [f"👤 <b>User {user_id}</b>"]
        for item in records:
            expiry = item.get("expiry")
            expiry_text = expiry.strftime("%d %b %Y %H:%M UTC") if isinstance(expiry, datetime) else "Unknown"
            lines.append(f"• {html.escape(item.get('channel_name', str(item['channel_id'])))} — {html.escape(item.get('status', 'unknown'))} — {expiry_text}")
        bot.send_message(message.chat.id, "\n".join(lines), parse_mode="HTML")
    except ValueError:
        bot.reply_to(message, "Invalid Telegram user ID.")


@bot.message_handler(commands=["payments"])
def payments_command(message):
    if not admin_only(message):
        return
    rows = list(payments_col.find().sort("created_at", DESCENDING).limit(15))
    if not rows:
        bot.reply_to(message, "No payment history yet.")
        return
    lines = ["💳 <b>Recent payments</b>"]
    for item in rows:
        lines.append(
            f"• <code>{item['_id']}</code> | {html.escape(str(item.get('status', 'unknown')))} | "
            f"User <code>{item.get('user_id')}</code> | {money(item.get('amount', '?'))}"
        )
    bot.send_message(message.chat.id, "\n".join(lines), parse_mode="HTML")


# ---------------------------------------------------------------------------
# ADMIN PANEL / COMMANDS
# ---------------------------------------------------------------------------

def admin_home(chat_id: int):
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("➕ Add Channel", callback_data="admin:add"),
        types.InlineKeyboardButton("📚 Channels", callback_data="admin:channels"),
        types.InlineKeyboardButton("⏳ Pending Payments", callback_data="admin:pending"),
        types.InlineKeyboardButton("📊 Statistics", callback_data="admin:stats"),
        types.InlineKeyboardButton("💰 Revenue", callback_data="admin:revenue"),
        types.InlineKeyboardButton("👥 Users", callback_data="admin:users"),
    )
    bot.send_message(chat_id, "🛠 <b>Subscription Admin Panel</b>", reply_markup=markup, parse_mode="HTML")


@bot.message_handler(commands=["admin"])
def admin_command(message):
    if admin_only(message):
        admin_home(message.chat.id)


@bot.message_handler(commands=["channels"])
def channels_command(message):
    if admin_only(message):
        show_channels(message.chat.id)


@bot.message_handler(commands=["pending"])
def pending_command(message):
    if admin_only(message):
        show_pending(message.chat.id)


@bot.message_handler(commands=["stats"])
def stats_command(message):
    if admin_only(message):
        show_stats(message.chat.id)


@bot.message_handler(commands=["users"])
def users_command(message):
    if admin_only(message):
        show_users(message.chat.id)


@bot.message_handler(commands=["add"])
def add_channel_command(message):
    if not admin_only(message):
        return
    prompt_add_channel(message.chat.id)


def prompt_add_channel(chat_id: int):
    msg = bot.send_message(
        chat_id,
        "Forward a message from the channel where the bot is an administrator."
    )
    bot.register_next_step_handler(msg, receive_forwarded_channel)


def receive_forwarded_channel(message):
    if not admin_only(message):
        return

    forwarded = getattr(message, "forward_from_chat", None)
    if not forwarded:
        # Newer Telegram forward metadata may expose the chat in forward_origin.
        origin = getattr(message, "forward_origin", None)
        forwarded = getattr(origin, "chat", None) if origin else None

    if not forwarded or getattr(forwarded, "type", "") not in ("channel", "supergroup"):
        bot.send_message(message.chat.id, "❌ Channel forward detect nahi hua. /add se retry karein.")
        return

    channel_id = int(forwarded.id)
    channel_name = getattr(forwarded, "title", None) or str(channel_id)
    msg = bot.send_message(
        message.chat.id,
        f"Detected: <b>{channel_name}</b>\n\n"
        "Enter plans in this format:\n"
        "<code>1440:99, 43200:299</code>\n\n"
        "Duration is in minutes. Example: 1440 = 1 day.",
        parse_mode="HTML",
    )
    bot.register_next_step_handler(msg, save_channel, channel_id, channel_name)


def save_channel(message, channel_id: int, channel_name: str):
    if not admin_only(message):
        return
    try:
        plans = parse_plans(message.text or "")
        # Verify bot has channel admin access before saving.
        member = bot.get_chat_member(channel_id, bot.get_me().id)
        if member.status not in ("administrator", "creator"):
            raise ValueError("Bot must be an administrator in that channel.")
        if member.status == "administrator":
            if not getattr(member, "can_invite_users", False):
                raise ValueError("Bot needs the Invite Users permission.")
            if not getattr(member, "can_restrict_members", False):
                raise ValueError("Bot needs the Restrict Members permission for expiry removal.")
        channels_col.update_one(
            {"channel_id": channel_id},
            {"$set": {
                "name": channel_name,
                "plans": plans,
                "admin_id": ADMIN_ID,
                "active": True,
                "updated_at": now_utc(),
            }, "$setOnInsert": {"created_at": now_utc()}},
            upsert=True,
        )
        audit("channel_saved", ADMIN_ID, {"channel_id": channel_id, "plans": plans})
        bot.send_message(
            message.chat.id,
            "✅ Channel saved.\n\n"
            "Permanent purchase/renewal URL (reusable):\n"
            f"<code>{channel_join_link(channel_id)}</code>\n\n"
            "This link always opens the plan menu while the channel is active. It is different from the one-time personal join link.",
            parse_mode="HTML",
        )
    except (ValueError, InvalidOperation) as exc:
        bot.send_message(message.chat.id, f"❌ Invalid setup: {exc}\nUse /add to retry.")
    except Exception:
        log.exception("Channel save failed")
        bot.send_message(message.chat.id, "❌ Could not save channel. Check bot admin permissions and logs.")


def show_channels(chat_id: int):
    markup = types.InlineKeyboardMarkup()
    channels = list(channels_col.find({"admin_id": ADMIN_ID}).sort("name", ASCENDING))
    for channel in channels:
        status = "🟢" if channel.get("active", True) else "🔴"
        markup.add(types.InlineKeyboardButton(
            f"{status} {channel['name']}",
            callback_data=f"channel:{channel['channel_id']}"
        ))
    markup.add(types.InlineKeyboardButton("➕ Add Channel", callback_data="admin:add"))
    bot.send_message(chat_id, "📚 <b>Managed channels</b>", reply_markup=markup, parse_mode="HTML")


def show_pending(chat_id: int):
    records = list(payments_col.find({"status": "pending"}).sort("created_at", ASCENDING).limit(30))
    if not records:
        bot.send_message(chat_id, "There are no pending payments.")
        return
    for p in records:
        markup = types.InlineKeyboardMarkup()
        markup.row(
            types.InlineKeyboardButton("✅ Approve", callback_data=f"approve:{p['_id']}"),
            types.InlineKeyboardButton("❌ Reject", callback_data=f"reject:{p['_id']}"),
        )
        caption = (
            f"Payment: <code>{p['_id']}</code>\n"
            f"User: {p.get('first_name', 'User')} ({p['user_id']})\n"
            f"Channel: {p.get('channel_name', p['channel_id'])}\n"
            f"Plan: {format_duration(int(p['duration_minutes']))}\n"
            f"Amount: <b>{money(p['amount'])}</b>"
        )
        try:
            if p.get("screenshot_type") == "document":
                bot.send_document(chat_id, p["screenshot_file_id"], caption=caption,
                                  reply_markup=markup, parse_mode="HTML")
            else:
                bot.send_photo(chat_id, p["screenshot_file_id"], caption=caption,
                               reply_markup=markup, parse_mode="HTML")
        except Exception:
            log.exception("Could not display pending payment %s", p["_id"])
            bot.send_message(chat_id, caption, reply_markup=markup, parse_mode="HTML")


def show_revenue_menu(chat_id: int):
    """Revenue is calculated only from admin-approved payments, by approval time."""
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("🕐 Last 24 Hours", callback_data="revenue:24h"),
        types.InlineKeyboardButton("📅 Last 7 Days", callback_data="revenue:7d"),
        types.InlineKeyboardButton("🗓 1 Month (30 Days)", callback_data="revenue:30d"),
    )
    markup.add(types.InlineKeyboardButton("⬅️ Admin Panel", callback_data="admin:home"))
    bot.send_message(chat_id, "💰 <b>Revenue Report</b>\nChoose a period:", reply_markup=markup, parse_mode="HTML")


def show_revenue(chat_id: int, period: str):
    periods = {
        "24h": (timedelta(hours=24), "Last 24 hours"),
        "7d": (timedelta(days=7), "Last 7 days"),
        "30d": (timedelta(days=30), "Last 1 month (30 days)"),
    }
    if period not in periods:
        bot.send_message(chat_id, "Invalid revenue period.")
        return
    delta, label = periods[period]
    cutoff = now_utc() - delta
    # reviewed_at is written only when the payment is approved. This avoids
    # counting pending/rejected payments or payments created before approval.
    rows = payments_col.find({
        "status": "approved",
        "reviewed_at": {"$gte": cutoff},
    }, {"amount": 1, "currency": 1})
    total = Decimal("0")
    count = 0
    for row in rows:
        try:
            amount = Decimal(str(row.get("amount", "0")))
            if amount.is_finite() and amount > 0:
                total += amount
                count += 1
        except (InvalidOperation, TypeError, ValueError):
            log.warning("Skipping invalid approved payment amount for %s", row.get("_id"))
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("🕐 24 Hours", callback_data="revenue:24h"),
        types.InlineKeyboardButton("📅 7 Days", callback_data="revenue:7d"),
        types.InlineKeyboardButton("🗓 1 Month", callback_data="revenue:30d"),
    )
    markup.add(types.InlineKeyboardButton("⬅️ Revenue Menu", callback_data="admin:revenue"))
    markup.add(types.InlineKeyboardButton("⬅️ Admin Panel", callback_data="admin:home"))
    bot.send_message(
        chat_id,
        f"💰 <b>{label} Revenue</b>\n\n"
        f"Total received: <b>{money(total.quantize(Decimal('0.01')))}</b>\n"
        f"Approved payments: <b>{count}</b>\n"
        f"Calculation: approved payments only (based on approval time).",
        reply_markup=markup,
        parse_mode="HTML",
    )


def show_stats(chat_id: int):
    total_channels = channels_col.count_documents({"active": True})
    total_users = users_col.count_documents({})
    active_subs = users_col.count_documents({"expiry": {"$gt": now_utc()}})
    pending = payments_col.count_documents({"status": "pending"})
    approved = payments_col.count_documents({"status": "approved"})
    bot.send_message(
        chat_id,
        "📊 <b>Bot Statistics</b>\n\n"
        f"Channels: {total_channels}\n"
        f"Users/subscriptions: {total_users}\n"
        f"Active subscriptions: {active_subs}\n"
        f"Pending payments: {pending}\n"
        f"Approved payments: {approved}\n"
        "Revenue: open the separate 💰 Revenue button for period-wise reports.",
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("admin:"))
def admin_callbacks(call):
    if not admin_only(call):
        return
    safe_answer(call)
    action = call.data.split(":", 1)[1]
    if action == "home":
        admin_home(call.message.chat.id)
    elif action == "add":
        prompt_add_channel(call.message.chat.id)
    elif action == "channels":
        show_channels(call.message.chat.id)
    elif action == "pending":
        show_pending(call.message.chat.id)
    elif action == "stats":
        show_stats(call.message.chat.id)
    elif action == "users":
        show_users(call.message.chat.id)
    elif action == "revenue":
        show_revenue_menu(call.message.chat.id)


@bot.callback_query_handler(func=lambda c: c.data.startswith("revenue:"))
def revenue_callbacks(call):
    if not admin_only(call):
        return
    safe_answer(call)
    period = call.data.split(":", 1)[1]
    show_revenue(call.message.chat.id, period)


def show_users(chat_id: int):
    records = list(users_col.find().sort("expiry", DESCENDING).limit(20))
    if not records:
        bot.send_message(chat_id, "No subscriptions found.")
        return
    lines = ["👥 <b>Latest subscriptions</b>"]
    for item in records:
        expiry = item.get("expiry")
        expiry_text = expiry.strftime("%Y-%m-%d %H:%M UTC") if isinstance(expiry, datetime) else "Unknown"
        lines.append(
            f"• User <code>{item['user_id']}</code> | "
            f"Channel <code>{item['channel_id']}</code> | {expiry_text}"
        )
    bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML")


@bot.callback_query_handler(func=lambda c: c.data.startswith("channel:"))
def channel_detail(call):
    if not admin_only(call):
        return
    safe_answer(call)
    try:
        channel_id = int(call.data.split(":", 1)[1])
    except ValueError:
        return
    channel = channels_col.find_one({"channel_id": channel_id, "admin_id": ADMIN_ID})
    if not channel:
        bot.send_message(call.message.chat.id, "Channel not found.")
        return

    active = channel.get("active", True)
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(
        "🔴 Deactivate" if active else "🟢 Activate",
        callback_data=f"toggle:{channel_id}"
    ))
    markup.add(types.InlineKeyboardButton("🔗 Open reusable purchase link", url=channel_join_link(channel_id)))
    plans_text = "\n".join(
        f"• {format_duration(int(k))}: {money(v)}"
        for k, v in channel["plans"].items()
    )
    bot.send_message(
        call.message.chat.id,
        f"<b>{channel['name']}</b>\nStatus: {'Active' if active else 'Inactive'}\n\n"
        f"Plans:\n{plans_text}\n\nChannel ID: <code>{channel_id}</code>",
        reply_markup=markup,
        parse_mode="HTML",
    )


@bot.callback_query_handler(func=lambda c: c.data.startswith("toggle:"))
def toggle_channel(call):
    if not admin_only(call):
        return
    safe_answer(call)
    channel_id = int(call.data.split(":", 1)[1])
    channel = channels_col.find_one({"channel_id": channel_id, "admin_id": ADMIN_ID})
    if not channel:
        bot.send_message(call.message.chat.id, "Channel not found.")
        return
    new_status = not channel.get("active", True)
    channels_col.update_one(
        {"channel_id": channel_id, "admin_id": ADMIN_ID},
        {"$set": {"active": new_status, "updated_at": now_utc()}}
    )
    audit("channel_status_changed", ADMIN_ID, {"channel_id": channel_id, "active": new_status})
    bot.send_message(call.message.chat.id, f"Channel is now {'active' if new_status else 'inactive'}.")


# ---------------------------------------------------------------------------
# PAYMENT APPROVAL / REJECTION
# ---------------------------------------------------------------------------

@bot.callback_query_handler(func=lambda c: c.data.startswith("approve:"))
def approve_payment(call):
    if not admin_only(call):
        return
    safe_answer(call, "Processing approval...")
    payment_id = call.data.split(":", 1)[1]
    payment = get_payment(payment_id)
    if not payment or payment.get("status") != "pending":
        bot.send_message(call.message.chat.id, "This payment is not pending or was already processed.")
        return
    claimed = payments_col.find_one_and_update(
        {"_id": payment["_id"], "status": "pending"},
        {"$set": {"status": "approving", "reviewed_by": ADMIN_ID, "updated_at": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        bot.send_message(call.message.chat.id, "Payment was already processed.")
        return

    try:
        channel = channels_col.find_one({"channel_id": payment["channel_id"]})
        if not channel or not channel.get("active", True):
            raise RuntimeError("Channel record not found or is inactive. Reactivate it before approval.")
        duration = int(payment["duration_minutes"])
        user_filter = {"user_id": payment["user_id"], "channel_id": payment["channel_id"]}
        current = users_col.find_one(user_filter)
        applied_ids = (current or {}).get("applied_payment_ids", [])

        # Idempotency: if a previous approval attempt already extended the
        # subscription but failed before marking the payment approved, do not
        # extend it a second time on retry.
        if payment_id in applied_ids:
            expiry = current["expiry"]
        else:
            current_expiry = current.get("expiry") if current else None
            base_time = current_expiry if isinstance(current_expiry, datetime) and current_expiry > now_utc() else now_utc()
            expiry = base_time + timedelta(minutes=duration)
            if current:
                updated_sub = users_col.update_one(
                    {"_id": current["_id"], "applied_payment_ids": {"$ne": payment_id},
                     "expiry": current.get("expiry")},
                    {"$set": {"expiry": expiry, "status": "active", "channel_name": payment.get("channel_name", channel["name"]),
                              "last_payment_id": payment_id, "reminder_24h_sent": False,
                              "reminder_1h_sent": False, "updated_at": now_utc()},
                     "$addToSet": {"applied_payment_ids": payment_id}},
                )
                if updated_sub.modified_count != 1:
                    # A concurrent/retried update may have applied it already.
                    current = users_col.find_one(user_filter)
                    if not current or payment_id not in current.get("applied_payment_ids", []):
                        raise RuntimeError("Subscription changed concurrently; retry approval.")
                    expiry = current["expiry"]
            else:
                try:
                    users_col.insert_one({
                        **user_filter,
                        "channel_name": payment.get("channel_name", channel["name"]),
                        "expiry": expiry,
                        "last_payment_id": payment_id,
                        "applied_payment_ids": [payment_id],
                        "status": "active",
                        "reminder_24h_sent": False,
                        "reminder_1h_sent": False,
                        "created_at": now_utc(),
                        "updated_at": now_utc(),
                    })
                except DuplicateKeyError:
                    current = users_col.find_one(user_filter)
                    if not current or payment_id not in current.get("applied_payment_ids", []):
                        raise RuntimeError("Subscription was created concurrently; retry approval.")
                    expiry = current["expiry"]

        # Every renewal gets a fresh one-time user-bound join-request link,
        # while the permanent admin purchase URL remains reusable.
        invite = bot.create_chat_invite_link(
            payment["channel_id"],
            creates_join_request=True,
            expire_date=int(expiry.timestamp()),
            name=f"sub-{payment['user_id']}-{payment_id[:6]}",
        )
        users_col.update_one(
            user_filter,
            {"$set": {"invite_link": invite.invite_link, "invite_used": False,
                      "status": "active", "updated_at": now_utc()}},
        )
        payments_col.update_one(
            {"_id": payment["_id"], "status": "approving"},
            {"$set": {
                "status": "approved", "reviewed_by": ADMIN_ID,
                "reviewed_at": now_utc(), "approved_at": now_utc(), "updated_at": now_utc(),
                "expiry": expiry, "invite_link": invite.invite_link,
            }, "$unset": {"active_key": ""}}
        )
        bot.send_message(
            payment["user_id"],
            "🎉 <b>Payment approved!</b>\n\n"
            f"Channel: {html.escape(channel['name'])}\n"
            f"Plan: {format_duration(duration)}\n"
            f"New expiry: {expiry.strftime('%d %b %Y, %H:%M UTC')}\n\n"
            "Your personal join-request link (one-time, user-bound):\n"
            f"{invite.invite_link}\n\n"
            "Do not forward this link. Only your Telegram account can use it.",
            parse_mode="HTML",
        )
        bot.send_message(call.message.chat.id, f"✅ Payment {payment_id} approved.")
        audit("payment_approved", ADMIN_ID, {"payment_id": payment_id, "user_id": payment["user_id"]})
    except Exception as exc:
        log.exception("Approval failed for payment %s", payment_id)
        payments_col.update_one(
            {"_id": payment["_id"], "status": "approving"},
            {"$set": {"status": "pending", "last_error": str(exc), "updated_at": now_utc()}}
        )
        bot.send_message(call.message.chat.id, "❌ Approval failed. Payment remains pending. Check bot admin permissions and logs.")


@bot.callback_query_handler(func=lambda c: c.data.startswith("reject:"))
def reject_payment(call):
    if not admin_only(call):
        return
    safe_answer(call)
    payment_id = call.data.split(":", 1)[1]
    payment = get_payment(payment_id)
    if not payment:
        bot.send_message(call.message.chat.id, "Payment not found.")
        return
    updated = payments_col.update_one(
        {"_id": payment["_id"], "status": "pending"},
        {"$set": {"status": "rejected", "reviewed_by": ADMIN_ID,
                  "reviewed_at": now_utc(), "updated_at": now_utc()}, "$unset": {"active_key": ""}}
    )
    if updated.modified_count != 1:
        bot.send_message(call.message.chat.id, "Payment was already processed.")
        return
    try:
        bot.send_message(
            payment["user_id"],
            "❌ Your payment request was rejected by admin. If you believe this is a mistake, please contact admin.",
            reply_markup=user_keyboard(payment["channel_id"]),
        )
    except Exception:
        log.warning("Could not notify rejected user %s", payment["user_id"])
    bot.send_message(call.message.chat.id, f"❌ Payment {payment_id} rejected.")
    audit("payment_rejected", ADMIN_ID, {"payment_id": payment_id, "user_id": payment["user_id"]})


@bot.chat_join_request_handler()
def handle_join_request(join_request):
    user_id = join_request.from_user.id
    channel_id = join_request.chat.id
    invite_obj = getattr(join_request, "invite_link", None)
    invite_url = getattr(invite_obj, "invite_link", None) if invite_obj else None
    now = now_utc()
    sub = users_col.find_one({
        "user_id": user_id, "channel_id": channel_id,
        "status": "active", "expiry": {"$gt": now},
        "invite_link": invite_url, "invite_used": {"$ne": True},
    }) if invite_url else None

    if not sub:
        try:
            bot.decline_chat_join_request(channel_id, user_id)
        except Exception:
            log.warning("Could not decline unauthorized join request user=%s channel=%s", user_id, channel_id)
        audit("join_request_declined", 0, {"user_id": user_id, "channel_id": channel_id})
        return

    claimed = users_col.find_one_and_update(
        {"_id": sub["_id"], "user_id": user_id, "channel_id": channel_id,
         "invite_link": invite_url, "invite_used": {"$ne": True},
         "status": "active", "expiry": {"$gt": now_utc()}},
        {"$set": {"invite_used": True, "joined_at": now_utc(), "updated_at": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if not claimed:
        try:
            bot.decline_chat_join_request(channel_id, user_id)
        except Exception:
            pass
        return
    try:
        bot.approve_chat_join_request(channel_id, user_id)
        audit("join_request_approved", 0, {"user_id": user_id, "channel_id": channel_id})
    except Exception:
        log.exception("Join request approval failed user=%s channel=%s", user_id, channel_id)
        users_col.update_one(
            {"_id": sub["_id"], "invite_link": invite_url},
            {"$set": {"invite_used": False, "updated_at": now_utc()}}
        )
        try:
            bot.decline_chat_join_request(channel_id, user_id)
        except Exception:
            pass


@bot.chat_member_handler()
def handle_member_update(update):
    old_status = getattr(update.old_chat_member, "status", None)
    new_status = getattr(update.new_chat_member, "status", None)
    if new_status != "left" or old_status in ("left", "kicked"):
        return
    user_id, channel_id = update.new_chat_member.user.id, update.chat.id
    sub = users_col.find_one({
        "user_id": user_id, "channel_id": channel_id,
        "status": "active", "expiry": {"$gt": now_utc()},
    })
    if not sub:
        return
    try:
        expiry = sub["expiry"]
        invite = bot.create_chat_invite_link(
            channel_id, creates_join_request=True,
            expire_date=int(expiry.timestamp()),
            name=f"rejoin-{user_id}-{int(time.time())}",
        )
        users_col.update_one(
            {"_id": sub["_id"], "expiry": {"$gt": now_utc()}},
            {"$set": {"invite_link": invite.invite_link, "invite_used": False,
                      "rejoin_link_sent_at": now_utc(), "updated_at": now_utc()}}
        )
        bot.send_message(
            user_id,
            "🔄 We noticed you left a subscribed channel. Your subscription is still active.\n\n"
            f"Use this fresh personal rejoin link: {invite.invite_link}\n\n"
            "Only your Telegram account can use it.",
        )
        audit("fresh_rejoin_link_sent", 0, {"user_id": user_id, "channel_id": channel_id})
    except Exception:
        log.exception("Could not create automatic rejoin link for user=%s channel=%s", user_id, channel_id)


@bot.message_handler(commands=["rejoin"])
def rejoin_command(message):
    sub = users_col.find_one({"user_id": message.from_user.id, "status": "active", "expiry": {"$gt": now_utc()}})
    if not sub:
        bot.reply_to(message, "No active subscription found. Please renew or contact admin.")
        return
    try:
        invite = bot.create_chat_invite_link(
            sub["channel_id"], creates_join_request=True,
            expire_date=int(sub["expiry"].timestamp()),
            name=f"rejoin-{message.from_user.id}-{int(time.time())}",
        )
        users_col.update_one(
            {"_id": sub["_id"]},
            {"$set": {"invite_link": invite.invite_link, "invite_used": False, "updated_at": now_utc()}}
        )
        bot.reply_to(message, f"Your fresh personal rejoin link:\n{invite.invite_link}")
    except Exception:
        log.exception("Manual rejoin link generation failed")
        bot.reply_to(message, "Could not create a rejoin link. Please contact admin.")


# ---------------------------------------------------------------------------
# EXPIRY WORKER
# ---------------------------------------------------------------------------

def send_expiry_reminders():
    now = now_utc()
    for hours, field in ((24, "reminder_24h_sent"), (1, "reminder_1h_sent")):
        upper = now + timedelta(hours=hours)
        cursor = users_col.find({
            "status": "active", "expiry": {"$gt": now, "$lte": upper}, field: {"$ne": True}
        })
        for sub in cursor:
            claimed = users_col.update_one(
                {"_id": sub["_id"], field: {"$ne": True}, "expiry": sub["expiry"]},
                {"$set": {field: True, "updated_at": now_utc()}}
            )
            if claimed.modified_count:
                try:
                    bot.send_message(
                        sub["user_id"],
                        f"⏰ Subscription reminder: your access to {html.escape(sub.get('channel_name', 'the channel'))} "
                        f"expires within the next {hours} hour(s). Renew before expiry to keep access.",
                        parse_mode="HTML",
                    )
                except Exception:
                    log.info("Could not send %s-hour reminder to %s", hours, sub["user_id"])


def kick_expired_users():
    now = now_utc()
    cursor = users_col.find({"status": {"$ne": "expired"}, "expiry": {"$lte": now}})
    for subscription in cursor:
        user_id, channel_id = subscription["user_id"], subscription["channel_id"]
        try:
            bot.ban_chat_member(channel_id, user_id)
            bot.unban_chat_member(channel_id, user_id, only_if_banned=True)
            users_col.update_one(
                {"_id": subscription["_id"], "expiry": {"$lte": now_utc()}},
                {"$set": {"status": "expired", "expired_at": now_utc(),
                          "invite_link": None, "invite_used": True, "updated_at": now_utc()}}
            )
            try:
                bot.send_message(user_id, "⏰ Your channel subscription has expired. Use /start to renew or contact admin.")
            except Exception:
                log.info("Expiry notification could not be sent to user %s", user_id)
            audit("subscription_expired", 0, {"user_id": user_id, "channel_id": channel_id})
            log.info("Expired subscription removed: user=%s channel=%s", user_id, channel_id)
        except ApiTelegramException as exc:
            log.warning("Could not remove expired user=%s channel=%s: %s", user_id, channel_id, exc)
        except Exception:
            log.exception("Unexpected expiry error for user=%s", user_id)


# ---------------------------------------------------------------------------
# STARTUP
# ---------------------------------------------------------------------------

def main():
    connect_database()
    setup_indexes()

    web_thread = Thread(target=run_web, daemon=True)
    web_thread.start()

    scheduler = BackgroundScheduler(timezone=TIMEZONE_NAME)
    scheduler.add_job(
        kick_expired_users, "interval", minutes=EXPIRY_CHECK_MINUTES,
        id="expiry_worker", replace_existing=True, max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        send_expiry_reminders, "interval", minutes=5,
        id="expiry_reminders", replace_existing=True, max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        qr_countdown_worker, "interval", seconds=QR_REFRESH_SECONDS,
        id="qr_countdown_worker", replace_existing=True, max_instances=1, coalesce=True,
    )
    scheduler.start()

    try:
        bot.remove_webhook()
        log.info("Bot started successfully")
        bot.infinity_polling(
            timeout=30,
            long_polling_timeout=25,
            skip_pending=True,
            allowed_updates=["message", "callback_query", "chat_join_request", "chat_member"],
        )
    except KeyboardInterrupt:
        log.info("Shutdown requested")
    finally:
        scheduler.shutdown(wait=False)
        mongo.close()


if __name__ == "__main__":
    main()
