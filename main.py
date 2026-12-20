
import asyncio
import html
import json
import logging
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import asyncpg
import boto3
from botocore.config import Config
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BusinessConnection, BusinessMessagesDeleted, CallbackQuery, FSInputFile,
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, LabeledPrice,
    Message, PreCheckoutQuery, ReplyKeyboardMarkup,
)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("business_tracker")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "8186302179"))
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
DB_URL = os.getenv("SUPABASE_DB_URL", "").strip()

R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME", "").strip()
R2_ENDPOINT_URL = os.getenv(
    "R2_ENDPOINT_URL",
    f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
    if R2_ACCOUNT_ID else ""
)

PRICE_STARS = int(os.getenv("SUBSCRIPTION_PRICE_STARS", "100"))
SUBSCRIPTION_DAYS = 30
SUBSCRIPTION_PERIOD = 2_592_000
RETENTION_DAYS = 90
BOT_SIGNATURE = os.getenv("BOT_SIGNATURE", "").strip()
WELCOME_PHOTO_URL = os.getenv("WELCOME_PHOTO_URL", "").strip()
PREVIEW_PHOTO_URL = os.getenv("PREVIEW_PHOTO_URL", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN")
if not DB_URL:
    raise RuntimeError("Не задан SUPABASE_DB_URL")
if not all((
    R2_ACCOUNT_ID,
    R2_ACCESS_KEY_ID,
    R2_SECRET_ACCESS_KEY,
    R2_BUCKET_NAME
)):
    raise RuntimeError("Не заданы настройки Cloudflare R2")
if not 1 <= PRICE_STARS <= 10000:
    raise RuntimeError("SUBSCRIPTION_PRICE_STARS должен быть от 1 до 10000")

pool = None

s3 = boto3.client(
    "s3",
    endpoint_url=R2_ENDPOINT_URL,
    aws_access_key_id=R2_ACCESS_KEY_ID,
    aws_secret_access_key=R2_SECRET_ACCESS_KEY,
    region_name="auto",
    config=Config(
        signature_version="s3v4",
        retries={"max_attempts": 4, "mode": "standard"}
    ),
)

dp = Dispatcher()
bot_username = ""
admin_pending = {}

DDL = """
CREATE TABLE IF NOT EXISTS users (
  user_id BIGINT PRIMARY KEY,
  language TEXT NOT NULL DEFAULT 'ru',
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS business_connections (
  connection_id TEXT PRIMARY KEY,
  user_id BIGINT NOT NULL,
  can_reply BOOLEAN NOT NULL DEFAULT false,
  is_enabled BOOLEAN NOT NULL DEFAULT true,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS message_cache (
  connection_id TEXT NOT NULL,
  chat_id BIGINT NOT NULL,
  message_id BIGINT NOT NULL,
  payload JSONB NOT NULL,
  r2_key TEXT,
  expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '90 days'),
  PRIMARY KEY(connection_id, chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS message_cache_expiry_idx
ON message_cache(expires_at);

CREATE TABLE IF NOT EXISTS subscriptions (
  user_id BIGINT PRIMARY KEY,
  expires_at TIMESTAMPTZ,
  eternal BOOLEAN NOT NULL DEFAULT false,
  eternal_granted_by BIGINT,
  eternal_granted_at TIMESTAMPTZ,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS star_payments (
  telegram_charge_id TEXT PRIMARY KEY,
  user_id BIGINT NOT NULL,
  amount INTEGER NOT NULL,
  currency TEXT NOT NULL,
  invoice_payload TEXT NOT NULL,
  is_recurring BOOLEAN NOT NULL DEFAULT false,
  is_first_recurring BOOLEAN NOT NULL DEFAULT false,
  expires_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS admin_audit (
  id BIGSERIAL PRIMARY KEY,
  actor_id BIGINT NOT NULL,
  target_id BIGINT NOT NULL,
  action TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


async def db():
    assert pool is not None
    return pool


async def init_db():
    global pool

    pool = await asyncpg.create_pool(
        DB_URL,
        min_size=1,
        max_size=int(os.getenv("DATABASE_POOL_SIZE", "5")),
        command_timeout=30,
        ssl="require",
        statement_cache_size=0
    )

    async with pool.acquire() as con:
        await con.execute(DDL)

    log.info("Supabase PostgreSQL подключён")


LANGS = ("ru", "en", "uk")

TEXT = {
    "ru": {
        "connect": "🟢 Подключить",
        "how": "🤓 Как работает бот?",
        "lang": "🌐 Язык",
        "sub": "⭐ Подписка",
        "admin": "🛠 Админ-панель",
        "welcome": (
            "<b>Добро пожаловать!</b>\n\n"
            "Бот уведомляет об изменении и удалении сообщений "
            "в подключённых чатах Telegram Business.\n\n"
            "Чтобы подключить: нажмите «🟢 Подключить», "
            "затем выберите бота в Настройки → Telegram Business → Чат-боты."
        ),
        "connect_info": (
            "<b>Как подключить:</b> Настройки → Telegram Business "
            "→ Чат-боты → выберите @{username} и настройте нужные чаты."
        ),
        "how_info": (
            "Бот сохраняет доступные ему сообщения и уведомляет "
            "об их редактировании или удалении. Доступность медиа "
            "и одноразового контента ограничена возможностями Telegram Bot API."
        ),
        "choose": "🌐 Выберите язык интерфейса:",
        "changed": "✅ Язык изменён.",
        "sub_info": (
            "⭐ Подписка: <b>{price} Stars за 30 дней</b>. "
            "Автоматическое продление включено. Нажмите /subscribe для оформления."
        ),
        "active": "✅ Доступ активен до {until}.",
        "eternal": "♾ У вас вечный доступ.",
        "admin_title": (
            "<b>Админ-панель владельца</b>\n"
            "Выдавать и отключать вечные подписки может только владелец."
        ),
        "grant": "🎁 Выдать вечную подписку",
        "revoke": "🚫 Отключить вечную подписку",
        "enter_id": "Отправьте числовой Telegram ID пользователя.",
        "granted": "✅ Вечная подписка выдана пользователю <code>{uid}</code>.",
        "revoked": (
            "✅ Вечный статус отключён для <code>{uid}</code>. "
            "Оплаченный остаток сохранён."
        ),
        "no_access": "⛔ Нет доступа.",
        "bad_id": "Отправьте корректный положительный числовой Telegram ID.",
        "cancel": "Действие отменено.",
        "paid": "✅ Оплата получена. Доступ активен до {until}.",
        "cancelled": (
            "Автопродление отключено. "
            "Текущий оплаченный период остаётся активным."
        ),
        "cancel_help": "Для отмены автопродления используйте /cancel_subscription.",
        "not_active": "Активная подписка не найдена.",
        "payment_error": "Не удалось проверить оплату. Обратитесь к владельцу бота.",
    },
    "en": {
        "connect": "🟢 Connect",
        "how": "🤓 How does it work?",
        "lang": "🌐 Language",
        "sub": "⭐ Subscription",
        "admin": "🛠 Admin panel",
        "welcome": (
            "<b>Welcome!</b>\n\n"
            "The bot notifies you when messages in connected "
            "Telegram Business chats are edited or deleted."
        ),
        "connect_info": (
            "Open Settings → Telegram Business → Chatbots, "
            "select @{username}, and choose the chats."
        ),
        "how_info": (
            "The bot caches messages available to it and notifies "
            "you about edits and deletions. Media availability is limited "
            "by the Telegram Bot API."
        ),
        "choose": "🌐 Choose interface language:",
        "changed": "✅ Language changed.",
        "sub_info": "⭐ Subscription: <b>{price} Stars for 30 days</b>.",
        "active": "✅ Access active until {until}.",
        "eternal": "♾ You have lifetime access.",
        "admin_title": "<b>Owner admin panel</b>",
        "grant": "🎁 Grant lifetime access",
        "revoke": "🚫 Revoke lifetime access",
        "enter_id": "Send the user's numeric Telegram ID.",
        "granted": "✅ Lifetime access granted to <code>{uid}</code>.",
        "revoked": "✅ Lifetime status revoked for <code>{uid}</code>. Paid time is preserved.",
        "no_access": "⛔ Access denied.",
        "bad_id": "Send a valid positive numeric Telegram ID.",
        "cancel": "Action cancelled.",
        "paid": "✅ Payment received. Access active until {until}.",
        "cancelled": "Auto-renewal disabled. Your paid period remains active.",
        "cancel_help": "Use /cancel_subscription to disable auto-renewal.",
        "not_active": "No active subscription found.",
        "payment_error": "Could not verify payment. Contact the bot owner.",
    },
    "uk": {
        "connect": "🟢 Підключити",
        "how": "🤓 Як працює бот?",
        "lang": "🌐 Мова",
        "sub": "⭐ Підписка",
        "admin": "🛠 Адмін-панель",
        "welcome": "<b>Вітаємо!</b>",
        "connect_info": (
            "Відкрийте Налаштування → Telegram Business → Чат-боти, "
            "виберіть @{username} та потрібні чати."
        ),
        "how_info": "Бот кешує доступні повідомлення та сповіщає про редагування чи видалення.",
        "choose": "🌐 Оберіть мову інтерфейсу:",
        "changed": "✅ Мову змінено.",
        "sub_info": "⭐ Підписка: <b>{price} Stars за 30 днів</b>.",
        "active": "✅ Доступ активний до {until}.",
        "eternal": "♾ У вас вічний доступ.",
        "admin_title": "<b>Адмін-панель власника</b>",
        "grant": "🎁 Видати вічну підписку",
        "revoke": "🚫 Вимкнути вічну підписку",
        "enter_id": "Надішліть числовий Telegram ID користувача.",
        "granted": "✅ Вічний доступ видано користувачу <code>{uid}</code>.",
        "revoked": "✅ Вічний статус вимкнено для <code>{uid}</code>. Оплачений час збережено.",
        "no_access": "⛔ Немає доступу.",
        "bad_id": "Надішліть коректний додатний числовий Telegram ID.",
        "cancel": "Дію скасовано.",
        "paid": "✅ Оплату отримано. Доступ активний до {until}.",
        "cancelled": "Автоподовження вимкнено. Оплачений період залишається активним.",
        "cancel_help": "Для вимкнення автоподовження використайте /cancel_subscription.",
        "not_active": "Активну підписку не знайдено.",
        "payment_error": "Не вдалося перевірити оплату. Зверніться до власника бота.",
    }
}


def norm_lang(code):
    if not code:
        return "ru"
    code = code.lower().split("-")[0]
    if code in LANGS:
        return code
    return "uk" if code == "ua" else "ru"


def tr(lang, key, **kwargs):
    return TEXT.get(lang, TEXT["ru"]).get(
        key,
        TEXT["ru"].get(key, key)
    ).format(**kwargs)


async def get_lang(uid: int, fallback=None):
    async with (await db()).acquire() as con:
        row = await con.fetchrow(
            "SELECT language FROM users WHERE user_id=$1",
            uid
        )
    return row["language"] if row else norm_lang(fallback)


async def save_user(uid: int, lang: str):
    async with (await db()).acquire() as con:
        await con.execute(
            """
            INSERT INTO users(user_id,language)
            VALUES($1,$2)
            ON CONFLICT(user_id)
            DO UPDATE SET language=EXCLUDED.language
            """,
            uid,
            lang
        )


def main_keyboard(lang, uid=None):
    rows = [
        [KeyboardButton(text=tr(lang, "connect"))],
        [KeyboardButton(text=tr(lang, "how"))],
        [KeyboardButton(text=tr(lang, "sub"))],
        [KeyboardButton(text=tr(lang, "lang"))]
    ]

    if uid == OWNER_ID:
        rows.append([
            KeyboardButton(text=tr(lang, "admin"))
        ])

    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True
    )


def lang_keyboard(current):
    names = {
        "ru": "🇷🇺 Русский",
        "en": "🇬🇧 English",
        "uk": "🇺🇦 Українська"
    }

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=("• " if x == current else "") + names[x],
                    callback_data=f"lang:{x}"
                )
            ]
            for x in LANGS
        ]
    )


def admin_keyboard(lang):
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=tr(lang, "grant"),
                    callback_data="owner:grant"
                )
            ],
            [
                InlineKeyboardButton(
                    text=tr(lang, "revoke"),
                    callback_data="owner:revoke"
                )
            ]
        ]
    )


async def access_status(uid: int):
    if uid == OWNER_ID or uid in ADMIN_IDS:
        return True, None, True

    async with (await db()).acquire() as con:
        row = await con.fetchrow(
            "SELECT expires_at, eternal FROM subscriptions WHERE user_id=$1",
            uid
        )

    if not row:
        return False, None, False

    if row["eternal"]:
        return True, None, True

    exp = row["expires_at"]
    return bool(exp and exp > datetime.now(timezone.utc)), exp, False


async def grant_paid(uid: int, expiry: datetime):
    async with (await db()).acquire() as con:
        await con.execute(
            """
            INSERT INTO subscriptions(user_id,expires_at)
            VALUES($1,$2)
            ON CONFLICT(user_id)
            DO UPDATE SET
                expires_at=GREATEST(
                    COALESCE(subscriptions.expires_at,now()),
                    EXCLUDED.expires_at
                ),
                updated_at=now()
            """,
            uid,
            expiry
        )


async def make_subscription_link(bot: Bot, uid: int):
    payload = f"sub30:{uid}:{uuid.uuid4().hex[:16]}"
    return await bot.create_invoice_link(
        title="Bot subscription",
        description="30-day access with automatic monthly renewal",
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[
            LabeledPrice(label="30 days access", amount=PRICE_STARS)
        ],
        subscription_period=SUBSCRIPTION_PERIOD
    )


@dp.message(Command("subscribe"))
async def subscribe_cmd(message: Message, bot: Bot):
    uid = message.from_user.id
    lang = await get_lang(uid, message.from_user.language_code)
    active, expiry, eternal = await access_status(uid)

    if eternal:
        await message.answer(tr(lang, "eternal"))
        return

    if active:
        await message.answer(
            tr(lang, "active", until=expiry.strftime("%d.%m.%Y %H:%M UTC"))
        )
        return

    try:
        link = await make_subscription_link(bot, uid)
        await message.answer(
            tr(lang, "sub_info", price=PRICE_STARS),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="⭐ Оплатить / Pay",
                            url=link
                        )
                    ]
                ]
            )
        )
    except Exception:
        log.exception("Не удалось создать invoice link")
        await message.answer("Не удалось создать ссылку оплаты. Попробуйте позже.")


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery, bot: Bot):
    valid = (
        q.currency == "XTR"
        and q.total_amount == PRICE_STARS
        and q.invoice_payload.startswith(f"sub30:{q.from_user.id}:")
    )
    await bot.answer_pre_checkout_query(
        q.id,
        ok=valid,
        error_message=None if valid else "Invalid subscription invoice"
    )


@dp.message(F.successful_payment)
async def payment_success(message: Message):
    p = message.successful_payment
    uid = message.from_user.id

    if (
        p.currency != "XTR"
        or p.total_amount != PRICE_STARS
        or not p.invoice_payload.startswith(f"sub30:{uid}:")
    ):
        log.error("Платёж с неожиданными параметрами: uid=%s", uid)
        await message.answer(tr(await get_lang(uid), "payment_error"))
        return

    exp_raw = getattr(p, "subscription_expiration_date", None)

    if exp_raw is None:
        exp = datetime.now(timezone.utc) + timedelta(days=30)
    elif isinstance(exp_raw, (int, float)):
        exp = datetime.fromtimestamp(exp_raw, tz=timezone.utc)
    else:
        exp = (
            exp_raw if exp_raw.tzinfo
            else exp_raw.replace(tzinfo=timezone.utc)
        )

    async with (await db()).acquire() as con:
        inserted = await con.fetchval(
            """
            INSERT INTO star_payments(
                telegram_charge_id,user_id,amount,currency,invoice_payload,
                is_recurring,is_first_recurring,expires_at
            )
            VALUES($1,$2,$3,$4,$5,$6,$7,$8)
            ON CONFLICT(telegram_charge_id) DO NOTHING
            RETURNING telegram_charge_id
            """,
            p.telegram_payment_charge_id,
            uid,
            p.total_amount,
            p.currency,
            p.invoice_payload,
            bool(getattr(p, "is_recurring", False)),
            bool(getattr(p, "is_first_recurring", False)),
            exp
        )

    if not inserted:
        log.warning("Повторный successful_payment charge_id=%s", p.telegram_payment_charge_id)
        return

    await grant_paid(uid, exp)
    lang = await get_lang(uid, message.from_user.language_code)
    await message.answer(
        tr(lang, "paid", until=exp.strftime("%d.%m.%Y %H:%M UTC"))
    )


@dp.message(Command("cancel_subscription"))
async def cancel_subscription(message: Message, bot: Bot):
    uid = message.from_user.id

    async with (await db()).acquire() as con:
        row = await con.fetchrow(
            """
            SELECT telegram_charge_id
            FROM star_payments
            WHERE user_id=$1
            ORDER BY is_first_recurring DESC, created_at ASC
            LIMIT 1
            """,
            uid
        )

    lang = await get_lang(uid, message.from_user.language_code)

    if not row:
        await message.answer(tr(lang, "not_active"))
        return

    try:
        await bot.edit_user_star_subscription(
            user_id=uid,
            telegram_payment_charge_id=row["telegram_charge_id"],
            is_canceled=True
        )
        await message.answer(tr(lang, "cancelled"))
    except Exception:
        log.exception("Не удалось отменить автопродление")
        await message.answer("Не удалось отменить автопродление. Попробуйте позже.")


@dp.message(Command("admin"))
async def admin_cmd(message: Message):
    if not message.from_user or message.from_user.id != OWNER_ID:
        await message.answer(tr("ru", "no_access"))
        return

    lang = await get_lang(OWNER_ID, message.from_user.language_code)
    await message.answer(
        tr(lang, "admin_title"),
        reply_markup=admin_keyboard(lang)
    )


@dp.callback_query(F.data.startswith("owner:"))
async def owner_action(callback: CallbackQuery):
    if callback.from_user.id != OWNER_ID:
        await callback.answer(tr("ru", "no_access"), show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    if action not in ("grant", "revoke"):
        await callback.answer()
        return

    admin_pending[OWNER_ID] = action
    lang = await get_lang(OWNER_ID, callback.from_user.language_code)
    await callback.message.answer(tr(lang, "enter_id"))
    await callback.answer()


@dp.message(
    F.text,
    lambda m: bool(
        m.from_user
        and m.from_user.id == OWNER_ID
        and OWNER_ID in admin_pending
    )
)
async def owner_target_id(message: Message):
    action = admin_pending.pop(OWNER_ID, None)
    if not action:
        return

    raw = message.text.strip()
    lang = await get_lang(OWNER_ID, message.from_user.language_code)

    if not raw.isdigit() or int(raw) <= 0:
        admin_pending[OWNER_ID] = action
        await message.answer(tr(lang, "bad_id"))
        return

    target = int(raw)

    async with (await db()).acquire() as con:
        if action == "grant":
            await con.execute(
                """
                INSERT INTO subscriptions(
                    user_id,eternal,eternal_granted_by,eternal_granted_at
                )
                VALUES($1,true,$2,now())
                ON CONFLICT(user_id)
                DO UPDATE SET
                    eternal=true,
                    eternal_granted_by=$2,
                    eternal_granted_at=now(),
                    updated_at=now()
                """,
                target, OWNER_ID
            )
            await con.execute(
                """
                INSERT INTO admin_audit(actor_id,target_id,action)
                VALUES($1,$2,'grant_eternal')
                """,
                OWNER_ID, target
            )
        else:
            await con.execute(
                """
                UPDATE subscriptions
                SET eternal=false,
                    eternal_granted_by=NULL,
                    eternal_granted_at=NULL,
                    updated_at=now()
                WHERE user_id=$1
                """,
                target
            )
            await con.execute(
                """
                INSERT INTO admin_audit(actor_id,target_id,action)
                VALUES($1,$2,'revoke_eternal')
                """,
                OWNER_ID, target
            )

    await message.answer(
        tr(lang, "granted" if action == "grant" else "revoked", uid=target)
    )


@dp.message(Command("cancel"))
async def cancel_pending(message: Message):
    if message.from_user and message.from_user.id == OWNER_ID:
        admin_pending.pop(OWNER_ID, None)
        await message.answer(tr(await get_lang(OWNER_ID), "cancel"))


def media_from_message(msg: Message):
    if msg.photo:
        return "photo", msg.photo[-1].file_id, "image/jpeg"
    if msg.video:
        return "video", msg.video.file_id, msg.video.mime_type or "video/mp4"
    if msg.voice:
        return "voice", msg.voice.file_id, msg.voice.mime_type or "audio/ogg"
    if msg.audio:
        return "audio", msg.audio.file_id, msg.audio.mime_type or "audio/mpeg"
    if msg.video_note:
        return "video_note", msg.video_note.file_id, "video/mp4"
    if msg.document:
        return "document", msg.document.file_id, msg.document.mime_type or "application/octet-stream"
    if msg.sticker:
        return "sticker", msg.sticker.file_id, "image/webp"
    if msg.animation:
        return "animation", msg.animation.file_id, "video/mp4"
    return None, None, None


async def upload_media(bot, file_id, mime, conn_id, chat_id, message_id):
    tg_file = await bot.get_file(file_id)
    if not tg_file.file_path:
        return None, None

    suffix = Path(tg_file.file_path).suffix or ".bin"
    key = f"business/{conn_id}/{chat_id}/{message_id}/{uuid.uuid4().hex}{suffix}"

    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp_path = Path(tmp.name)

    try:
        await bot.download_file(tg_file.file_path, destination=tmp_path)
        size = tmp_path.stat().st_size
        await asyncio.to_thread(
            s3.upload_file,
            str(tmp_path),
            R2_BUCKET_NAME,
            key,
            ExtraArgs={
                "ContentType": mime,
                "Metadata": {"retention-days": str(RETENTION_DAYS)}
            }
        )
        return key, size
    except Exception:
        log.exception("Не удалось загрузить медиа в R2")
        return None, None
    finally:
        tmp_path.unlink(missing_ok=True)


async def save_payload(conn_id: str, msg: Message, bot: Bot):
    payload = {
        "message_id": msg.message_id,
        "chat_id": msg.chat.id,
        "chat_title": msg.chat.title or str(msg.chat.id),
        "sender_id": msg.from_user.id if msg.from_user else None,
        "sender_full_name": msg.from_user.full_name if msg.from_user else "Неизвестный",
        "sender_username": msg.from_user.username if msg.from_user else None,
        "text": msg.text or msg.caption or "",
        "date": (msg.date or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        "is_timed": bool(
            getattr(msg, "ttl_seconds", None)
            or getattr(msg, "view_once", False)
        ),
        "has_media_spoiler": bool(getattr(msg, "has_media_spoiler", False)),
        "has_protected_content": bool(getattr(msg, "has_protected_content", False))
    }

    mtype, fid, mime = media_from_message(msg)
    payload.update(media_type=mtype, file_id=fid)

    r2_key, size = None, None
    if fid:
        r2_key, size = await upload_media(
            bot, fid, mime, conn_id, msg.chat.id, msg.message_id
        )

    payload["r2_key"] = r2_key
    payload["file_size"] = size

    async with (await db()).acquire() as con:
        await con.execute(
            """
            INSERT INTO message_cache(
                connection_id,chat_id,message_id,payload,r2_key,expires_at
            )
            VALUES($1,$2,$3,$4::jsonb,$5,now()+interval '90 days')
            ON CONFLICT(connection_id,chat_id,message_id)
            DO UPDATE SET
                payload=EXCLUDED.payload,
                r2_key=COALESCE(EXCLUDED.r2_key,message_cache.r2_key),
                expires_at=EXCLUDED.expires_at
            """,
            conn_id, msg.chat.id, msg.message_id,
            json.dumps(payload, ensure_ascii=False), r2_key
        )

    return payload


async def get_cached(conn_id, chat_id, message_id):
    async with (await db()).acquire() as con:
        row = await con.fetchrow(
            """
            SELECT payload FROM message_cache
            WHERE connection_id=$1 AND chat_id=$2 AND message_id=$3
              AND expires_at>now()
            """,
            conn_id, chat_id, message_id
        )
    return dict(row["payload"]) if row else None


async def resolve_owner(bot: Bot, conn_id: str):
    async with (await db()).acquire() as con:
        row = await con.fetchrow(
            """
            SELECT user_id FROM business_connections
            WHERE connection_id=$1 AND is_enabled=true
            """,
            conn_id
        )

    if row:
        return row["user_id"]

    try:
        bc = await bot.get_business_connection(
            business_connection_id=conn_id
        )
        if bc and bc.user:
            rights = getattr(bc, "rights", None)
            can_reply = bool(rights and getattr(rights, "can_reply", False))

            async with (await db()).acquire() as con:
                await con.execute(
                    """
                    INSERT INTO business_connections(
                        connection_id,user_id,can_reply,is_enabled
                    )
                    VALUES($1,$2,$3,$4)
                    ON CONFLICT(connection_id)
                    DO UPDATE SET
                        user_id=$2,can_reply=$3,is_enabled=$4,updated_at=now()
                    """,
                    conn_id, bc.user.id, can_reply, bool(bc.is_enabled)
                )
            return bc.user.id
    except Exception:
        log.exception("Cannot resolve business connection")

    return None


def user_header(data, lang="ru"):
    name = html.escape(data.get("sender_full_name") or "Неизвестный")
    uid = data.get("sender_id")
    username = data.get("sender_username")

    if username:
        uname = html.escape(username)
        return (
            f'<a href="https://t.me/{uname}">@{uname}</a> '
            f'({name})' + (f" [<code>{uid}</code>]" if uid else "")
        )
    if uid:
        return f'<a href="tg://user?id={uid}">{name}</a> [<code>{uid}</code>]'
    return name


def footer():
    if BOT_SIGNATURE:
        return "\n\n" + html.escape(BOT_SIGNATURE)
    if bot_username:
        return f"\n\n@{html.escape(bot_username)}"
    return ""


async def deliver(bot: Bot, owner_id: int, text: str, data=None):
    data = data or {}
    mtype = data.get("media_type")
    fid = data.get("file_id")
    caption = text[:1024] if text else None

    try:
        if fid and mtype == "photo":
            await bot.send_photo(owner_id, fid, caption=caption)
        elif fid and mtype == "video":
            await bot.send_video(owner_id, fid, caption=caption)
        elif fid and mtype == "voice":
            await bot.send_voice(owner_id, fid, caption=caption)
        elif fid and mtype == "audio":
            await bot.send_audio(owner_id, fid, caption=caption)
        elif fid and mtype == "document":
            await bot.send_document(owner_id, fid, caption=caption)
        elif fid and mtype == "animation":
            await bot.send_animation(owner_id, fid, caption=caption)
        elif fid and mtype == "sticker":
            await bot.send_message(owner_id, text or "Стикер")
            await bot.send_sticker(owner_id, fid)
        elif fid and mtype == "video_note":
            await bot.send_message(owner_id, text or "Видеосообщение")
            await bot.send_video_note(owner_id, fid)
        else:
            await bot.send_message(owner_id, text or "[Пустое сообщение]")

        log.info("[BUSINESS DEBUG] Уведомление отправлено owner=%s", owner_id)

    except Exception:
        log.exception("[BUSINESS DEBUG] Ошибка отправки по file_id, пробую R2")
        key = data.get("r2_key")

        if key:
            with tempfile.NamedTemporaryFile(delete=False) as tmp:
                path = Path(tmp.name)
            try:
                await asyncio.to_thread(
                    s3.download_file, R2_BUCKET_NAME, key, str(path)
                )
                await bot.send_document(
                    owner_id, FSInputFile(path), caption=caption
                )
                return
            except Exception:
                log.exception("Не удалось скачать объект из R2")
            finally:
                path.unlink(missing_ok=True)

        try:
            await bot.send_message(owner_id, text or "[Медиа недоступно]")
        except Exception:
            log.exception("Не удалось отправить fallback-уведомление")


async def allowed_owner(conn_id, bot):
    log.info("[BUSINESS DEBUG] Проверяем подключение: %s", conn_id)
    uid = await resolve_owner(bot, conn_id)

    if not uid:
        log.warning("[BUSINESS DEBUG] Не удалось определить владельца: %s", conn_id)
        return None

    ok, expiry, eternal = await access_status(uid)
    log.info(
        "[BUSINESS DEBUG] owner=%s access=%s eternal=%s expiry=%s OWNER_ID=%s",
        uid, ok, eternal, expiry, OWNER_ID
    )

    if not ok:
        log.warning("[BUSINESS DEBUG] Доступ запрещён для владельца %s", uid)
        return None

    return uid


@dp.business_connection()
async def business_connection_handler(connection: BusinessConnection):
    log.info(
        "[BUSINESS DEBUG] ПОЛУЧЕНО BUSINESS CONNECTION id=%s user=%s enabled=%s",
        connection.id,
        connection.user.id if connection.user else None,
        connection.is_enabled
    )

    if not connection.user:
        return

    rights = getattr(connection, "rights", None)
    can_reply = bool(rights and getattr(rights, "can_reply", False))

    async with (await db()).acquire() as con:
        await con.execute(
            """
            INSERT INTO business_connections(
                connection_id,user_id,can_reply,is_enabled
            )
            VALUES($1,$2,$3,$4)
            ON CONFLICT(connection_id)
            DO UPDATE SET
                user_id=$2,can_reply=$3,is_enabled=$4,updated_at=now()
            """,
            connection.id,
            connection.user.id,
            can_reply,
            bool(connection.is_enabled)
        )

    log.info(
        "[BUSINESS DEBUG] Business connection сохранён: user=%s enabled=%s can_reply=%s",
        connection.user.id, connection.is_enabled, can_reply
    )


@dp.business_message()
async def business_message_handler(message: Message, bot: Bot):
    log.info(
        "[BUSINESS DEBUG] BUSINESS MESSAGE chat=%s message=%s sender=%s connection=%s",
        message.chat.id if message.chat else None,
        message.message_id,
        message.from_user.id if message.from_user else None,
        message.business_connection_id
    )

    conn_id = message.business_connection_id
    if not conn_id or not message.chat:
        log.warning("[BUSINESS DEBUG] В business_message нет connection_id или chat")
        return

    owner = await allowed_owner(conn_id, bot)
    if not owner:
        log.warning("[BUSINESS DEBUG] Business message: owner не найден или нет доступа")
        return

    payload = await save_payload(conn_id, message, bot)

    if (
        message.from_user
        and message.from_user.id == owner
        and message.reply_to_message
    ):
        original = await get_cached(
            conn_id, message.chat.id, message.reply_to_message.message_id
        )
        if original:
            stamp = html.escape(original.get("date", ""))
            report = (
                f"{user_header(original)}\n"
                f"🕒 <code>{stamp}</code>\n\n"
                f"<blockquote>{html.escape(original.get('text') or '[Медиа]')}</blockquote>"
                f"{footer()}"
            )
            await deliver(bot, owner, report, original)
        return

    if payload.get("is_timed") and payload.get("sender_id") != owner:
        lang = await get_lang(owner)
        body = html.escape(payload.get("text") or "[Медиа]")
        report = (
            f"{user_header(payload, lang)}\n"
            f"⏱ <b>Одноразовое / с таймером</b>\n\n"
            f"<blockquote>{body}</blockquote>{footer()}"
        )
        await deliver(bot, owner, report, payload)


@dp.edited_business_message()
async def edited_business_message_handler(message: Message, bot: Bot):
    conn_id = message.business_connection_id

    log.info(
        "[BUSINESS DEBUG] EDITED MESSAGE chat=%s message=%s sender=%s connection=%s",
        message.chat.id if message.chat else None,
        message.message_id,
        message.from_user.id if message.from_user else None,
        conn_id
    )

    if not conn_id or not message.chat:
        log.warning("[BUSINESS DEBUG] Edited message без connection_id или chat")
        return

    owner = await allowed_owner(conn_id, bot)
    if not owner:
        log.warning("[BUSINESS DEBUG] Edited message: owner не найден или нет доступа")
        return

    old = await get_cached(conn_id, message.chat.id, message.message_id)
    log.info("[BUSINESS DEBUG] Старая версия в кеше: %s", bool(old))

    new = await save_payload(conn_id, message, bot)

    if new.get("sender_id") == owner:
        log.info("[BUSINESS DEBUG] Пропуск: редактирование собственного сообщения владельца")
        return

    old_text = html.escape(
        (old or {}).get("text") or "[Исходная версия не была сохранена]"
    )
    new_text = html.escape(new.get("text") or "[Пусто / медиа]")

    report = (
        f"{user_header(new)} изменил(а) сообщение:\n\n"
        f"Old:\n<blockquote>{old_text}</blockquote>\n\n"
        f"New:\n<blockquote>{new_text}</blockquote>{footer()}"
    )

    log.info("[BUSINESS DEBUG] Отправляю уведомление об изменении owner=%s", owner)
    await deliver(bot, owner, report, new)
    log.info("[BUSINESS DEBUG] Обработка edited_business_message завершена")


@dp.deleted_business_messages()
async def deleted_business_messages_handler(
    deleted: BusinessMessagesDeleted,
    bot: Bot
):
    conn_id = deleted.business_connection_id

    log.info(
        "[BUSINESS DEBUG] DELETED MESSAGE chat=%s ids=%s connection=%s",
        deleted.chat.id if deleted.chat else None,
        deleted.message_ids,
        conn_id
    )

    if not conn_id or not deleted.chat:
        log.warning("[BUSINESS DEBUG] Deleted message без connection_id или chat")
        return

    owner = await allowed_owner(conn_id, bot)
    if not owner:
        log.warning("[BUSINESS DEBUG] Deleted message: owner не найден или нет доступа")
        return

    lang = await get_lang(owner)

    async with (await db()).acquire() as con:
        for mid in deleted.message_ids:
            row = await con.fetchrow(
                """
                SELECT payload FROM message_cache
                WHERE connection_id=$1 AND chat_id=$2 AND message_id=$3
                """,
                conn_id, deleted.chat.id, mid
            )

            await con.execute(
                """
                DELETE FROM message_cache
                WHERE connection_id=$1 AND chat_id=$2 AND message_id=$3
                """,
                conn_id, deleted.chat.id, mid
            )

            if not row:
                await bot.send_message(
                    owner,
                    f"🗑 Сообщение удалено. ID: <code>{mid}</code> (не было в кеше).{footer()}"
                )
                continue

            data = dict(row["payload"])
            if data.get("sender_id") == owner:
                continue

            report = (
                f"{user_header(data, lang)} удалил(а) сообщение:\n"
                f"🗑 <code>{datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M:%S UTC')}</code>\n\n"
                f"<blockquote>{html.escape(data.get('text') or '[Медиа]')}</blockquote>"
                f"{footer()}"
            )
            await deliver(bot, owner, report, data)


@dp.message(Command("start"))
async def start(message: Message, bot: Bot):
    uid = message.from_user.id
    lang = await get_lang(uid, message.from_user.language_code)
    await save_user(uid, lang)

    text = tr(lang, "welcome")
    keyboard = main_keyboard(lang, uid)

    try:
        if WELCOME_PHOTO_URL:
            await bot.send_photo(
                message.chat.id,
                WELCOME_PHOTO_URL,
                caption=text,
                reply_markup=keyboard
            )
        else:
            await message.answer(text, reply_markup=keyboard)
    except Exception:
        await message.answer(text, reply_markup=keyboard)


@dp.message(Command("language"))
async def language_cmd(message: Message):
    lang = await get_lang(
        message.from_user.id,
        message.from_user.language_code
    )
    await message.answer(
        tr(lang, "choose"),
        reply_markup=lang_keyboard(lang)
    )


@dp.callback_query(F.data.startswith("lang:"))
async def language_callback(callback: CallbackQuery):
    lang = callback.data.split(":", 1)[1]
    if lang not in LANGS:
        lang = "ru"

    await save_user(callback.from_user.id, lang)
    await callback.answer(tr(lang, "changed"))

    if callback.message:
        await callback.message.answer(
            tr(lang, "welcome"),
            reply_markup=main_keyboard(lang, callback.from_user.id)
        )


@dp.message(Command("preview"))
async def preview_cmd(message: Message, bot: Bot):
    lang = await get_lang(
        message.from_user.id,
        message.from_user.language_code
    )

    text = (
        "<b>Пример уведомления</b>\n\n"
        "При редактировании бот показывает старую и новую версии. "
        "При удалении — сохранённый текст или медиа."
    )

    if PREVIEW_PHOTO_URL:
        try:
            await bot.send_photo(
                message.chat.id,
                PREVIEW_PHOTO_URL,
                caption=text,
                reply_markup=main_keyboard(lang, message.from_user.id)
            )
            return
        except Exception:
            pass

    await message.answer(
        text,
        reply_markup=main_keyboard(lang, message.from_user.id)
    )


@dp.message(F.text)
async def menu_buttons(message: Message):
    if not message.from_user:
        return

    lang = await get_lang(
        message.from_user.id,
        message.from_user.language_code
    )
    value = message.text

    if value in [tr(x, "connect") for x in LANGS]:
        await message.answer(
            tr(lang, "connect_info", username=html.escape(bot_username)),
            reply_markup=main_keyboard(lang, message.from_user.id)
        )

    elif value in [tr(x, "how") for x in LANGS]:
        await message.answer(
            tr(lang, "how_info"),
            reply_markup=main_keyboard(lang, message.from_user.id)
        )

    elif value in [tr(x, "lang") for x in LANGS]:
        await message.answer(
            tr(lang, "choose"),
            reply_markup=lang_keyboard(lang)
        )

    elif value in [tr(x, "sub") for x in LANGS]:
        await message.answer(
            tr(lang, "sub_info", price=PRICE_STARS)
        )

    elif value in [tr(x, "admin") for x in LANGS] and message.from_user.id == OWNER_ID:
        await message.answer(
            tr(lang, "admin_title"),
            reply_markup=admin_keyboard(lang)
        )


async def cleanup_loop():
    while True:
        try:
            async with (await db()).acquire() as con:
                await con.execute(
                    "DELETE FROM message_cache WHERE expires_at < now()"
                )
            log.info("Expired message metadata cleaned")
        except Exception:
            log.exception("Cleanup failed")

        await asyncio.sleep(6 * 60 * 60)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, fmt, *args):
        pass


def run_health_server():
    port = int(os.getenv("PORT", "8080"))
    ThreadingHTTPServer(
        ("0.0.0.0", port),
        HealthHandler
    ).serve_forever()


async def main():
    global bot_username

    Thread(
        target=run_health_server,
        daemon=True
    ).start()

    await init_db()

    bot = Bot(
        BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )

    me = await bot.get_me()
    bot_username = me.username or ""

    log.info("Бот @%s запущен. OWNER_ID=%s", bot_username, OWNER_ID)

    cleanup = asyncio.create_task(cleanup_loop())

    try:
        await dp.start_polling(
            bot,
            allowed_updates=[
                "message",
                "callback_query",
                "pre_checkout_query",
                "business_connection",
                "business_message",
                "edited_business_message",
                "deleted_business_messages"
            ],
            close_bot_session=True
        )
    finally:
        cleanup.cancel()
        try:
            await cleanup
        except asyncio.CancelledError:
            pass

        if pool:
            await pool.close()

        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
