import asyncio
import logging
import os
import sqlite3
import time

from pathlib import Path
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (
    Message,
    BusinessConnection,
    BusinessMessagesDeleted,
    ReplyKeyboardMarkup,
    KeyboardButton,
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = 8186302179

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

dp = Dispatcher()
db = sqlite3.connect(DATA_DIR / "subscriptions.db")

db.executescript("""
CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT,
    blocked INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS archive (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    file_id TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS connections (
    connection_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    enabled INTEGER NOT NULL
);
""")

db.commit()


def keyboard(rows):
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t) for t in row]
            for row in rows
        ],
        resize_keyboard=True,
    )


def main_keyboard(user_id):
    rows = [
        ["🔗 Подключить Business"],
        ["📁 Мой архив", "💎 Моя подписка"],
        ["📖 Инструкция", "🆘 Поддержка"],
    ]

    if user_id == ADMIN_ID:
        rows.append(["👑 Админ-панель"])

    return keyboard(rows)


admin_keyboard = keyboard([
    ["✅ Выдать подписку"],
    ["❌ Забрать подписку"],
    ["📋 Активные подписки"],
    ["👥 Пользователи", "📊 Статистика"],
    ["📢 Рассылка"],
    ["🚫 Заблокировать", "🔓 Разблокировать"],
    ["🔙 Назад"],
])

duration_keyboard = keyboard([
    ["1 день", "7 дней"],
    ["30 дней", "90 дней"],
    ["♾ Навсегда", "✏️ Свой срок"],
    ["🔙 Назад"],
])

cancel_keyboard = keyboard([
    ["🔙 Назад"],
])


class AdminState(StatesGroup):
    grant_id = State()
    duration = State()
    custom_days = State()
    revoke_id = State()
    broadcast = State()
    block_id = State()
    unblock_id = State()


def is_admin(message):
    return bool(
        message.from_user
        and message.from_user.id == ADMIN_ID
        and message.chat.type == "private"
    )


def register_user(message):
    user = message.from_user

    if not user:
        return

    db.execute("""
        INSERT INTO users (user_id, name)
        VALUES (?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET name = excluded.name
    """, (user.id, user.full_name))

    db.commit()


def is_blocked(user_id):
    if user_id == ADMIN_ID:
        return False

    row = db.execute(
        "SELECT blocked FROM users WHERE user_id = ?",
        (user_id,),
    ).fetchone()

    return bool(row and row[0])


def get_expiry(user_id):
    row = db.execute(
        "SELECT expires_at FROM subscriptions WHERE user_id = ?",
        (user_id,),
    ).fetchone()

    return row[0] if row else None


def has_subscription(user_id):
    if user_id == ADMIN_ID:
        return True

    expires = get_expiry(user_id)

    return (
        expires is not None
        and (
            expires == -1
            or expires > time.time()
        )
    )


def format_date(timestamp):
    return datetime.fromtimestamp(
        timestamp,
        timezone.utc,
    ).strftime("%d.%m.%Y %H:%M UTC")


def subscription_text(user_id):
    if user_id == ADMIN_ID:
        return "👑 Администратор\n♾ Бессрочный доступ"

    expires = get_expiry(user_id)

    if expires is None:
        return "❌ Подписка отсутствует"

    if expires == -1:
        return "✅ Подписка активна\n♾ Навсегда"

    if expires <= time.time():
        return "❌ Подписка закончилась"

    return (
        "✅ Подписка активна\n"
        f"📅 Действует до: {format_date(expires)}"
    )


def valid_id(text):
    return bool(
        text
        and text.isascii()
        and text.isdigit()
        and len(text) <= 16
        and 0 < int(text) < 2**52
    )


async def check_access(message):
    if not message.from_user:
        return False

    if message.chat.type != "private":
        return False

    user_id = message.from_user.id

    if is_blocked(user_id):
        await message.answer(
            "🚫 Ваш доступ заблокирован."
        )
        return False

    if not has_subscription(user_id):
        await message.answer(
            "🔒 Необходима активная подписка.\n\n"
            f"Ваш Telegram ID: {user_id}"
        )
        return False

    return True


