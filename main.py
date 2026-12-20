import asyncio
import html
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

SUBSCRIPTION_PRICE_STARS = 100
SUBSCRIPTION_DAYS = 30

FREE_ACCESS_IDS: set[int] = {
    1038937784,
    1066820630,
    6213752603,
    6716759681,
    5511395813,
    5201024953,
    1778302202,
    989052973,
    1833186816,
    7486824287,
    8186302179,
}

DATA_DIR = Path(os.getenv("DATA_DIR", "./data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_DIR = DATA_DIR / "media"
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

STORAGE_FILE = DATA_DIR / "business_cache.json"
CONNECTIONS_FILE = DATA_DIR / "business_connections.json"
LANGUAGES_FILE = DATA_DIR / "user_languages.json"
SUBSCRIPTIONS_FILE = DATA_DIR / "subscriptions.json"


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


connections: dict[str, dict] = load_json(CONNECTIONS_FILE, {})
messages_cache: dict[str, dict] = load_json(STORAGE_FILE, {})
notified_timed: dict[str, bool] = {}
user_languages: dict[str, str] = load_json(LANGUAGES_FILE, {})
subscriptions: dict[str, str] = load_json(SUBSCRIPTIONS_FILE, {})


def is_subscribed(user_id: int) -> bool:
    if user_id in FREE_ACCESS_IDS:
        return True
    exp = subscriptions.get(str(user_id))
    if not exp:
        return False
    try:
        return datetime.fromisoformat(exp) > datetime.now(timezone.utc)
    except Exception:
        return False


def grant_subscription(user_id: int, days: int = SUBSCRIPTION_DAYS) -> None:
    until = datetime.now(timezone.utc) + timedelta(days=days)
    subscriptions[str(user_id)] = until.isoformat()
    save_json(SUBSCRIPTIONS_FILE, subscriptions)


SUPPORTED_LANGUAGES = ("ru", "en", "uk")

LOCALIZATION: dict[str, dict[str, object]] = {
    "ru": {
        "lang_name": "🇷🇺 Русский",
        "btn_connect": "🟢 Подключить",
        "btn_how_it_works": "🤓 Как работает бот?",
        "btn_language": "🌐 Язык",
        "btn_subscribe": "⭐ Подписка",
        "input_placeholder": "Сообщение",
        "welcome": (
            "<b>Добро пожаловать!</b>\n"
            "🕵️‍♂️ <b>Этот бот создан, чтобы помогать вам в переписке.</b>\n\n"
            "<i>Возможности бота:</i>\n"
            "• Моментально пришлёт уведомление, если ваш собеседник изменит или удалит сообщение 🔔\n"
            "• Скачает одноразовое (с таймером) фото или видео, которое пришлёт ваш собеседник 🕵️\n\n"
            "❓ <b>Подключить бот:</b>\n"
            "<blockquote>1. Нажмите кнопку \"🟢 Подключить\"\n"
            "2. Выберите \"Автоматизация чатов\" и напишите в поле для ввода: @{bot_username}</blockquote>"
        ),
        "connect": (
            "<b>Трекер сообщений запущен!</b>\n\n"
            "Я работаю индивидуально для каждого аккаунта: уведомления об удалённых и изменённых сообщениях "
            "приходят <b>только вам</b> в этот чат.\n\n"
            "<b>Как подключить:</b>\n"
            "1. Откройте в Telegram: <b>Настройки → Telegram Business → Чат-боты</b> "
            "(или <b>Автоматизация чатов</b>).\n"
            "2. Выберите <code>@{bot_username}</code> и укажите нужные чаты.\n"
            "3. После этого удалённые и изменённые сообщения будут приходить сюда автоматически."
        ),
        "how_it_works": (
            "<b>Демонстрация работы бота</b>\n\n"
            "<b>Видео 1:</b> Скачивание медиа с таймером\n"
            "<b>Видео 2:</b> Уведомление об изменении сообщения собеседником\n"
            "<b>Видео 3:</b> Уведомление об удалении сообщения собеседником\n\n"
            "<b>Бот работает даже когда вы оффлайн!</b>"
        ),
        "preview": (
            "<b>Пример уведомлений бота</b>\n\n"
            "• При изменении сообщения собеседником бот покажет версии <b>Old</b> и <b>New</b>\n"
            "• При удалении сообщения бот пришлёт сохранённый текст или медиа из кеша\n"
            "• Задайте <code>PREVIEW_PHOTO_URL</code> в Railway Variables, чтобы прикладывать картинку сюда"
        ),
        "subscribe_info": (
            "<b>⭐ Подписка на бота</b>\n\n"
            "Стоимость: <b>{price} Telegram Stars</b> на <b>{days} дней</b>.\n\n"
            "Нажмите /subscribe, чтобы оплатить."
        ),
        "subscribe_paid": "✅ Подписка активна до {until}",
        "choose_lang": "🌐 <b>Выберите язык интерфейса:</b>\nChoose interface language:\nОберіть мову інтерфейсу:",
        "lang_changed": "✅ Язык изменён на",
        "media_types": {
            "photo": "фото",
            "spoiler_photo": "фото со спойлером",
            "video": "видео",
            "voice": "голосовое сообщение",
            "audio": "аудио",
            "video_note": "видеосообщение",
            "document": "документ",
            "sticker": "стикер",
            "animation": "GIF",
        },
        "unknown_sender": "Неизвестный",
        "private_chat": "Личный чат",
        "chat_prefix": "Чат",
        "edited_action": "изменил(а) сообщение:",
        "deleted_action": "удалил(а) сообщение:",
        "sent_at": "Отправлено",
        "edited_at": "Изменено",
        "deleted_at": "Удалено",
        "timed_media_badge": "⏱ <b>Одноразовое / с таймером</b>",
        "old_not_cached": "<i>[исходный текст не был в кеше до изменения]</i>",
        "reply_prefix": "Ответ на",
        "empty_text": "[пусто]",
        "media_placeholder": "[Медиа: {media_type}]",
        "content_unavailable": "[Содержимое недоступно]",
        "deleted_not_cached": "ID: {msg_id} (не было найдено в кеше)",
    },
    "en": {
        "lang_name": "🇬🇧 English",
        "btn_connect": "🟢 Connect",
        "btn_how_it_works": "🤓 How does it work?",
        "btn_language": "🌐 Language",
        "btn_subscribe": "⭐ Subscription",
        "input_placeholder": "Message",
        "welcome": (
            "<b>Welcome!</b>\n"
            "🕵️‍♂️ <b>This bot is designed to help you in your chats.</b>\n\n"
            "<i>Bot features:</i>\n"
            "• Instantly sends a notification if your chat partner edits or deletes a message 🔔\n"
            "• Saves view-once (self-destruct timer) photos or videos sent by your chat partner 🕵️\n\n"
            "❓ <b>Connect the bot:</b>\n"
            "<blockquote>1. Tap \"🟢 Connect\"\n"
            "2. Choose \"Chat Automation\" and enter: @{bot_username}</blockquote>"
        ),
        "connect": (
            "<b>Message tracker is active!</b>\n\n"
            "I work individually for each account: notifications about deleted and edited messages "
            "are sent <b>only to you</b> in this chat.\n\n"
            "<b>How to connect:</b>\n"
            "1. Open Telegram: <b>Settings → Telegram Business → Chatbots</b> "
            "(or <b>Chat Automation</b>).\n"
            "2. Select <code>@{bot_username}</code> and choose the desired chats.\n"
            "3. After that, deleted and edited messages will arrive here automatically."
        ),
        "how_it_works": (
            "<b>Bot Demonstration</b>\n\n"
            "<b>Video 1:</b> Saving self-destruct timer media\n"
            "<b>Video 2:</b> Notification when a partner edits a message\n"
            "<b>Video 3:</b> Notification when a partner deletes a message\n\n"
            "<b>The bot works even when you are offline!</b>"
        ),
        "preview": (
            "<b>Bot Notification Preview</b>\n\n"
            "• When a partner edits a message, the bot shows <b>Old</b> and <b>New</b> versions\n"
            "• When a message is deleted, the bot sends cached text or media\n"
            "• Set <code>PREVIEW_PHOTO_URL</code> in Railway Variables to attach an image here"
        ),
        "subscribe_info": (
            "<b>⭐ Bot Subscription</b>\n\n"
            "Price: <b>{price} Telegram Stars</b> for <b>{days} days</b>.\n\n"
            "Send /subscribe to pay."
        ),
        "subscribe_paid": "✅ Subscription active until {until}",
        "choose_lang": "🌐 <b>Choose interface language:</b>\nВыберите язык интерфейса:\nОберіть мову інтерфейсу:",
        "lang_changed": "✅ Language changed to",
        "media_types": {
            "photo": "photo",
            "spoiler_photo": "spoiler photo",
            "video": "video",
            "voice": "voice message",
            "audio": "audio",
            "video_note": "video note",
            "document": "document",
            "sticker": "sticker",
            "animation": "GIF",
        },
        "unknown_sender": "Unknown",
        "private_chat": "Private chat",
        "chat_prefix": "Chat",
        "edited_action": "edited a message:",
        "deleted_action": "deleted a message:",
        "sent_at": "Sent",
        "edited_at": "Edited",
        "deleted_at": "Deleted",
        "timed_media_badge": "⏱ <b>View-once / self-destruct</b>",
        "old_not_cached": "<i>[original text was not cached before editing]</i>",
        "reply_prefix": "Reply to",
        "empty_text": "[empty]",
        "media_placeholder": "[Media: {media_type}]",
        "content_unavailable": "[Content unavailable]",
        "deleted_not_cached": "ID: {msg_id} (not found in cache)",
    },
    "uk": {
        "lang_name": "🇺🇦 Українська",
        "btn_connect": "🟢 Підключити",
        "btn_how_it_works": "🤓 Як працює бот?",
        "btn_language": "🌐 Мова",
        "btn_subscribe": "⭐ Підписка",
        "input_placeholder": "Повідомлення",
        "welcome": (
            "<b>Вітаємо!</b>\n"
            "🕵️‍♂️ <b>Цей бот створений, щоб допомагати вам у листуванні.</b>\n\n"
            "<i>Можливості бота:</i>\n"
            "• Миттєво надішле сповіщення, якщо ваш співрозмовник змінить або видалить повідомлення 🔔\n"
            "• Збереже одноразове (з таймером) фото або відео, яке надішле ваш співрозмовник 🕵️\n\n"
            "❓ <b>Підключити бота:</b>\n"
            "<blockquote>1. Натисніть кнопку \"🟢 Підключити\"\n"
            "2. Оберіть \"Автоматизація чатів\" і введіть: @{bot_username}</blockquote>"
        ),
        "connect": (
            "<b>Трекер повідомлень запущено!</b>\n\n"
            "Я працюю індивідуально для кожного акаунту: сповіщення про видалені та змінені повідомлення "
            "надходять <b>лише вам</b> у цей чат.\n\n"
            "<b>Як підключити:</b>\n"
            "1. Відкрийте в Telegram: <b>Налаштування → Telegram Business → Чат-боти</b> "
            "(або <b>Автоматизація чатів</b>).\n"
            "2. Оберіть <code>@{bot_username}</code> та вкажіть потрібні чати.\n"
            "3. Після цього видалені та змінені повідомлення надходитимуть сюди автоматично."
        ),
        "how_it_works": (
            "<b>Демонстрація роботи бота</b>\n\n"
            "<b>Відео 1:</b> Збереження медіа з таймером\n"
            "<b>Відео 2:</b> Сповіщення про зміну повідомлення співрозмовником\n"
            "<b>Відео 3:</b> Сповіщення про видалення повідомлення співрозмовником\n\n"
            "<b>Бот працює навіть коли ви офлайн!</b>"
        ),
        "preview": (
            "<b>Приклад сповіщень бота</b>\n\n"
            "• Під час редагування повідомлення співрозмовником бот покаже версії <b>Old</b> та <b>New</b>\n"
            "• Під час видалення повідомлення бот надішле збережений текст або медіа з кешу\n"
            "• Вкажіть <code>PREVIEW_PHOTO_URL</code> у Railway Variables, щоб додавати сюди картинку"
        ),
        "subscribe_info": (
            "<b>⭐ Підписка на бота</b>\n\n"
            "Вартість: <b>{price} Telegram Stars</b> на <b>{days} днів</b>.\n\n"
            "Надішліть /subscribe, щоб оплатити."
        ),
        "subscribe_paid": "✅ Підписка активна до {until}",
        "choose_lang": "🌐 <b>Оберіть мову інтерфейсу:</b>\nВыберите язык интерфейса:\nChoose interface language:",
        "lang_changed": "✅ Мову змінено на",
        "media_types": {
            "photo": "фото",
            "spoiler_photo": "фото зі спойлером",
            "video": "відео",
            "voice": "голосове повідомлення",
            "audio": "аудіо",
            "video_note": "відеоповідомлення",
            "document": "документ",
            "sticker": "стікер",
            "animation": "GIF",
        },
        "unknown_sender": "Невідомий",
        "private_chat": "Особистий чат",
        "chat_prefix": "Чат",
        "edited_action": "змінив(ла) повідомлення:",
        "deleted_action": "видалив(ла) повідомлення:",
        "sent_at": "Надіслано",
        "edited_at": "Змінено",
        "deleted_at": "Видалено",
        "timed_media_badge": "⏱ <b>Одноразове / з таймером</b>",
        "old_not_cached": "<i>[початковий текст не був у кеші до зміни]</i>",
        "reply_prefix": "Відповідь на",
        "empty_text": "[порожньо]",
        "media_placeholder": "[Медіа: {media_type}]",
        "content_unavailable": "[Вміст недоступний]",
        "deleted_not_cached": "ID: {msg_id} (не знайдено в кеші)",
    },
}


def normalize_lang(lang_code: str | None) -> str:
    if not lang_code:
        return "ru"
    code = lang_code.lower().split("-")[0]
    if code in ("uk", "ua"):
        return "uk"
    if code == "en":
        return "en"
    if code == "ru":
        return "ru"
    return "ru"


def get_user_lang(user_id: int | None, fallback_lang_code: str | None = None) -> str:
    if user_id is not None:
        saved = user_languages.get(str(user_id))
        if saved in SUPPORTED_LANGUAGES:
            return saved
    return normalize_lang(fallback_lang_code)


def set_user_lang(user_id: int, lang: str) -> str:
    chosen = lang if lang in SUPPORTED_LANGUAGES else "ru"
    user_languages[str(user_id)] = chosen
    save_json(LANGUAGES_FILE, user_languages)
    return chosen


def t(lang: str, key: str, **kwargs) -> str:
    pack = LOCALIZATION.get(lang, LOCALIZATION["ru"])
    template = pack.get(key)
    if not isinstance(template, str):
        fallback = LOCALIZATION["ru"].get(key, key)
        template = fallback if isinstance(fallback, str) else key
    return template.format(**kwargs) if kwargs else template


def format_media_label(lang: str, media_type: str | None) -> str:
    if not media_type:
        return ""
    pack = LOCALIZATION.get(lang, LOCALIZATION["ru"])
    fallback_pack = LOCALIZATION["ru"]
    media_map = pack.get("media_types") if isinstance(pack.get("media_types"), dict) else {}
    fallback_map = fallback_pack.get("media_types") if isinstance(fallback_pack.get("media_types"), dict) else {}
    translated = media_map.get(media_type) or fallback_map.get(media_type) or media_type
    return t(lang, "media_placeholder", media_type=html.escape(str(translated)))


BOT_SIGNATURE = os.getenv("BOT_SIGNATURE", "").strip()
WELCOME_PHOTO_URL = os.getenv("WELCOME_PHOTO_URL", "").strip()
PREVIEW_PHOTO_URL = os.getenv("PREVIEW_PHOTO_URL", "").strip()
bot_username_cache: str = ""


def make_msg_key(conn_id: str, chat_id: int, message_id: int) -> str:
    return f"{conn_id}:{chat_id}:{message_id}"


def format_user_header(
    sender_id: int | None,
    sender_full_name: str,
    sender_username: str | None,
    unknown_label: str = "Неизвестный",
) -> str:
    safe_name = html.escape(sender_full_name or unknown_label)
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
    is_timed = False

    if msg.photo:
        media_type = "photo"
        file_id = msg.photo[-1].file_id
        if getattr(msg, "has_media_spoiler", False):
            media_type = "spoiler_photo"
            is_timed = True
    elif msg.video:
        media_type = "video"
        file_id = msg.video.file_id
        if getattr(msg, "has_media_spoiler", False):
            is_timed = True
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
        if getattr(msg, "has_media_spoiler", False):
            is_timed = True
    elif msg.sticker:
        media_type = "sticker"
        file_id = msg.sticker.file_id
    elif msg.animation:
        media_type = "animation"
        file_id = msg.animation.file_id
        if getattr(msg, "has_media_spoiler", False):
            is_timed = True

    if getattr(msg, "has_protected_content", False):
        is_timed = True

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
        "is_timed": is_timed,
        "date": datetime.utcnow().isoformat(),
    }


def format_timestamp(iso_str: str | None) -> str:
    if not iso_str:
        return datetime.utcnow().strftime("%d.%m.%Y %H:%M:%S")
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%d.%m.%Y %H:%M:%S")
    except Exception:
        return iso_str


def get_footer() -> str:
    if BOT_SIGNATURE:
        return f"\n\n{html.escape(BOT_SIGNATURE)}"
    if bot_username_cache:
        return f"\n\n@{html.escape(bot_username_cache)}"
    return ""


async def resolve_owner_id(bot: Bot, conn_id: str) -> int | None:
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


async def download_telegram_file(bot: Bot, file_id: str) -> Path | None:
    try:
        tg_file = await bot.get_file(file_id)
        ext = Path(tg_file.file_path).suffix if tg_file.file_path else ""
        if not ext:
            ext = ".bin"
        dest = MEDIA_DIR / f"{uuid.uuid4().hex}{ext}"
        await bot.download_file(tg_file.file_path, destination=dest)
        return dest
    except Exception as e:
        logger.error(f"Не удалось скачать файл {file_id}: {e}")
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
            try:
                await bot.send_photo(chat_id=owner_id, photo=file_id, caption=text[:1024] if text else None)
                return
            except Exception as e:
                logger.warning(f"send_photo by file_id failed ({e}), downloading and resending")
            local_path = await download_telegram_file(bot, file_id)
            if local_path and local_path.exists():
                try:
                    await bot.send_photo(chat_id=owner_id, photo=FSInputFile(local_path), caption=text[:1024] if text else None)
                    return
                except Exception as e:
                    logger.warning(f"send_photo from file failed ({e}), trying document")
                try:
                    await bot.send_document(chat_id=owner_id, document=FSInputFile(local_path), caption=text[:1024] if text else None)
                    return
                except Exception as e:
                    logger.warning(f"send_document from file failed ({e})")
            await bot.send_message(chat_id=owner_id, text=text)
            return

        if media_type == "video" and file_id:
            try:
                await bot.send_video(chat_id=owner_id, video=file_id, caption=text[:1024] if text else None)
                return
            except Exception as e:
                logger.warning(f"send_video by file_id failed ({e}), downloading and resending")
            local_path = await download_telegram_file(bot, file_id)
            if local_path and local_path.exists():
                try:
                    await bot.send_video(chat_id=owner_id, video=FSInputFile(local_path), caption=text[:1024] if text else None)
                    return
                except Exception as e:
                    logger.warning(f"send_video from file failed ({e}), trying document")
                try:
                    await bot.send_document(chat_id=owner_id, document=FSInputFile(local_path), caption=text[:1024] if text else None)
                    return
                except Exception as e:
                    logger.warning(f"send_document from file failed ({e})")
            await bot.send_message(chat_id=owner_id, text=text)
            return

        if media_type == "voice" and file_id:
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


def build_main_keyboard(lang: str = "ru") -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=t(lang, "btn_connect"))],
            [KeyboardButton(text=t(lang, "btn_how_it_works"))],
            [KeyboardButton(text=t(lang, "btn_subscribe"))],
            [KeyboardButton(text=t(lang, "btn_language"))],
        ],
        resize_keyboard=True,
        input_field_placeholder=t(lang, "input_placeholder"),
    )


