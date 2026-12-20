import asyncio
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    Message,
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
    PreCheckoutQuery,
    LabeledPrice,
)

# ================= CONFIG =================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "8186302179"))
DATABASE_URL = os.getenv("SUPABASE_DB_URL") or os.getenv("DATABASE_URL", "")
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
ADMIN_IDS.add(OWNER_ID)

PRICE_STARS = int(os.getenv("SUBSCRIPTION_PRICE_STARS", "100"))
PORT = int(os.getenv("PORT", "8080"))
SIGNATURE = os.getenv("BOT_SIGNATURE", "")
SUBSCRIPTION_PERIOD = 2592000

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger(__name__)

bot = None
dp = Dispatcher()
pool = None


# ================= HEALTH SERVER =================

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is running")

    def log_message(self, *args):
        pass


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    log.info("Health server started")


# ================= DATABASE =================

async def init_db():
    global pool

    if not DATABASE_URL:
        raise RuntimeError("SUPABASE_DB_URL is missing")

    pool = await asyncpg.create_pool(
        DATABASE_URL,
        min_size=1,
        max_size=5,
        ssl="require",
    )

    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id BIGINT PRIMARY KEY,
                language TEXT DEFAULT 'ru',
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS business_connections (
                connection_id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                can_reply BOOLEAN DEFAULT FALSE,
                is_enabled BOOLEAN DEFAULT TRUE,
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS message_cache (
                connection_id TEXT NOT NULL,
                chat_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL,
                sender_id BIGINT,
                text TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY(connection_id, chat_id, message_id)
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                user_id BIGINT PRIMARY KEY,
                expires_at TIMESTAMPTZ,
                eternal BOOLEAN DEFAULT FALSE,
                eternal_granted_by BIGINT,
                eternal_granted_at TIMESTAMPTZ
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS star_payments (
                telegram_charge_id TEXT PRIMARY KEY,
                user_id BIGINT NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

        await conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_audit (
                id BIGSERIAL PRIMARY KEY,
                admin_id BIGINT NOT NULL,
                target_id BIGINT NOT NULL,
                action TEXT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """)

    log.info("Database initialized")


# ================= LANGUAGES =================

TEXT = {
    "ru": {
        "welcome": "👋 <b>Добро пожаловать!</b>\n\nБот отслеживает события Telegram Business.",
        "connect": "🔗 <b>Подключение</b>\n\nОткройте Telegram → Настройки → Telegram Business → Чат-боты. Выберите этого бота и выдайте необходимые разрешения.",
        "subscription": "⭐ <b>Подписка</b>\n\nСтоимость: {price} Stars за 30 дней.",
        "active": "✅ Подписка активна.",
        "inactive": "❌ Подписка не активна.",
        "language": "🌐 Выберите язык:",
        "paid": "✅ Оплата прошла успешно. Подписка активирована.",
    },
    "en": {
        "welcome": "👋 <b>Welcome!</b>\n\nThis bot monitors Telegram Business events.",
        "connect": "🔗 <b>Connect</b>\n\nOpen Telegram → Settings → Telegram Business → Chatbots. Select this bot and grant permissions.",
        "subscription": "⭐ <b>Subscription</b>\n\nPrice: {price} Stars for 30 days.",
        "active": "✅ Subscription active.",
        "inactive": "❌ Subscription inactive.",
        "language": "🌐 Choose language:",
        "paid": "✅ Payment successful. Subscription activated.",
    },
    "uk": {
        "welcome": "👋 <b>Ласкаво просимо!</b>\n\nБот відстежує події Telegram Business.",
        "connect": "🔗 <b>Підключення</b>\n\nВідкрийте Telegram → Налаштування → Telegram Business → Чат-боти. Оберіть цього бота та надайте дозволи.",
        "subscription": "⭐ <b>Підписка</b>\n\nВартість: {price} Stars за 30 днів.",
        "active": "✅ Підписка активна.",
        "inactive": "❌ Підписка не активна.",
        "language": "🌐 Оберіть мову:",
        "paid": "✅ Оплату успішно отримано. Підписку активовано.",
    },
}


async def get_language(user_id):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT language FROM users WHERE user_id=$1",
            user_id,
        )
    return row["language"] if row else "ru"


async def register_user(user_id):
    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO users(user_id)
            VALUES($1)
            ON CONFLICT(user_id) DO NOTHING
        """, user_id)


def keyboard(lang="ru"):
    labels = {
        "ru": ["🔗 Подключить", "📖 Как это работает", "⭐ Подписка", "🌐 Язык"],
        "en": ["🔗 Connect", "📖 How it works", "⭐ Subscription", "🌐 Language"],
        "uk": ["🔗 Підключити", "📖 Як це працює", "⭐ Підписка", "🌐 Мова"],
    }
    items = labels.get(lang, labels["ru"])
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=items[0]), KeyboardButton(text=items[1])],
            [KeyboardButton(text=items[2]), KeyboardButton(text=items[3])],
        ],
        resize_keyboard=True,
    )