async def send_long(message, text):
    for i in range(0, len(text), 3500):
        await message.answer(text[i:i + 3500])


async def notify_user(bot, user_id, text):
    try:
        await bot.send_message(user_id, text)
    except Exception as e:
        logging.warning(
            "Ошибка уведомления %s: %s",
            user_id,
            e,
        )


# ========== ГЛАВНОЕ МЕНЮ ==========

@dp.message(CommandStart(), F.chat.type == "private")
async def start(message: Message, state: FSMContext):
    await state.clear()

    if not message.from_user:
        return

    register_user(message)
    user_id = message.from_user.id

    if is_blocked(user_id):
        await message.answer("🚫 Вы заблокированы.")
        return

    await message.answer(
        "👁 Добро пожаловать!\n\n"
        "Ваш персональный Telegram-помощник.\n\n"
        f"{subscription_text(user_id)}\n\n"
        f"Ваш ID: {user_id}",
        reply_markup=main_keyboard(user_id),
    )


@dp.message(F.text == "🔙 Назад", F.chat.type == "private")
async def back(message: Message, state: FSMContext):
    await state.clear()

    if not message.from_user:
        return

    if is_blocked(message.from_user.id):
        return

    await message.answer(
        "🏠 Главное меню",
        reply_markup=main_keyboard(
            message.from_user.id
        ),
    )


# ========== АДМИН-ПАНЕЛЬ ==========

