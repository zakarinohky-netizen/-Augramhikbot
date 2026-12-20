import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    FSInputFile,
    Message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8186302179"))

TEMP_DIR = Path(os.getenv("PHOTOS_DIR", "photos"))
TEMP_DIR.mkdir(parents=True, exist_ok=True)

SAVED_DIR = Path(os.getenv("SAVED_PHOTOS_DIR", "saved_photos"))
SAVED_DIR.mkdir(parents=True, exist_ok=True)

SAVED_INDEX = Path(os.getenv("SAVED_INDEX", "saved_photos.json"))

dp = Dispatcher()

# Кэш текстовых сообщений для удаления/редактирования
messages_cache: dict[tuple[int, int], tuple[str, str]] = {}

# pending_photos: message_id сообщения бота с фото -> локальный путь к файлу
pending_photos: dict[int, str] = {}

# Метаданные для pending_photos (чтобы при сохранении записать в индекс)
pending_meta: dict[int, dict] = {}

saved_photos: list[dict] = []


def load_saved() -> None:
    global saved_photos
    if SAVED_INDEX.exists():
        try:
            with SAVED_INDEX.open("r", encoding="utf-8") as f:
                saved_photos = json.load(f)
            logging.info("Загружено сохранённых фото: %s", len(saved_photos))
        except Exception as e:
            logging.error("Ошибка чтения индекса: %s", e)