# ================= SUBSCRIPTIONS =================

async def has_subscription(user_id):
    async with pool.acquire() as conn:
        row = await conn.fetchrow("""
            SELECT eternal, expires_at
            FROM subscriptions
            WHERE user_id=$1
        """, user_id)

    if not row:
        return False

    if row["eternal"]:
        return True

    return bool(
        row["expires_at"]
        and row["expires_at"] > datetime.now(timezone.utc)
    )


async def subscription_expiration(user_id):
    async with pool.acquire() as conn:
        return await conn.fetchval(
            "SELECT expires_at FROM subscriptions WHERE user_id=$1",
            user_id,
        )


async def create_invoice(message):
    payload = f"subscription_{message.from_user.id}_{uuid.uuid4().hex}"

    link = await bot.create_invoice_link(
        title="Подписка на 30 дней",
        description="Доступ к функциям Telegram Business бота.",
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label="Подписка", amount=PRICE_STARS)],
        subscription_period=SUBSCRIPTION_PERIOD,
    )

    markup = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text="⭐ Оплатить", url=link)
        ]]
    )

    await message.answer(
        f"⭐ Подписка на 30 дней\nСтоимость: {PRICE_STARS} Stars",
        reply_markup=markup,
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    if query.currency != "XTR":
        await query.answer(ok=False, error_message="Неверная валюта")
        return

    if query.total_amount != PRICE_STARS:
        await query.answer(ok=False, error_message="Неверная сумма")
        return

    if not query.invoice_payload.startswith("subscription_"):
        await query.answer(ok=False, error_message="Неверный счёт")
        return

    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def successful_payment(message: Message):
    payment = message.successful_payment

    if payment.currency != "XTR" or payment.total_amount != PRICE_STARS:
        await message.answer("Ошибка проверки платежа.")
        return

    charge_id = payment.telegram_payment_charge_id
    expires = (
        payment.subscription_expiration_date
        or datetime.now(timezone.utc) + timedelta(days=30)
    )

    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)

    async with pool.acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval("""
                INSERT INTO star_payments(
                    telegram_charge_id, user_id, amount, currency
                )
                VALUES($1,$2,$3,$4)
                ON CONFLICT(telegram_charge_id) DO NOTHING
                RETURNING telegram_charge_id
            """, charge_id, message.from_user.id,
                payment.total_amount, payment.currency)

            if inserted:
                await conn.execute("""
                    INSERT INTO subscriptions(user_id, expires_at, eternal)
                    VALUES($1,$2,FALSE)
                    ON CONFLICT(user_id)
                    DO UPDATE SET expires_at =
                        CASE
                            WHEN subscriptions.eternal
                            THEN subscriptions.expires_at
                            WHEN subscriptions.expires_at > NOW()
                            THEN GREATEST(subscriptions.expires_at, $2)
                            ELSE $2
                        END
                """, message.from_user.id, expires)

    await message.answer(TEXT["ru"]["paid"])


@dp.message(Command("subscribe"))
async def subscribe_command(message: Message):
    await create_invoice(message)


@dp.message(Command("status"))
async def status_command(message: Message):
    if await has_subscription(message.from_user.id):
        expires = await subscription_expiration(message.from_user.id)
        if expires:
            await message.answer(
                f"✅ Подписка активна до: {expires.strftime('%d.%m.%Y %H:%M UTC')}"
            )
        else:
            await message.answer("✅ У вас вечная подписка.")
    else:
        await message.answer("❌ Подписка не активна.")