def build_language_keyboard(current_lang: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for code in SUPPORTED_LANGUAGES:
        label = str(LOCALIZATION[code]["lang_name"])
        if code == current_lang:
            label = f"• {label} •"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"set_lang:{code}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_welcome_screen(message: Message, bot: Bot, lang: str) -> None:
    safe_bot = html.escape(bot_username_cache or "bot")
    caption = t(lang, "welcome", bot_username=safe_bot)
    keyboard = build_main_keyboard(lang=lang)
    try:
        if WELCOME_PHOTO_URL:
            await bot.send_photo(
                chat_id=message.chat.id,
                photo=WELCOME_PHOTO_URL,
                caption=caption,
                reply_markup=keyboard,
            )
        else:
            await message.answer(
                text=caption,
                reply_markup=keyboard,
            )
    except Exception as e:
        logger.warning(f"Не удалось отправить приветствие с фото ({e}), отправляю текстом.")
        await message.answer(text=caption, reply_markup=keyboard)


@dp.message(Command("start"))
async def cmd_start(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    if user_id is not None and str(user_id) not in user_languages:
        set_user_lang(user_id, lang)
    await send_welcome_screen(message, bot, lang=lang)


@dp.message(Command("language"))
async def cmd_language(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    await message.answer(
        text=t(lang, "choose_lang"),
        reply_markup=build_language_keyboard(lang),
    )


@dp.message(Command("preview"))
async def cmd_preview(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    caption = t(lang, "preview")
    keyboard = build_main_keyboard(lang=lang)
    try:
        if PREVIEW_PHOTO_URL:
            await bot.send_photo(
                chat_id=message.chat.id,
                photo=PREVIEW_PHOTO_URL,
                caption=caption,
                reply_markup=keyboard,
            )
        else:
            await message.answer(text=caption, reply_markup=keyboard)
    except Exception as e:
        logger.warning(f"Не удалось отправить превью с картинкой ({e}), отправляю текстом.")
        await message.answer(text=caption, reply_markup=keyboard)


@dp.message(Command("subscribe"))
async def cmd_subscribe(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)

    if user_id is not None and is_subscribed(user_id):
        until = subscriptions.get(str(user_id), "")
        await message.answer(t(lang, "subscribe_paid", until=format_timestamp(until)))
        return

    await bot.send_invoice(
        chat_id=message.chat.id,
        title="Подписка на бота",
        description=f"Доступ к функциям на {SUBSCRIPTION_DAYS} дней",
        payload="sub_30_days",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="Подписка", amount=SUBSCRIPTION_PRICE_STARS)],
    )


@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery, bot: Bot) -> None:
    await bot.answer_pre_checkout_query(q.id, ok=True)


@dp.message(F.successful_payment)
async def successful_payment(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)

    if user_id is not None:
        grant_subscription(user_id, SUBSCRIPTION_DAYS)
        until = subscriptions.get(str(user_id), "")
        await message.answer(t(lang, "subscribe_paid", until=format_timestamp(until)))


@dp.callback_query(F.data.startswith("set_lang:"))
async def cb_set_language(callback: CallbackQuery, bot: Bot) -> None:
    raw_lang = callback.data.split(":", 1)[1].strip().lower() if callback.data else "ru"
    chosen_lang = raw_lang if raw_lang in SUPPORTED_LANGUAGES else "ru"

    user_id = callback.from_user.id if callback.from_user else None
    if user_id is not None:
        set_user_lang(user_id, chosen_lang)

    lang_label = str(LOCALIZATION[chosen_lang]["lang_name"])
    changed_text = f"{t(chosen_lang, 'lang_changed')} <b>{html.escape(lang_label)}</b>."

    if callback.message:
        try:
            await callback.message.edit_text(text=changed_text)
        except Exception:
            try:
                await callback.message.answer(
                    text=changed_text,
                    reply_markup=build_main_keyboard(chosen_lang),
                )
            except Exception as e:
                logger.warning(f"Не удалось отправить подтверждение смены языка: {e}")
        await send_welcome_screen(callback.message, bot, lang=chosen_lang)

    try:
        await callback.answer(text=html.unescape(lang_label))
    except Exception:
        await callback.answer()


@dp.message(
    F.text.in_(
        [
            str(LOCALIZATION["ru"]["btn_connect"]),
            str(LOCALIZATION["en"]["btn_connect"]),
            str(LOCALIZATION["uk"]["btn_connect"]),
        ]
    )
)
async def btn_connect(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    safe_bot = html.escape(bot_username_cache or "bot")
    await message.answer(
        text=t(lang, "connect", bot_username=safe_bot),
        reply_markup=build_main_keyboard(lang=lang),
    )


@dp.message(
    F.text.in_(
        [
            str(LOCALIZATION["ru"]["btn_how_it_works"]),
            str(LOCALIZATION["en"]["btn_how_it_works"]),
            str(LOCALIZATION["uk"]["btn_how_it_works"]),
        ]
    )
)
async def btn_how_it_works(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    await message.answer(
        text=t(lang, "how_it_works"),
        reply_markup=build_main_keyboard(lang=lang),
    )


@dp.message(
    F.text.in_(
        [
            str(LOCALIZATION["ru"]["btn_language"]),
            str(LOCALIZATION["en"]["btn_language"]),
            str(LOCALIZATION["uk"]["btn_language"]),
        ]
    )
)
async def btn_language(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    await message.answer(
        text=t(lang, "choose_lang"),
        reply_markup=build_language_keyboard(lang),
    )


@dp.message(
    F.text.in_(
        [
            str(LOCALIZATION["ru"]["btn_subscribe"]),
            str(LOCALIZATION["en"]["btn_subscribe"]),
            str(LOCALIZATION["uk"]["btn_subscribe"]),
        ]
    )
)
async def btn_subscribe(message: Message) -> None:
    user_id = message.from_user.id if message.from_user else None
    lang_code = message.from_user.language_code if message.from_user else None
    lang = get_user_lang(user_id, lang_code)
    await message.answer(
        text=t(lang, "subscribe_info", price=SUBSCRIPTION_PRICE_STARS, days=SUBSCRIPTION_DAYS),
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

    if message.reply_to_message:
        r = message.reply_to_message
        logger.info(f"REPLY_RAW: {r}")
        logger.info(
            f"REPLY_DEBUG: reply_id={r.message_id}, "
            f"content_type={r.content_type}, "
            f"photo={bool(r.photo)}, video={bool(r.video)}, "
            f"voice={bool(r.voice)}, video_note={bool(r.video_note)}, "
            f"document={bool(r.document)}, animation={bool(r.animation)}, "
            f"ttl={getattr(r, 'ttl_seconds', None)}, "
            f"view_once={getattr(r, 'view_once', None)}, "
            f"has_media_spoiler={getattr(r, 'has_media_spoiler', None)}, "
            f"has_protected_content={getattr(r, 'has_protected_content', None)}"
        )

    owner_id = await resolve_owner_id(bot, conn_id)
    if owner_id is None:
        return

    if not is_subscribed(owner_id):
        return

    sender_id = message.from_user.id if message.from_user else None

    payload = extract_message_payload(message)
    key = make_msg_key(conn_id, message.chat.id, message.message_id)
    messages_cache[key] = payload
    save_json(STORAGE_FILE, messages_cache)

    if sender_id == owner_id and message.reply_to_message:
        reply_msg = message.reply_to_message
        reply_key = make_msg_key(conn_id, message.chat.id, reply_msg.message_id)
        cached = messages_cache.get(reply_key)

        direct_media_type = None
        direct_file_id = None

        if reply_msg.voice:
            direct_media_type = "voice"
            direct_file_id = reply_msg.voice.file_id
        elif reply_msg.video_note:
            direct_media_type = "video_note"
            direct_file_id = reply_msg.video_note.file_id
        elif reply_msg.audio:
            direct_media_type = "audio"
            direct_file_id = reply_msg.audio.file_id
        elif reply_msg.photo:
            direct_media_type = "photo"
            direct_file_id = reply_msg.photo[-1].file_id
        elif reply_msg.video:
            direct_media_type = "video"
            direct_file_id = reply_msg.video.file_id

        reply_payload = extract_message_payload(reply_msg)
        media_type = direct_media_type or reply_payload.get("media_type") or (cached or {}).get("media_type")
        file_id = direct_file_id or reply_payload.get("file_id") or (cached or {}).get("file_id")
        is_timed = bool(reply_payload.get("is_timed")) or bool((cached or {}).get("is_timed"))

        logger.info(
            f"REPLY_CHECK: direct={direct_media_type}, "
            f"media_type={media_type}, cached_type={(cached or {}).get('media_type')}"
        )

        if media_type in ("voice", "video_note", "audio"):
            return

        if media_type in ("photo", "spoiler_photo", "video") and file_id:
            owner_lang = get_user_lang(owner_id)
            header = format_user_header(
                sender_id=(cached or {}).get("sender_id") or reply_payload.get("sender_id"),
                sender_full_name=(cached or {}).get("sender_full_name") or reply_payload.get("sender_full_name") or t(owner_lang, "unknown_sender"),
                sender_username=(cached or {}).get("sender_username") or reply_payload.get("sender_username"),
                unknown_label=t(owner_lang, "unknown_sender"),
            )
            sent_time = format_timestamp((cached or {}).get("date") or reply_payload.get("date"))
            body = format_media_label(owner_lang, media_type)
            timed_line = f"{t(owner_lang, 'timed_media_badge')}\n" if is_timed else ""

            report = (
                f"{header}\n"
                f"{timed_line}"
                f"🕒 {t(owner_lang, 'sent_at')}: <code>{sent_time}</code>\n\n"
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
        return

    if sender_id != owner_id:
        is_timed = bool(payload.get("is_timed")) or bool(
            getattr(message, "ttl_seconds", None) or getattr(message, "view_once", False)
        )
        if is_timed and not notified_timed.get(key):
            notified_timed[key] = True
            owner_lang = get_user_lang(owner_id)
            text = payload.get("text") or ""
            media_type = payload.get("media_type")
            file_id = payload.get("file_id")
            header = format_user_header(
                sender_id=payload.get("sender_id"),
                sender_full_name=payload.get("sender_full_name") or payload.get("sender_name") or t(owner_lang, "unknown_sender"),
                sender_username=payload.get("sender_username"),
                unknown_label=t(owner_lang, "unknown_sender"),
            )
            sent_time = format_timestamp(payload.get("date"))
            body = html.escape(text) if text else (
                format_media_label(owner_lang, media_type)
                if media_type
                else t(owner_lang, "content_unavailable")
            )
            report = (
                f"{header}\n"
                f"{t(owner_lang, 'timed_media_badge')}\n"
                f"🕒 {t(owner_lang, 'sent_at')}: <code>{sent_time}</code>\n\n"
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


@dp.edited_business_message()
async def on_edited_business_message(message: Message, bot: Bot) -> None:
    conn_id = message.business_connection_id
    if not conn_id or not message.chat:
        return

    owner_id = await resolve_owner_id(bot, conn_id)
    if owner_id is None:
        return
    if not is_subscribed(owner_id):
        return

    sender_id = message.from_user.id if message.from_user else None
    owner_lang = get_user_lang(owner_id)

    key = make_msg_key(conn_id, message.chat.id, message.message_id)
    old_data = messages_cache.get(key)
    new_data = extract_message_payload(message)

    messages_cache[key] = new_data
    save_json(STORAGE_FILE, messages_cache)

    if owner_id is not None and sender_id == owner_id:
        return

    raw_old_text = (old_data or {}).get("text")
    if raw_old_text:
        old_text = html.escape(raw_old_text)
    elif message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
        replied_text = message.reply_to_message.text or message.reply_to_message.caption or ""
        old_text = f"<i>[{t(owner_lang, 'reply_prefix')}: {html.escape(replied_text)}]</i>"
    else:
        old_text = t(owner_lang, "old_not_cached")

    new_text = html.escape(new_data.get("text") or t(owner_lang, "empty_text"))

    header = format_user_header(
        sender_id=new_data.get("sender_id"),
        sender_full_name=new_data.get("sender_full_name") or new_data.get("sender_name") or t(owner_lang, "unknown_sender"),
        sender_username=new_data.get("sender_username"),
        unknown_label=t(owner_lang, "unknown_sender"),
    )

    sent_time = format_timestamp((old_data or {}).get("date"))
    edit_time = format_timestamp(new_data.get("date"))
    timed_line = f"{t(owner_lang, 'timed_media_badge')}\n" if new_data.get("is_timed") else ""

    report = (
        f"{header} {t(owner_lang, 'edited_action')}\n"
        f"{timed_line}"
        f"🕒 {t(owner_lang, 'sent_at')}: <code>{sent_time}</code>\n"
        f"✏️ {t(owner_lang, 'edited_at')}: <code>{edit_time}</code>\n\n"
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
    if owner_id is None:
        return
    if not is_subscribed(owner_id):
        return

    owner_lang = get_user_lang(owner_id)

    chat_title = deleted.chat.title or (
        " ".join(p for p in [deleted.chat.first_name or "", deleted.chat.last_name or ""] if p).strip()
        if deleted.chat.type == "private"
        else f"{t(owner_lang, 'chat_prefix')} {chat_id}"
    )

    for msg_id in deleted.message_ids:
        key = make_msg_key(conn_id, chat_id, msg_id)
        cached = messages_cache.pop(key, None)

        if cached:
            text = cached.get("text") or ""
            media_type = cached.get("media_type")
            file_id = cached.get("file_id")
            sender_id = cached.get("sender_id")

            if owner_id is not None and sender_id == owner_id:
                continue

            header = format_user_header(
                sender_id=sender_id,
                sender_full_name=cached.get("sender_full_name") or cached.get("sender_name") or t(owner_lang, "unknown_sender"),
                sender_username=cached.get("sender_username"),
                unknown_label=t(owner_lang, "unknown_sender"),
            )

            body = html.escape(text) if text else (
                format_media_label(owner_lang, media_type)
                if media_type
                else t(owner_lang, "content_unavailable")
            )
            sent_time = format_timestamp(cached.get("date"))
            delete_time = datetime.utcnow().strftime("%d.%m.%Y %H:%M:%S")
            timed_line = f"{t(owner_lang, 'timed_media_badge')}\n" if cached.get("is_timed") else ""

            report = (
                f"{header} {t(owner_lang, 'deleted_action')}\n"
                f"{timed_line}"
                f"🕒 {t(owner_lang, 'sent_at')}: <code>{sent_time}</code>\n"
                f"🗑 {t(owner_lang, 'deleted_at')}: <code>{delete_time}</code>\n\n"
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
                unknown_label=t(owner_lang, "unknown_sender"),
            )
            delete_time = datetime.utcnow().strftime("%d.%m.%Y %H:%M:%S")
            report = (
                f"{header} {t(owner_lang, 'deleted_action')}\n"
                f"🗑 {t(owner_lang, 'deleted_at')}: <code>{delete_time}</code>\n\n"
                f"<blockquote>{t(owner_lang, 'deleted_not_cached', msg_id=msg_id)}</blockquote>"
                f"{get_footer()}"
            )
            await send_to_owner(bot=bot, conn_id=conn_id, text=report)

    save_json(STORAGE_FILE, messages_cache)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def run_health_server() -> None:
    port = int(os.getenv("PORT", "8080"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()


async def main() -> None:
    global bot_username_cache
    threading.Thread(target=run_health_server, daemon=True).start()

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