def save_index() -> None:
    try:
        with SAVED_INDEX.open("w", encoding="utf-8") as f:
            json.dump(saved_photos, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error("Ошибка записи индекса: %s", e)


def format_user(msg: Message) -> str:
    if not msg.from_user:
        return "Неизвестный пользователь"
    name = msg.from_user.full_name
    username = f"@{msg.from_user.username}" if msg.from_user.username else "без username"
    return f"{name} ({username}) [{msg.from_user.id}]"


async def notify_admin(bot: Bot, text: str, photo_path: Path | None = None) -> int | None:
    """Отправляет админу текст и при наличии фото. Возвращает message_id фото."""
    try:
        await bot.send_message(ADMIN_ID, text)
        if photo_path and photo_path.exists():
            sent = await bot.send_document(
                ADMIN_ID,
                FSInputFile(photo_path),
                caption="↩️ Ответьте (Reply) на это фото любым сообщением — оно сохранится.",
            )
            return sent.message_id
    except Exception as e:
        logging.error("Не удалось отправить уведомление: %s", e)
    return None


@dp.message(CommandStart())
async def handle_start(message: Message) -> None:
    await message.answer(
        "Бот запущен.\n"
        "• Удалённые и изменённые сообщения приходят автоматически.\n"
        "• Фото (включая одноразовые) приходят сюда временно.\n"
        "• Ответьте (Reply) на фото — оно сохранится навсегда."
    )


@dp.message(Command("saved"))
async def handle_saved(message: Message) -> None:
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return
    if not saved_photos:
        await message.answer("Сохранённых фото пока нет.")
        return
    await message.answer(f"Сохранено фото: {len(saved_photos)}. Последние 10:")
    for item in saved_photos[-10:]:
        p = Path(item["path"])
        if p.exists():
            await message.answer_document(
                FSInputFile(p),
                caption=(
                    f"msg_id={item.get('msg_id')} | чат={item.get('chat_id')}\n"
                    f"от: {item.get('user')}\n"
                    f"подпись: {item.get('caption')}\n"
                    f"сохранено: {item.get('saved_at')}"
                ),
            )


@dp.business_connection()
async def on_business_connection(connection: BusinessConnection) -> None:
    logging.info(
        "BUSINESS CONNECTION: id=%s | is_enabled=%s",
        connection.id,
        connection.is_enabled,
    )


# ---------- ЛОВИМ ВСЁ ИЗ БИЗНЕС-ЧАТА ----------

@dp.business_message()
async def on_any_business_message(message: Message, bot: Bot) -> None:
    logging.info(
        "RAW business_message: chat=%s msg_id=%s content_type=%s has_spoiler=%s",
        message.chat.id,
        message.message_id,
        message.content_type,
        getattr(message, "has_media_spoiler", None),
    )

    # 1. Текст
    if message.text:
        user_info = format_user(message)
        key = (message.chat.id, message.message_id)
        messages_cache[key] = (message.text, user_info)
        if len(messages_cache) > 5000:
            oldest = next(iter(messages_cache))
            messages_cache.pop(oldest, None)
        return

    # 2. Фото / view-once
    photo_obj = None
    if message.photo:
        photo_obj = message.photo[-1]
    elif (
        getattr(message, "document", None)
        and getattr(message.document, "mime_type", None)
        and message.document.mime_type.startswith("image/")
    ):
        photo_obj = message.document

    if photo_obj:
        user_info = format_user(message)
        file_id = photo_obj.file_id
        file_unique = photo_obj.file_unique_id
        caption = message.caption or "(без подписи)"
        view_once = bool(getattr(message, "has_media_spoiler", False))

        ext = ".jpg"
        if getattr(photo_obj, "mime_type", None) == "image/png":
            ext = ".png"

        filename = f"{message.chat.id}_{message.message_id}_{file_unique}{ext}"
        path = TEMP_DIR / filename
        saved = False
        try:
            file = await bot.get_file(file_id)
            await bot.download_file(file.file_path, destination=path)
            saved = True
            logging.info("Фото скачано: %s (view_once=%s)", path, view_once)
        except Exception as e:
            logging.error("Ошибка скачивания фото %s: %s", file_id, e)

        key = (message.chat.id, message.message_id)
        messages_cache[key] = (
            f"[ФОТО{' (одноразовое)' if view_once else ''}] {message.caption or ''}".strip(),
            user_info,
        )

        if saved:
            sent_id = await notify_admin(
                bot,
                f"📷 Получено {'одноразовое ' if view_once else ''}фото\n"
                f"Чат: {message.chat.id}\n"
                f"От: {user_info}\n"
                f"msg_id: {message.message_id}\n"
                f"Подпись: {caption}\n"
                f"↩️ Ответьте (Reply) на фото, чтобы сохранить.",
                photo_path=path,
            )
            if sent_id:
                pending_photos[sent_id] = str(path)
                pending_meta[sent_id] = {
                    "chat_id": message.chat.id,
                    "msg_id": message.message_id,
                    "user": user_info,
                    "caption": caption,
                }
        return

    logging.info("Другое business_message: %s", message)


# ---------- ОТВЕТ НА ФОТО = СОХРАНИТЬ ----------

@dp.message(F.reply_to_message)
async def handle_reply(message: Message, bot: Bot) -> None:
    # Только от админа
    if not message.from_user or message.from_user.id != ADMIN_ID:
        return

    reply_id = message.reply_to_message.message_id
    temp_path_str = pending_photos.pop(reply_id, None)
    meta = pending_meta.pop(reply_id, {})

    if not temp_path_str:
        await message.answer("На это сообщение нет временного фото для сохранения.")
        return

    temp_path = Path(temp_path_str)
    if not temp_path.exists():
        await message.answer("Файл временного фото уже недоступен.")
        return

    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    dest = SAVED_DIR / f"saved_{timestamp}_{temp_path.name}"
    try:
        temp_path.rename(dest)
    except Exception as e:
        logging.error("Ошибка перемещения: %s", e)
        await message.answer(f"Не удалось сохранить: {e}")
        return

    saved_photos.append(
        {
            "path": str(dest),
            "chat_id": meta.get("chat_id"),
            "msg_id": meta.get("msg_id"),
            "user": meta.get("user", "сохранено вручную"),
            "caption": meta.get("caption", ""),
            "saved_at": timestamp,
            "reply_text": message.text or "",
        }
    )
    save_index()
    await message.answer(f"✅ Фото сохранено навсегда: {dest.name}")


# ---------- РЕДАКТИРОВАНИЕ ----------

@dp.edited_message(F.text)
@dp.edited_business_message(F.text)
async def on_edited_text(message: Message, bot: Bot) -> None:
    user_info = format_user(message)
    key = (message.chat.id, message.message_id)
    old = messages_cache.get(key)
    old_text = old[0] if old else "(не было в кэше)"
    messages_cache[key] = (message.text or "", user_info)

    await notify_admin(
        bot,
        f"✏️ Сообщение отредактировано\n"
        f"Чат: {message.chat.id}\n"
        f"От: {user_info}\n"
        f"msg_id: {message.message_id}\n"
        f"Было: {old_text}\n"
        f"Стало: {message.text}",
    )


# ---------- УДАЛЕНИЕ ----------

@dp.deleted_business_messages()
async def on_deleted_business_messages(
    business_deleted: BusinessMessagesDeleted,
    bot: Bot,
) -> None:
    lines = [f"🗑 Удалено сообщение в чате {business_deleted.chat.id}:"]
    for msg_id in business_deleted.message_ids:
        cached = messages_cache.pop((business_deleted.chat.id, msg_id), None)
        if cached:
            lines.append(f"• {cached[1]} | msg_id={msg_id}\n  {cached[0]}")
        else:
            lines.append(f"• msg_id={msg_id} (не было в кэше)")
    await notify_admin(bot, "\n".join(lines))


async def main() -> None:
    if not TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    load_saved()
    bot = Bot(token=TOKEN)
    logging.info("Запуск polling... ADMIN_ID=%s", ADMIN_ID)

    allowed_updates = [
        "message",
        "edited_message",
        "business_connection",
        "business_message",
        "edited_business_message",
        "deleted_business_messages",
    ]
    await dp.start_polling(bot, allowed_updates=allowed_updates)


if __name__ == "__main__":
    asyncio.run(main())