@dp.message(Command("cancel_subscription"))
async def cancel_subscription(message: Message):
    try:
        payments = await bot.get_star_transactions(
            offset="",
            limit=100,
        )
        await message.answer(
            "Для отмены регулярного платежа откройте настройки "
            "платежей Telegram и отмените подписку там."
        )
    except Exception:
        log.exception("Cancel subscription error")
        await message.answer(
            "Не удалось обработать запрос. Отмените подписку "
            "в настройках платежей Telegram."
        )


# ================= ADMIN =================

@dp.message(Command("admin"))
async def admin_command(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("⛔ Нет доступа.")
        return

    await message.answer(
        "⚙️ <b>Админ-панель</b>\n\n"
        "/grant ID — выдать вечную подписку\n"
        "/revoke ID — забрать вечную подписку\n"
        "/users — количество пользователей"
    )


@dp.message(Command("grant"))
async def grant_command(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return

    parts = message.text.split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /grant USER_ID")
        return

    target = int(parts[1])

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO subscriptions(
                user_id, eternal, eternal_granted_by, eternal_granted_at
            )
            VALUES($1,TRUE,$2,NOW())
            ON CONFLICT(user_id)
            DO UPDATE SET
                eternal=TRUE,
                eternal_granted_by=$2,
                eternal_granted_at=NOW()
        """, target, message.from_user.id)

        await conn.execute("""
            INSERT INTO admin_audit(admin_id,target_id,action)
            VALUES($1,$2,'grant')
        """, message.from_user.id, target)

    await message.answer(f"✅ Вечная подписка выдана пользователю {target}.")

    try:
        await bot.send_message(target, "🎉 Вам выдана вечная подписка!")
    except Exception:
        log.warning("Could not notify user %s", target)


@dp.message(Command("revoke"))
async def revoke_command(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return

    parts = message.text.split()

    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Использование: /revoke USER_ID")
        return

    target = int(parts[1])

    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE subscriptions
            SET eternal=FALSE, expires_at=NULL
            WHERE user_id=$1
        """, target)

        await conn.execute("""
            INSERT INTO admin_audit(admin_id,target_id,action)
            VALUES($1,$2,'revoke')
        """, message.from_user.id, target)

    await message.answer(f"✅ Подписка пользователя {target} отозвана.")


@dp.message(Command("users"))
async def users_command(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        return

    async with pool.acquire() as conn:
        count = await conn.fetchval("SELECT COUNT(*) FROM users")

    await message.answer(f"👥 Пользователей: {count}")


# ================= START / LANGUAGE =================

@dp.message(Command("start"))
async def start_command(message: Message):
    await register_user(message.from_user.id)
    lang = await get_language(message.from_user.id)

    await message.answer(
        TEXT[lang]["welcome"],
        reply_markup=keyboard(lang),
    )


@dp.message(Command("language"))
async def language_command(message: Message):
    markup = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang_ru"),
                InlineKeyboardButton(text="🇬🇧 English", callback_data="lang_en"),
                InlineKeyboardButton(text="🇺🇦 Українська", callback_data="lang_uk"),
            ]
        ]
    )
    await message.answer("🌐 Выберите язык:", reply_markup=markup)


@dp.callback_query(F.data.startswith("lang_"))
async def change_language(callback: CallbackQuery):
    lang = callback.data.split("_", 1)[1]

    if lang not in TEXT:
        await callback.answer()
        return

    await register_user(callback.from_user.id)

    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE users SET language=$1 WHERE user_id=$2
        """, lang, callback.from_user.id)

    await callback.message.edit_text("✅ Language updated.")
    await callback.message.answer(
        TEXT[lang]["welcome"],
        reply_markup=keyboard(lang),
    )
    await callback.answer()


# ================= MENU =================

@dp.message(F.text)
async def menu_handler(message: Message):
    lang = await get_language(message.from_user.id)
    text = message.text.strip().lower()

    connect_words = [
        "🔗 подключить", "🔗 connect", "🔗 підключити"
    ]
    how_words = [
        "📖 как это работает", "📖 how it works", "📖 як це працює"
    ]
    subscription_words = [
        "⭐ подписка", "⭐ subscription", "⭐ підписка"
    ]
    language_words = [
        "🌐 язык", "🌐 language", "🌐 мова"
    ]

    if text in connect_words or text in how_words:
        await message.answer(TEXT[lang]["connect"])
        return

    if text in subscription_words:
        await message.answer(
            TEXT[lang]["subscription"].format(price=PRICE_STARS)
        )
        await create_invoice(message)
        return

    if text in language_words:
        await language_command(message)
        return


# ================= BUSINESS CONNECTION =================

@dp.business_connection()
async def business_connection_handler(connection: BusinessConnection):
    try:
        async with pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO business_connections(
                    connection_id,user_id,can_reply,is_enabled,updated_at
                )
                VALUES($1,$2,$3,$4,NOW())
                ON CONFLICT(connection_id)
                DO UPDATE SET
                    user_id=$2,
                    can_reply=$3,
                    is_enabled=$4,
                    updated_at=NOW()
            """,
                connection.id,
                connection.user.id,
                connection.can_reply,
                connection.is_enabled,
            )

        log.info(
            "Business connection updated: user=%s enabled=%s can_reply=%s",
            connection.user.id,
            connection.is_enabled,
            connection.can_reply,
        )

        if connection.is_enabled:
            try:
                await bot.send_message(
                    connection.user.id,
                    "✅ Telegram Business аккаунт подключён.\n"
                    "Бот готов получать доступные ему события.",
                )
            except Exception:
                log.exception("Could not send connection confirmation")

    except Exception:
        log.exception("Business connection handler failed")