@dp.message(Command("admin"))
@dp.message(F.text == "👑 Админ-панель")
async def admin_panel(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        await message.answer("⛔ Доступ запрещён.")
        return

    await state.clear()

    await message.answer(
        "👑 АДМИН-ПАНЕЛЬ\n\n"
        "🟢 Бот работает\n"
        "♾ Бессрочный доступ\n\n"
        "Выберите действие:",
        reply_markup=admin_keyboard,
    )


# ========== ВЫДАЧА ПОДПИСКИ ==========

@dp.message(F.text == "✅ Выдать подписку")
async def grant_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    await state.set_state(AdminState.grant_id)

    await message.answer(
        "Введите Telegram ID пользователя:",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminState.grant_id)
async def grant_id(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    if not valid_id(message.text):
        await message.answer(
            "Введите корректный Telegram ID."
        )
        return

    user_id = int(message.text)

    if has_subscription(user_id):
        await state.clear()

        await message.answer(
            "⚠️ У пользователя уже есть подписка.\n"
            "Ничего не изменено.\n\n"
            f"{subscription_text(user_id)}",
            reply_markup=admin_keyboard,
        )
        return

    await state.update_data(user_id=user_id)
    await state.set_state(AdminState.duration)

    await message.answer(
        "Выберите срок подписки:",
        reply_markup=duration_keyboard,
    )


async def finish_grant(
    message,
    state,
    bot,
    days,
):
    if not is_admin(message):
        return

    data = await state.get_data()
    user_id = data.get("user_id")

    if not user_id:
        await state.clear()

        await message.answer(
            "Начните выдачу подписки заново.",
            reply_markup=admin_keyboard,
        )
        return

    if has_subscription(user_id):
        await state.clear()

        await message.answer(
            "Подписка уже активна.",
            reply_markup=admin_keyboard,
        )
        return

    expires = (
        -1 if days == -1
        else int(time.time()) + days * 86400
    )

    db.execute("""
        INSERT INTO subscriptions (user_id, expires_at)
        VALUES (?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET expires_at = excluded.expires_at
    """, (user_id, expires))

    db.commit()
    await state.clear()

    await message.answer(
        "✅ Подписка выдана!\n\n"
        f"👤 ID: {user_id}\n"
        f"{subscription_text(user_id)}",
        reply_markup=admin_keyboard,
    )

    await notify_user(
        bot,
        user_id,
        "🎉 Вам выдана подписка!\n\n"
        + subscription_text(user_id),
    )


@dp.message(AdminState.duration)
async def duration(
    message: Message,
    state: FSMContext,
    bot: Bot,
):
    if not is_admin(message):
        return

    durations = {
        "1 день": 1,
        "7 дней": 7,
        "30 дней": 30,
        "90 дней": 90,
        "♾ Навсегда": -1,
    }

    if message.text == "✏️ Свой срок":
        await state.set_state(
            AdminState.custom_days
        )

        await message.answer(
            "Введите количество дней:",
            reply_markup=cancel_keyboard,
        )
        return

    if message.text not in durations:
        await message.answer(
            "Выберите срок кнопкой."
        )
        return

    await finish_grant(
        message,
        state,
        bot,
        durations[message.text],
    )


@dp.message(AdminState.custom_days)
async def custom_days(
    message: Message,
    state: FSMContext,
    bot: Bot,
):
    if not is_admin(message):
        return

    text = message.text or ""

    if (
        not text.isascii()
        or not text.isdigit()
        or len(text) > 5
        or not 1 <= int(text) <= 36500
    ):
        await message.answer(
            "Введите от 1 до 36500 дней."
        )
        return

    await finish_grant(
        message,
        state,
        bot,
        int(text),
    )


# ========== ОТЗЫВ ПОДПИСКИ ==========

@dp.message(F.text == "❌ Забрать подписку")
async def revoke_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    await state.set_state(AdminState.revoke_id)

    await message.answer(
        "Введите ID пользователя:",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminState.revoke_id)
async def revoke(
    message: Message,
    state: FSMContext,
    bot: Bot,
):
    if not is_admin(message):
        return

    if not valid_id(message.text):
        await message.answer("Некорректный ID.")
        return

    user_id = int(message.text)

    if user_id == ADMIN_ID:
        await message.answer(
            "Нельзя отключить администратора."
        )
        return

    result = db.execute(
        "DELETE FROM subscriptions WHERE user_id = ?",
        (user_id,),
    )

    db.commit()
    await state.clear()

    if result.rowcount == 0:
        await message.answer(
            "У пользователя нет подписки.",
            reply_markup=admin_keyboard,
        )
        return

    await message.answer(
        f"✅ Подписка {user_id} отключена.",
        reply_markup=admin_keyboard,
    )

    await notify_user(
        bot,
        user_id,
        "❌ Ваша подписка отключена.",
    )


# ========== СПИСОК ПОДПИСОК ==========

@dp.message(F.text == "📋 Активные подписки")
async def subscriptions(message: Message):
    if not is_admin(message):
        return

    rows = db.execute("""
        SELECT user_id, expires_at
        FROM subscriptions
        WHERE expires_at = -1 OR expires_at > ?
        ORDER BY user_id
    """, (int(time.time()),)).fetchall()

    text = "📋 АКТИВНЫЕ ПОДПИСКИ\n\n"

    for user_id, expires in rows:
        date = (
            "Навсегда"
            if expires == -1
            else format_date(expires)
        )

        text += (
            f"👤 ID: {user_id}\n"
            f"💎 До: {date}\n\n"
        )

    if not rows:
        text += "Подписок пока нет."

    await send_long(message, text)


# ========== ПОЛЬЗОВАТЕЛИ ==========

@dp.message(F.text == "👥 Пользователи")
async def users(message: Message):
    if not is_admin(message):
        return

    rows = db.execute(
        "SELECT user_id, name, blocked FROM users"
    ).fetchall()

    text = f"👥 Всего пользователей: {len(rows)}\n\n"

    for user_id, name, blocked in rows:
        if blocked:
            status = "🚫 Заблокирован"
        elif has_subscription(user_id):
            status = "💎 Активен"
        else:
            status = "❌ Без подписки"

        text += (
            f"{name}\n"
            f"ID: {user_id}\n"
            f"{status}\n\n"
        )

    await send_long(message, text)


# ========== СТАТИСТИКА ==========

@dp.message(F.text == "📊 Статистика")
async def statistics(message: Message):
    if not is_admin(message):
        return

    users_count = db.execute(
        "SELECT COUNT(*) FROM users"
    ).fetchone()[0]

    subs_count = db.execute("""
        SELECT COUNT(*) FROM subscriptions
        WHERE expires_at = -1 OR expires_at > ?
    """, (int(time.time()),)).fetchone()[0]

    files_count = db.execute(
        "SELECT COUNT(*) FROM archive"
    ).fetchone()[0]

    connections_count = db.execute("""
        SELECT COUNT(*) FROM connections
        WHERE enabled = 1
    """).fetchone()[0]

    await message.answer(
        "📊 СТАТИСТИКА\n\n"
        f"👥 Пользователей: {users_count}\n"
        f"💎 Подписок: {subs_count}\n"
        f"📁 Файлов: {files_count}\n"
        f"🔗 Business: {connections_count}"
    )


# ========== БЛОКИРОВКА ==========

@dp.message(F.text == "🚫 Заблокировать")
async def block_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    await state.set_state(AdminState.block_id)

    await message.answer(
        "Введите ID для блокировки:",
        reply_markup=cancel_keyboard,
    )


@dp.message(F.text == "🔓 Разблокировать")
async def unblock_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    await state.set_state(AdminState.unblock_id)

    await message.answer(
        "Введите ID для разблокировки:",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminState.block_id)
@dp.message(AdminState.unblock_id)
async def change_block(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    if not valid_id(message.text):
        await message.answer("Некорректный ID.")
        return

    user_id = int(message.text)

    if user_id == ADMIN_ID:
        await message.answer(
            "Это ID администратора."
        )
        return

    current = await state.get_state()

    blocked = int(
        current == AdminState.block_id.state
    )

    db.execute("""
        INSERT INTO users (user_id, name, blocked)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id)
        DO UPDATE SET blocked = excluded.blocked
    """, (
        user_id,
        "Пользователь",
        blocked,
    ))

    db.commit()
    await state.clear()

    await message.answer(
        "✅ Статус пользователя изменён.",
        reply_markup=admin_keyboard,
    )


# ========== РАССЫЛКА ==========

@dp.message(F.text == "📢 Рассылка")
async def broadcast_start(
    message: Message,
    state: FSMContext,
):
    if not is_admin(message):
        return

    await state.set_state(AdminState.broadcast)

    await message.answer(
        "Введите текст рассылки:",
        reply_markup=cancel_keyboard,
    )


@dp.message(AdminState.broadcast)
async def broadcast(
    message: Message,
    state: FSMContext,
    bot: Bot,
):
    if not is_admin(message):
        return

    if not message.text:
        await message.answer("Отправьте текст.")
        return

    rows = db.execute("""
        SELECT user_id FROM users
        WHERE blocked = 0 AND user_id != ?
    """, (ADMIN_ID,)).fetchall()

    await state.clear()

    sent = 0
    failed = 0

    for (user_id,) in rows:
        try:
            await bot.send_message(
                user_id,
                message.text,
            )
            sent += 1

        except Exception:
            failed += 1

        await asyncio.sleep(0.1)

    await message.answer(
        "📢 Рассылка завершена\n\n"
        f"Доставлено: {sent}\n"
        f"Ошибок: {failed}",
        reply_markup=admin_keyboard,
    )


# ========== МОЯ ПОДПИСКА ==========

@dp.message(Command("subscription"))
@dp.message(F.text == "💎 Моя подписка")
async def my_subscription(message: Message):
    if not message.from_user:
        return

    if message.chat.type != "private":
        return

    user_id = message.from_user.id

    await message.answer(
        "💎 ВАША ПОДПИСКА\n\n"
        f"Ваш ID: {user_id}\n"
        f"{subscription_text(user_id)}"
    )


# ========== TELEGRAM BUSINESS ==========

@dp.business_connection()
async def business_connection(
    connection: BusinessConnection,
    bot: Bot,
):
    user_id = connection.user.id

    db.execute("""
        INSERT INTO connections
        (connection_id, user_id, enabled)
        VALUES (?, ?, ?)
        ON CONFLICT(connection_id)
        DO UPDATE SET
            user_id = excluded.user_id,
            enabled = excluded.enabled
    """, (
        connection.id,
        user_id,
        int(connection.is_enabled),
    ))

    db.commit()

    if connection.is_enabled:
        await notify_user(
            bot,
            user_id,
            "✅ Telegram Business подключён!\n\n"
            "Уведомления о событиях редактирования "
            "и удаления сообщений доступны "
            "при активной подписке.",
        )
    else:
        await notify_user(
            bot,
            user_id,
            "❌ Telegram Business отключён.",
        )


async def get_connection_owner(
    connection_id,
    bot: Bot,
):
    if not connection_id:
        return None

    try:
        connection = await bot.get_business_connection(
            business_connection_id=connection_id
        )

        if not connection.is_enabled:
            return None

        user_id = connection.user.id

    except Exception as e:
        logging.warning(
            "Ошибка проверки Business: %s", e
        )
        return None

    if is_blocked(user_id):
        return None

    if not has_subscription(user_id):
        return None

    return user_id


@dp.message(F.text == "🔗 Подключить Business")
async def connect_business(
    message: Message,
    bot: Bot,
):
    if not await check_access(message):
        return

    me = await bot.get_me()

    row = db.execute("""
        SELECT COUNT(*) FROM connections
        WHERE user_id = ? AND enabled = 1
    """, (message.from_user.id,)).fetchone()

    status = (
        "✅ Подключено"
        if row[0] > 0
        else "❌ Не подключено"
    )

    await message.answer(
        "🔗 TELEGRAM BUSINESS\n\n"
        f"Статус: {status}\n\n"
        "1. Откройте настройки Telegram.\n"
        "2. Выберите Telegram Business.\n"
        "3. Откройте раздел чат-ботов.\n"
        f"4. Добавьте @{me.username}.\n"
        "5. Выберите разрешённые чаты.\n\n"
        "После подключения бот сможет "
        "уведомлять о событиях изменения "
        "и удаления сообщений."
    )


# ========== ИЗМЕНЁННЫЕ СООБЩЕНИЯ ==========

@dp.edited_business_message()
async def business_edited(
    message: Message,
    bot: Bot,
):
    user_id = await get_connection_owner(
        message.business_connection_id,
        bot,
    )

    if not user_id:
        return

    if message.has_protected_content:
        return

    await notify_user(
        bot,
        user_id,
        "✏️ СООБЩЕНИЕ ИЗМЕНЕНО\n\n"
        "В подключённом Business-чате "
        "было изменено сообщение.\n\n"
        f"ID сообщения: {message.message_id}",
    )


# ========== УДАЛЁННЫЕ СООБЩЕНИЯ ==========

@dp.deleted_business_messages()
async def business_deleted(
    event: BusinessMessagesDeleted,
    bot: Bot,
):
    user_id = await get_connection_owner(
        event.business_connection_id,
        bot,
    )

    if not user_id:
        return

    await notify_user(
        bot,
        user_id,
        "🗑 СООБЩЕНИЯ УДАЛЕНЫ\n\n"
        "В подключённом Business-чате "
        "произошло удаление сообщений.\n\n"
        f"Количество: {len(event.message_ids)}",
    )


# ========== МЕДИАФАЙЛЫ ==========

def get_media(message):
    if message.has_protected_content:
        return None

    if message.photo:
        return "photo", message.photo[-1].file_id

    if message.video:
        return "video", message.video.file_id

    if message.video_note:
        return "video_note", message.video_note.file_id

    if message.voice:
        return "voice", message.voice.file_id

    if message.audio:
        return "audio", message.audio.file_id

    if message.document:
        return "document", message.document.file_id

    if message.animation:
        return "animation", message.animation.file_id

    return None


def archive_media(user_id, kind, file_id):
    db.execute("""
        INSERT INTO archive
        (user_id, kind, file_id, created_at)
        VALUES (?, ?, ?, ?)
    """, (
        user_id,
        kind,
        file_id,
        int(time.time()),
    ))

    db.commit()


async def send_media(
    bot,
    user_id,
    kind,
    file_id,
):
    methods = {
        "photo": bot.send_photo,
        "video": bot.send_video,
        "video_note": bot.send_video_note,
        "voice": bot.send_voice,
        "audio": bot.send_audio,
        "document": bot.send_document,
        "animation": bot.send_animation,
    }

    method = methods.get(kind)

    if method:
        await method(user_id, file_id)


@dp.message(
    F.photo | F.video | F.video_note |
    F.voice | F.audio | F.document |
    F.animation
)
async def save_media(message: Message):
    if not await check_access(message):
        return

    media = get_media(message)

    if not media:
        await message.answer(
            "Файл недоступен для сохранения."
        )
        return

    kind, file_id = media

    archive_media(
        message.from_user.id,
        kind,
        file_id,
    )

    await message.answer(
        "✅ Файл сохранён в ваш личный архив."
    )


# ========== ЛИЧНЫЙ АРХИВ ==========

@dp.message(F.text == "📁 Мой архив")
async def archive(
    message: Message,
    bot: Bot,
):
    if not await check_access(message):
        return

    user_id = message.from_user.id

    rows = db.execute("""
        SELECT kind, file_id FROM archive
        WHERE user_id = ?
        ORDER BY id DESC
        LIMIT 20
    """, (user_id,)).fetchall()

    if not rows:
        await message.answer(
            "📁 Ваш архив пока пуст."
        )
        return

    await message.answer(
        f"📁 Последние файлы: {len(rows)}"
    )

    for kind, file_id in rows:
        if (
            is_blocked(user_id)
            or not has_subscription(user_id)
        ):
            break

        try:
            await send_media(
                bot,
                user_id,
                kind,
                file_id,
            )

        except Exception as e:
            logging.warning(
                "Файл недоступен: %s", e
            )

        await asyncio.sleep(0.15)


@dp.message(Command("clear_archive"))
async def clear_archive(message: Message):
    if not message.from_user:
        return

    if message.chat.type != "private":
        return

    db.execute(
        "DELETE FROM archive WHERE user_id = ?",
        (message.from_user.id,),
    )

    db.commit()

    await message.answer(
        "🗑 Ваш личный архив очищен."
    )


# ========== ИНСТРУКЦИЯ ==========

@dp.message(F.text == "📖 Инструкция")
async def instruction(message: Message):
    if message.chat.type != "private":
        return

    await message.answer(
        "📖 ИНСТРУКЦИЯ\n\n"
        "1. Запустите бота.\n"
        "2. Получите подписку.\n"
        "3. Подключите Telegram Business.\n"
        "4. Получайте уведомления о событиях "
        "изменения и удаления сообщений.\n"
        "5. Отправляйте обычные медиафайлы "
        "боту для сохранения в архив.\n\n"
        "Проверка подписки: /subscription\n"
        "Очистка архива: /clear_archive\n\n"
        "Защищённые одноразовые фотографии "
        "и видео не сохраняются."
    )


# ========== ПОДДЕРЖКА ==========

@dp.message(F.text == "🆘 Поддержка")
async def support(message: Message):
    if not message.from_user:
        return

    if message.chat.type != "private":
        return

    await message.answer(
        "🆘 ПОДДЕРЖКА\n\n"
        "Для получения подписки обратитесь "
        "к администратору.\n\n"
        f"Ваш ID: {message.from_user.id}"
    )


@dp.message(F.chat.type == "private")
async def unknown(message: Message):
    if not await check_access(message):
        return

    await message.answer(
        "Выберите действие в главном меню "
        "или отправьте медиафайл."
    )


# ========== ЗАПУСК БОТА ==========

async def main():
    if not TOKEN:
        raise RuntimeError(
            "Не указана переменная BOT_TOKEN"
        )

    bot = Bot(token=TOKEN)

    try:
        await bot.delete_webhook(
            drop_pending_updates=False
        )

        me = await bot.get_me()

        logging.info(
            "Бот @%s успешно запущен",
            me.username,
        )

        logging.info(
            "Администратор: %s",
            ADMIN_ID,
        )

        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
        )

    finally:
        await bot.session.close()
        db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        logging.info("Бот остановлен")
