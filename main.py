import asyncio
import html
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
STORAGE_FILE = DATA_DIR / "business_cache.json"
CONNECTIONS_FILE = DATA_DIR / "business_connections.json"


def load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default.copy()
    try:
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else default.copy()
    except Exception as e:
        logger.warning(f"Не удалось прочитать {path}: {e}")
        return default.copy()


def save_json(path: Path, data: dict) -> None:
    tmp_path = path.with_suffix(".tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        tmp_path.replace(path)
    except Exception as e:
        logger.error(f"Не удалось сохранить {path}: {e}")


# Хранилище бизнес-подключений: business_connection_id -> {"user_id": int, "can_reply": bool}
connections: dict[str, dict] = load_json(CONNECTIONS_FILE, {})

# Кеш сообщений: key = f"{business_connection_id}:{chat_id}:{message_id}" -> dict
messages_cache: dict[str, dict] = load_json(STORAGE_FILE, {})

BOT_SIGNATURE = os.getenv("BOT_SIGNATURE", "").strip()
bot_username_cache: str = ""


def make_msg_key(conn_id: str, chat_id: int, message_id: int) -> str:
    return f"{conn_id}:{chat_id}:{message_id}"


def format_user_header(
    sender_id: int | None,
    sender_full_name: str,
    sender_username: str | None,
) -> str:
    safe_name = html.escape(sender_full_name or "Неизвестный")
    if sender_username:
        safe_un = html.escape(sender_username)
        first_link = f'<a href="https://t.me/{safe_un}">@{safe_un}</a>'
        second_part = f" ({first_link})"
    elif sender_id:
        first_link = f'<a href="tg://user?id={sender_id}">{safe_name}</a>'
        second_part = ""
    else:
        first_link = safe_name
        second_part = ""

    id_part = f" [<code>{sender_id}</code>]" if sender_id else ""
    if sender_username:
        return f"{first_link} ({safe_name}){second_part}{id_part}"
    return f"{first_link}{id_part}"


def extract_message_payload(msg: Message) -> dict:
    text = msg.text or msg.caption or ""
    media_type = None
    file_id = None

    if msg.photo:
        media_type = "photo"
        file_id = msg.photo[-1].file_id
        if getattr(msg, "has_media_spoiler", False):
            media_type = "spoiler_photo"
    elif msg.video:
        media_type = "video"
        file_id = msg.video.file_id
    elif msg.voice:
        media_type = "voice"
        file_id = msg.voice.file_id
    elif msg.audio:
        media_type = "audio"
        file_id = msg.audio.file_id
    elif msg.video_note:
        media_type = "video_note"
        file_id = msg.video_note.file_id
    elif msg.document:
        media_type = "document"
        file_id = msg.document.file_id
    elif msg.sticker:
        media_type = "sticker"
        file_id = msg.sticker.file_id
    elif msg.animation:
        media_type = "animation"
        file_id = msg.animation.file_id

    sender_name = "Неизвестный"
    sender_full_name = "Неизвестный"
    sender_username = None
    sender_id = None
    if msg.from_user:
        sender_id = msg.from_user.id
        sender_username = msg.from_user.username
        parts = [msg.from_user.first_name or "", msg.from_user.last_name or ""]
        full = " ".join(p for p in parts if p).strip()
        sender_full_name = full or (f"@{sender_username}" if sender_username else f"ID {sender_id}")
        sender_name = sender_full_name
        if sender_username:
            sender_name = f"{sender_full_name} (@{sender_username})"

    chat_title = "Личный чат"
    if msg.chat:
        if msg.chat.type == "private":
            c_parts = [msg.chat.first_name or "", msg.chat.last_name or ""]
            c_full = " ".join(p for p in c_parts if p).strip()
            chat_title = c_full or (f"@{msg.chat.username}" if msg.chat.username else f"Чат {msg.chat.id}")
        else:
            chat_title = msg.chat.title or f"Чат {msg.chat.id}"

    return {
        "message_id": msg.message_id,
        "chat_id": msg.chat.id if msg.chat else None,
        "chat_title": chat_title,
        "sender_id": sender_id,
        "sender_full_name": sender_full_name,
        "sender_username": sender_username,
        "sender_name": sender_name,
        "text": text,
        "media_type": media_type,
        "file_id": file_id,
        "date": datetime.utcnow().isoformat(),
    }


def get_footer() -> str:
    if BOT_SIGNATURE:
        return f"\n\n{html.escape(BOT_SIGNATURE)}"
    if bot_username_cache:
        return f"\n\n@{html.escape(bot_username_cache)}"
    return ""


async def resolve_owner_id(bot: Bot, conn_id: str) -> int | None:
    """Возвращает user_id владельца бизнес-подключения.
    Если его нет в локальном кеше (например, после перезапуска Railway),
    запрашивает актуальные данные напрямую у Telegram API.
    """
    conn_info = connections.get(conn_id)
    if conn_info and conn_info.get("user_id"):
        return conn_info["user_id"]

    try:
        bc = await bot.get_business_connection(business_connection_id=conn_id)
        if bc and bc.user:
            connections[conn_id] = {
                "user_id": bc.user.id,
                "can_reply": bool(bc.can_reply),
            }
            save_json(CONNECTIONS_FILE, connections)
            logger.info(f"Восстановлено подключение {conn_id} для user_id={bc.user.id}")
            return bc.user.id
    except Exception as e:
        logger.error(f"Не удалось получить business_connection {conn_id}: {e}")

    return None


async def send_to_owner(
    bot: Bot,
    conn_id: str,
    text: str,
    media_type: str | None = None,
    file_id: str | None = None,
) -> None:
    owner_id = await resolve_owner_id(bot, conn_id)
    if not owner_id:
        logger.warning(f"Не найден user_id владельца для подключения {conn_id}, уведомление не отправлено.")
        return

    try:
        if media_type in ("photo", "spoiler_photo") and file_id:
            await bot.send_photo(chat_id=owner_id, photo=file_id, caption=text[:1024] if text else None)
        elif media_type == "video" and file_id:
            await bot.send_video(chat_id=owner_id, video=file_id, caption=text[:1024] if text else None)
        elif media_type == "voice" and file_id:
            await bot.send_voice(chat_id=owner_id, voice=file_id, caption=text[:1024] if text else None)
        elif media_type == "audio" and file_id:
            await bot.send_audio(chat_id=owner_id, audio=file_id, caption=text[:1024] if text else None)
        elif media_type == "video_note" and file_id:
            await bot.send_message(chat_id=owner_id, text=text)
            await bot.send_video_note(chat_id=owner_id, video_note=file_id)
        elif media_type == "document" and file_id:
            await bot.send_document(chat_id=owner_id, document=file_id, caption=text[:1024] if text else None)
        elif media_type == "sticker" and file_id:
            await bot.send_message(chat_id=owner_id, text=text)
            await bot.send_sticker(chat_id=owner_id, sticker=file_id)
        elif media_type == "animation" and file_id:
            await bot.send_animation(chat_id=owner_id, animation=file_id, caption=text[:1024] if text else None)
        else:
            await bot.send_message(chat_id=owner_id, text=text)
    except Exception as e:
        logger.error(f"Не удалось отправить уведомление пользователю {owner_id}: {e}")


dp = Dispatcher()


@dp.message(Command("start"))
async def cmd_start(message: Message) -> None:
    await message.answer(
        "<b>Трекер сообщений запущен!</b>\n\n"
        "Я работаю индивидуально для каждого аккаунта: уведомления об удалённых и изменённых сообщениях "
        "приходят <b>только вам</b> в этот чат.\n\n"
        "<b>Как подключить:</b>\n"
        "1. Откройте в Telegram: <b>Настройки → Telegram Business → Чат-боты</b>.\n"
        "2. Выберите этого бота и укажите нужные чаты.\n"
        "3. После этого удалённые и изменённые сообщения будут приходить сюда автоматически.",
        parse_mode="HTML",
    )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    conn_id = connection.id
    user_id = connection.user.id if connection.user else None
    is_enabled = bool(connection.is_enabled)

    logger.info(f"BusinessConnection {conn_id}: user_id={user_id}, enabled={is_enabled}")

    if user_id is not None:
        if is_enabled:
            connections[conn_id] = {
                "user_id": user_id,
                "can_reply": bool(connection.can_reply),
            }
            save_json(CONNECTIONS_FILE, connections)
        else:
            connections.pop(conn_id, None)
            save_json(CONNECTIONS_FILE, connections)


@dp.business_message()
async def on_business_message(message: Message, bot: Bot) -> None:
    conn_id = message.business_connection_id
    if not conn_id or not message.chat:
        return

    # Сразу убеждаемся, что владелец подключения сохранён
    await resolve_owner_id(bot, conn_id)

    payload = extract_message_payload(message)
    key = make_msg_key(conn_id, message.chat.id, message.message_id)
    messages_cache[key] = payload
    save_json(STORAGE_FILE, messages_cache)


@dp.edited_business_message()
async def on_edited_business_message(message: Message, bot: Bot) -> None:
    conn_id = message.business_connection_id
    if not conn_id or not message.chat:
        return

    owner_id = await resolve_owner_id(bot, conn_id)
    sender_id = message.from_user.id if message.from_user else None

    key = make_msg_key(conn_id, message.chat.id, message.message_id)
    old_data = messages_cache.get(key)
    new_data = extract_message_payload(message)

    messages_cache[key] = new_data
    save_json(STORAGE_FILE, messages_cache)

    # Не отправляем уведомление, если сообщение отредактировал сам владелец аккаунта
    if owner_id is not None and sender_id == owner_id:
        return

    raw_old_text = (old_data or {}).get("text")
    if raw_old_text:
        old_text = html.escape(raw_old_text)
    elif message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
        replied_text = message.reply_to_message.text or message.reply_to_message.caption or ""
        old_text = f"<i>[Ответ на: {html.escape(replied_text)}]</i>"
    else:
        old_text = "<i>[исходный текст не был в кеше до изменения]</i>"

    new_text = html.escape(new_data.get("text") or "[пусто]")

    header = format_user_header(
        sender_id=new_data.get("sender_id"),
        sender_full_name=new_data.get("sender_full_name") or new_data.get("sender_name") or "Неизвестный",
        sender_username=new_data.get("sender_username"),
    )

    report = (
        f"{header} изменил(а) сообщение:\n\n"
        f"Old:\n"
        f"<blockquote>{old_text}</blockquote>\n\n"
        f"New:\n"
        f"<blockquote>{new_text}</blockquote>"
        f"{get_footer()}"
    )
    await send_to_owner(
        bot=bot,
        conn_id=conn_id,
        text=report,
        media_type=new_data.get("media_type"),
        file_id=new_data.get("file_id"),
    )


@dp.deleted_business_messages()
async def on_deleted_business_messages(deleted: BusinessMessagesDeleted, bot: Bot) -> None:
    conn_id = deleted.business_connection_id
    chat_id = deleted.chat.id if deleted.chat else None
    if not conn_id or chat_id is None:
        return

    owner_id = await resolve_owner_id(bot, conn_id)

    chat_title = deleted.chat.title or (
        " ".join(p for p in [deleted.chat.first_name or "", deleted.chat.last_name or ""] if p).strip()
        if deleted.chat.type == "private"
        else f"Чат {chat_id}"
    )

    for msg_id in deleted.message_ids:
        key = make_msg_key(conn_id, chat_id, msg_id)
        cached = messages_cache.pop(key, None)

        if cached:
            text = cached.get("text") or ""
            media_type = cached.get("media_type")
            file_id = cached.get("file_id")
            sender_id = cached.get("sender_id")

            # Не отправляем уведомление, если удалил сам владелец аккаунта
            if owner_id is not None and sender_id == owner_id:
                continue

            header = format_user_header(
                sender_id=sender_id,
                sender_full_name=cached.get("sender_full_name") or cached.get("sender_name") or "Неизвестный",
                sender_username=cached.get("sender_username"),
            )

            body = html.escape(text) if text else (
                f"[Медиа: {html.escape(media_type)}]" if media_type else "[Содержимое недоступно]"
            )
            report = (
                f"{header} удалил(а) сообщение:\n\n"
                f"<blockquote>{body}</blockquote>"
                f"{get_footer()}"
            )
            await send_to_owner(
                bot=bot,
                conn_id=conn_id,
                text=report,
                media_type=media_type,
                file_id=file_id,
            )
        else:
            header = format_user_header(
                sender_id=chat_id if deleted.chat.type == "private" else None,
                sender_full_name=chat_title,
                sender_username=deleted.chat.username if deleted.chat else None,
            )
            report = (
                f"{header} удалил(а) сообщение:\n\n"
                f"<blockquote>ID: {msg_id} (не было найдено в кеше)</blockquote>"
                f"{get_footer()}"
            )
            await send_to_owner(bot=bot, conn_id=conn_id, text=report)

    save_json(STORAGE_FILE, messages_cache)


async def main() -> None:
    global bot_username_cache
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    me = await bot.get_me()
    bot_username_cache = me.username or ""
    logger.info(f"Бот @{bot_username_cache} запущен в режиме polling...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