# ================= BUSINESS MESSAGE =================

def extract_message_text(message: Message):
    if message.text:
        return message.text

    if message.caption:
        return message.caption

    if message.photo:
        return "📷 Фото"

    if message.video:
        return "🎥 Видео"

    if message.document:
        return f"📎 Документ: {message.document.file_name or 'без имени'}"

    if message.voice:
        return "🎤 Голосовое сообщение"

    if message.audio:
        return "🎵 Аудио"

    if message.sticker:
        return "🙂 Стикер"

    if message.animation:
        return "🎞 GIF"

    if message.location:
        return "📍 Геолокация"

    if message.contact:
        return "👤 Контакт"

    return "📩 Сообщение другого типа"


async def cache_business_message(message: Message):
    connection_id = message.business_connection_id

    if not connection_id:
        return

    text = extract_message_text(message)
    sender_id = message.from_user.id if message.from_user else None

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO message_cache(
                connection_id,chat_id,message_id,sender_id,text
            )
            VALUES($1,$2,$3,$4,$5)
            ON CONFLICT(connection_id,chat_id,message_id)
            DO UPDATE SET
                sender_id=$4,
                text=$5,
                created_at=NOW()
        """,
            connection_id,
            message.chat.id,
            message.message_id,
            sender_id,
            text,
        )


async def get_business_owner(connection_id):
    async with pool.acquire() as conn:
        return await conn.fetchrow("""
            SELECT user_id,can_reply,is_enabled
            FROM business_connections
            WHERE connection_id=$1
        """, connection_id)


async def notify_owner(owner_id, text):
    if not await has_subscription(owner_id):
        log.info("Notification skipped: subscription inactive for %s", owner_id)
        return

    try:
        await bot.send_message(
            owner_id,
            text,
            disable_web_page_preview=True,
        )
        log.info("Notification delivered to owner %s", owner_id)

    except Exception:
        log.exception("Notification delivery failed for owner %s", owner_id)


@dp.business_message()
async def business_message_handler(message: Message):
    try:
        connection_id = message.business_connection_id

        if not connection_id:
            log.warning("Business message without connection ID")
            return

        owner = await get_business_owner(connection_id)

        if not owner:
            log.warning("Unknown business connection: %s", connection_id)
            return

        if not owner["is_enabled"]:
            log.info("Business connection disabled: %s", connection_id)
            return

        await cache_business_message(message)

        sender = message.from_user
        sender_name = (
            sender.full_name if sender else "Неизвестный отправитель"
        )

        sender_id = sender.id if sender else 0

        # Не уведомляем владельца о его собственных сообщениях.
        if sender_id == owner["user_id"]:
            return

        text = extract_message_text(message)

        notification = (
            "📩 <b>Новое сообщение</b>\n\n"
            f"👤 Отправитель: {sender_name}\n"
            f"🆔 ID: <code>{sender_id}</code>\n"
            f"💬 Чат: <code>{message.chat.id}</code>\n"
            f"📝 Сообщение: {text}\n"
            f"🆔 Message ID: <code>{message.message_id}</code>"
        )

        if SIGNATURE:
            notification += f"\n\n{SIGNATURE}"

        await notify_owner(owner["user_id"], notification)

    except Exception:
        log.exception("Business message handler failed")


# ================= EDITED BUSINESS MESSAGE =================

@dp.edited_business_message()
async def edited_business_message_handler(message: Message):
    try:
        connection_id = message.business_connection_id

        if not connection_id:
            return

        owner = await get_business_owner(connection_id)

        if not owner or not owner["is_enabled"]:
            return

        sender_id = message.from_user.id if message.from_user else 0

        await cache_business_message(message)

        if sender_id == owner["user_id"]:
            return

        text = extract_message_text(message)

        notification = (
            "✏️ <b>Сообщение изменено</b>\n\n"
            f"🆔 Чат: <code>{message.chat.id}</code>\n"
            f"🆔 Сообщение: <code>{message.message_id}</code>\n"
            f"📝 Новый текст: {text}"
        )

        await notify_owner(owner["user_id"], notification)

    except Exception:
        log.exception("Edited business message handler failed")


# ================= DELETED BUSINESS MESSAGES =================

@dp.deleted_business_messages()
async def deleted_business_messages_handler(
    event: BusinessMessagesDeleted,
):
    try:
        connection_id = event.business_connection_id
        owner = await get_business_owner(connection_id)

        if not owner or not owner["is_enabled"]:
            return

        if not await has_subscription(owner["user_id"]):
            return

        deleted = []

        async with pool.acquire() as conn:
            for message_id in event.message_ids:
                row = await conn.fetchrow("""
                    SELECT chat_id,text
                    FROM message_cache
                    WHERE connection_id=$1 AND message_id=$2
                """, connection_id, message_id)

                if row:
                    deleted.append(
                        f"🆔 {message_id}: {row['text'] or 'Сообщение'}"
                    )

                await conn.execute("""
                    DELETE FROM message_cache
                    WHERE connection_id=$1 AND message_id=$2
                """, connection_id, message_id)

        if deleted:
            notification = (
                "🗑 <b>Удалены сообщения</b>\n\n"
                + "\n".join(deleted)
            )
        else:
            notification = (
                "🗑 <b>Удалены сообщения</b>\n\n"
                "Telegram сообщил об удалении сообщений, "
                "но их содержимое отсутствует в кэше."
            )

        await notify_owner(owner["user_id"], notification)

    except Exception:
        log.exception("Deleted business messages handler failed")


# ================= REPLY TO CACHED MESSAGE =================

@dp.message(F.reply_to_message)
async def reply_to_cached_message(message: Message):
    try:
        if not message.reply_to_message:
            return

        if message.from_user.id != OWNER_ID:
            return

        replied_id = message.reply_to_message.message_id

        async with pool.acquire() as conn:
            row = await conn.fetchrow("""
                SELECT connection_id,chat_id,message_id
                FROM message_cache
                WHERE message_id=$1
                ORDER BY created_at DESC
                LIMIT 1
            """, replied_id)

        if not row:
            return

        connection_id = row["connection_id"]

        owner = await get_business_owner(connection_id)

        if not owner or not owner["can_reply"]:
            await message.answer(
                "⛔ У бота нет разрешения отвечать через этот Business аккаунт."
            )
            return

        await bot.send_message(
            chat_id=row["chat_id"],
            text=message.text or message.caption or "",
            business_connection_id=connection_id,
        )

        await message.answer("✅ Ответ отправлен.")

    except Exception:
        log.exception("Business reply failed")
        await message.answer("❌ Не удалось отправить ответ.")


# ================= CLEANUP =================

async def cleanup_task():
    while True:
        try:
            async with pool.acquire() as conn:
                await conn.execute("""
                    DELETE FROM message_cache
                    WHERE created_at < NOW() - INTERVAL '90 days'
                """)

            log.info("Expired cache cleanup completed")

        except Exception:
            log.exception("Cleanup task failed")

        await asyncio.sleep(3600)


# ================= STARTUP =================

async def main():
    global bot

    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing")

    start_health_server()
    await init_db()

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    me = await bot.get_me()
    log.info("Bot started: @%s, ID=%s", me.username, me.id)

    await bot.delete_webhook(drop_pending_updates=False)

    asyncio.create_task(cleanup_task())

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
                "deleted_business_messages",
            ],
        )
    finally:
        await bot.session.close()

        if pool:
            await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
