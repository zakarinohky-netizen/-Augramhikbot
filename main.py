import asyncio
import logging
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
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
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("augramhikbot")

ADMIN_ID = 8186302179
SUBSCRIPTION_PRICE_STARS = 100
SUBSCRIPTION_DAYS = 30
TRIAL_DAYS = 7
SUBSCRIPTION_PAYLOAD_PREFIX = "sub_30d_"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


def parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def format_dt(value: Optional[str]) -> str:
    dt = parse_iso(value)
    if not dt:
        return "—"
    return dt.strftime("%d.%m.%Y %H:%M UTC")


def is_admin(user_id: int) -> bool:
    return user_id == ADMIN_ID


class AdminStates(StatesGroup):
    waiting_grant_custom = State()
    waiting_revoke_id = State()
    waiting_ban_id = State()
    waiting_unban_id = State()
    waiting_broadcast = State()


class ArchiveStates(StatesGroup):
    waiting_note = State()


class Database:
    def __init__(self, db_path: str) -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.db_path = db_path
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = asyncio.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self._conn.cursor()
        cur.executescript(
            """
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                is_banned INTEGER NOT NULL DEFAULT 0,
                subscription_until TEXT,
                is_lifetime INTEGER NOT NULL DEFAULT 0,
                subscription_type TEXT NOT NULL DEFAULT 'none',
                trial_used INTEGER NOT NULL DEFAULT 0,
                auto_renew INTEGER NOT NULL DEFAULT 1,
                history_consent INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS business_connections (
                business_connection_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                user_chat_id INTEGER,
                can_reply INTEGER NOT NULL DEFAULT 0,
                is_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS business_messages (
                business_connection_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                sender TEXT,
                content TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (business_connection_id, chat_id, message_id)
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                telegram_payment_charge_id TEXT UNIQUE NOT NULL,
                provider_payment_charge_id TEXT,
                amount_stars INTEGER NOT NULL,
                days INTEGER NOT NULL,
                payment_type TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sent_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                notif_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, notif_key)
            );

            CREATE TABLE IF NOT EXISTS archives (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                source TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_archives_user ON archives(user_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_biz_user ON business_connections(user_id);
            CREATE INDEX IF NOT EXISTS idx_biz_msgs_owner ON business_messages(owner_id, chat_id, message_id);
            """
        )
        self._conn.commit()

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        async with self._lock:
            cur = self._conn.cursor()
            cur.execute(query, params)
            self._conn.commit()
            return cur

    async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
        async with self._lock:
            cur = self._conn.cursor()
            cur.execute(query, params)
            return cur.fetchone()

    async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        async with self._lock:
            cur = self._conn.cursor()
            cur.execute(query, params)
            return cur.fetchall()

    async def ensure_user(
        self,
        user_id: int,
        username: Optional[str] = None,
        full_name: Optional[str] = None,
    ) -> sqlite3.Row:
        now = iso_now()
        existing = await self.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
        if existing is None:
            await self.execute(
                """
                INSERT INTO users (
                    user_id, username, full_name, is_banned, subscription_until,
                    is_lifetime, subscription_type, trial_used, auto_renew,
                    history_consent, created_at, updated_at
                ) VALUES (?, ?, ?, 0, NULL, 0, 'none', 0, 1, 0, ?, ?)
                """,
                (user_id, username, full_name, now, now),
            )
        else:
            new_username = username if username is not None else existing["username"]
            new_full_name = full_name if full_name is not None else existing["full_name"]
            await self.execute(
                "UPDATE users SET username = ?, full_name = ?, updated_at = ? WHERE user_id = ?",
                (new_username, new_full_name, now, user_id),
            )
        row = await self.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
        assert row is not None
        return row

    async def record_notification_once(self, user_id: int, notif_key: str) -> bool:
        async with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT OR IGNORE INTO sent_notifications (user_id, notif_key, created_at)
                VALUES (?, ?, ?)
                """,
                (user_id, notif_key, iso_now()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    async def clear_notification_key(self, user_id: int, notif_key: str) -> None:
        await self.execute(
            "DELETE FROM sent_notifications WHERE user_id = ? AND notif_key = ?",
            (user_id, notif_key),
        )


def get_subscription_info(user: sqlite3.Row) -> dict[str, Any]:
    now = utc_now()
    is_lifetime = bool(user["is_lifetime"])
    sub_type = user["subscription_type"] or "none"
    until_dt = parse_iso(user["subscription_until"])

    if is_lifetime:
        return {
            "active": True,
            "status_text": "💎 Активна (бессрочная)",
            "until_text": "Бессрочно",
            "remaining_text": "Не ограничено",
            "until_dt": None,
            "sub_type": "lifetime",
        }

    if until_dt and until_dt > now:
        delta = until_dt - now
        days = delta.days
        hours = delta.seconds // 3600
        label = "пробная (бесплатная неделя)" if sub_type == "trial" else "платная"
        return {
            "active": True,
            "status_text": f"✅ Активна ({label})",
            "until_text": format_dt(user["subscription_until"]),
            "remaining_text": f"{days} дн. {hours} ч.",
            "until_dt": until_dt,
            "sub_type": sub_type,
        }

    return {
        "active": False,
        "status_text": "❌ Не активна",
        "until_text": format_dt(user["subscription_until"]) if until_dt else "—",
        "remaining_text": "0 дн. 0 ч.",
        "until_dt": until_dt,
        "sub_type": sub_type,
    }


def main_menu_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton(text="🔗 Подключить Business"), KeyboardButton(text="💎 Моя подписка")],
        [KeyboardButton(text="💳 Купить подписку"), KeyboardButton(text="📁 Мой архив")],
        [KeyboardButton(text="📖 Инструкция"), KeyboardButton(text="🆘 Поддержка")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="👑 Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def subscription_menu_keyboard(auto_renew: bool, trial_used: bool, active: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"⭐️ Оформить подписку — {SUBSCRIPTION_PRICE_STARS} Stars",
                callback_data="sub_buy_stars",
            )
        ],
    ]
    if not trial_used and not active:
        rows.append(
            [InlineKeyboardButton(text="🎁 Активировать бесплатную неделю", callback_data="sub_start_trial")]
        )
    rows.append([InlineKeyboardButton(text="📅 Проверить подписку", callback_data="sub_check")])
    if auto_renew:
        rows.append([InlineKeyboardButton(text="❌ Отключить автопродление", callback_data="sub_autorenew_off")])
    else:
        rows.append([InlineKeyboardButton(text="🔄 Включить автопродление", callback_data="sub_autorenew_on")])
    rows.append([InlineKeyboardButton(text="🔙 Назад", callback_data="back_main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def renew_prompt_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⭐️ Продлить подписку", callback_data="sub_buy_stars")]
        ]
    )


def admin_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ 1 день", callback_data="adm_grant_1"),
                InlineKeyboardButton(text="➕ 7 дней", callback_data="adm_grant_7"),
                InlineKeyboardButton(text="➕ 30 дней", callback_data="adm_grant_30"),
            ],
            [
                InlineKeyboardButton(text="➕ 90 дней", callback_data="adm_grant_90"),
                InlineKeyboardButton(text="♾ Навсегда", callback_data="adm_grant_life"),
                InlineKeyboardButton(text="✏️ Свой срок", callback_data="adm_grant_custom"),
            ],
            [
                InlineKeyboardButton(text="🗑 Отобрать подписку", callback_data="adm_revoke"),
                InlineKeyboardButton(text="📋 Активные", callback_data="adm_active"),
            ],
            [
                InlineKeyboardButton(text="👥 Пользователи", callback_data="adm_users"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="adm_stats"),
            ],
            [
                InlineKeyboardButton(text="📣 Рассылка", callback_data="adm_broadcast"),
                InlineKeyboardButton(text="🚫 Бан", callback_data="adm_ban"),
                InlineKeyboardButton(text="✅ Разбан", callback_data="adm_unban"),
            ],
            [
                InlineKeyboardButton(text="⭐️ Баланс Stars", callback_data="adm_stars_balance"),
                InlineKeyboardButton(text="🧾 Платежи", callback_data="adm_payments"),
            ],
            [InlineKeyboardButton(text="🔙 Назад", callback_data="back_main")],
        ]
    )


async def send_subscription_invoice(bot: Bot, chat_id: int, user_id: int, is_renewal: bool = False) -> None:
    payload = f"{SUBSCRIPTION_PAYLOAD_PREFIX}{user_id}_{'renew' if is_renewal else 'first'}_{int(utc_now().timestamp())}"
    await bot.send_invoice(
        chat_id=chat_id,
        title="Подписка на бота (30 дней)",
        description="Полный доступ к функциям бота и архиву на 30 дней.",
        payload=payload,
        currency="XTR",
        prices=[LabeledPrice(label="Подписка 30 дней", amount=SUBSCRIPTION_PRICE_STARS)],
    )


async def notify_safe(bot: Bot, db: Database, user_id: int, notif_key: str, text: str, reply_markup: Any = None) -> None:
    if not await db.record_notification_once(user_id, notif_key):
        return
    try:
        await bot.send_message(chat_id=user_id, text=text, reply_markup=reply_markup)
    except Exception as exc:
        logger.warning("Failed to send notification %s to %s: %s", notif_key, user_id, exc)


async def grant_subscription(
    db: Database,
    user_id: int,
    days: Optional[int],
    lifetime: bool = False,
    sub_type: str = "paid",
) -> sqlite3.Row:
    user = await db.ensure_user(user_id)
    now = utc_now()
    if lifetime:
        await db.execute(
            """
            UPDATE users
            SET is_lifetime = 1, subscription_until = NULL, subscription_type = 'lifetime', updated_at = ?
            WHERE user_id = ?
            """,
            (now.isoformat(), user_id),
        )
    else:
        assert days is not None
        current_until = parse_iso(user["subscription_until"])
        base = current_until if (current_until and current_until > now) else now
        new_until = (base + timedelta(days=days)).isoformat()
        await db.execute(
            """
            UPDATE users
            SET is_lifetime = 0, subscription_until = ?, subscription_type = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (new_until, sub_type, now.isoformat(), user_id),
        )
        for k in (
            f"trial_24h_{new_until[:10]}",
            f"trial_ended_{new_until[:10]}",
            f"paid_ended_{new_until[:10]}",
        ):
            await db.clear_notification_key(user_id, k)
    updated = await db.fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))
    assert updated is not None
    return updated


async def subscription_watcher_loop(bot: Bot, db: Database) -> None:
    while True:
        try:
            now = utc_now()
            rows = await db.fetchall(
                "SELECT * FROM users WHERE is_lifetime = 0 AND subscription_until IS NOT NULL"
            )
            for row in rows:
                user_id = int(row["user_id"])
                if row["is_banned"]:
                    continue
                until_dt = parse_iso(row["subscription_until"])
                if not until_dt:
                    continue
                sub_type = row["subscription_type"] or "none"
                date_tag = until_dt.strftime("%Y-%m-%d_%H")
                remaining = until_dt - now

                if sub_type == "trial" and timedelta(seconds=0) < remaining <= timedelta(hours=24):
                    await notify_safe(
                        bot,
                        db,
                        user_id,
                        f"trial_24h_{date_tag}",
                        (
                            "⏳ Через 24 часа заканчивается ваш бесплатный пробный период!\n\n"
                            f"⭐️ Стоимость продления: {SUBSCRIPTION_PRICE_STARS} Stars\n"
                            f"📅 Срок: {SUBSCRIPTION_DAYS} дней"
                        ),
                        reply_markup=renew_prompt_keyboard(),
                    )

                if remaining <= timedelta(seconds=0):
                    if sub_type == "trial":
                        await notify_safe(
                            bot,
                            db,
                            user_id,
                            f"trial_ended_{date_tag}",
                            (
                                "🔔 Ваш бесплатный пробный период закончился!\n\n"
                                "Для дальнейшего использования бота оформите подписку.\n\n"
                                f"⭐️ Стоимость: {SUBSCRIPTION_PRICE_STARS} Stars\n"
                                f"📅 Срок: {SUBSCRIPTION_DAYS} дней"
                            ),
                            reply_markup=renew_prompt_keyboard(),
                        )
                        await db.execute(
                            "UPDATE users SET subscription_type = 'expired', updated_at = ? WHERE user_id = ?",
                            (iso_now(), user_id),
                        )
                    elif sub_type == "paid":
                        await notify_safe(
                            bot,
                            db,
                            user_id,
                            f"paid_ended_{date_tag}",
                            (
                                "🔔 Ваша подписка закончилась!\n\n"
                                "Для дальнейшего использования бота продлите подписку.\n\n"
                                f"⭐️ Стоимость: {SUBSCRIPTION_PRICE_STARS} Stars\n"
                                f"📅 Срок: {SUBSCRIPTION_DAYS} дней"
                            ),
                            reply_markup=renew_prompt_keyboard(),
                        )
                        if row["auto_renew"]:
                            await notify_safe(
                                bot,
                                db,
                                user_id,
                                f"autorenew_prompt_{date_tag}",
                                (
                                    "🔄 Автопродление включено: счёт на продление подписки "
                                    f"({SUBSCRIPTION_PRICE_STARS} Stars, {SUBSCRIPTION_DAYS} дней) отправлен ниже."
                                ),
                            )
                            try:
                                await send_subscription_invoice(bot, user_id, user_id, is_renewal=True)
                            except Exception as exc:
                                logger.warning("Auto-renew invoice failed for %s: %s", user_id, exc)
                        await db.execute(
                            "UPDATE users SET subscription_type = 'expired', updated_at = ? WHERE user_id = ?",
                            (iso_now(), user_id),
                        )
        except Exception as exc:
            logger.exception("Error in subscription_watcher_loop: %s", exc)
        await asyncio.sleep(300)


def build_router(db: Database) -> Router:
    router = Router()

    # 1. ПЛАТЕЖИ TELEGRAM STARS (регистрируем ДО общих обработчиков текста)
    @router.pre_checkout_query()
    async def on_pre_checkout(query: PreCheckoutQuery) -> None:
        user = await db.ensure_user(query.from_user.id, query.from_user.username, query.from_user.full_name)
        if user["is_banned"]:
            await query.answer(ok=False, error_message="Ваш аккаунт заблокирован.")
            return
        if not query.invoice_payload.startswith(SUBSCRIPTION_PAYLOAD_PREFIX):
            await query.answer(ok=False, error_message="Некорректный платёж.")
            return
        await query.answer(ok=True)

    @router.message(F.successful_payment)
    async def on_successful_payment(message: Message, bot: Bot) -> None:
        assert message.from_user is not None
        assert message.successful_payment is not None
        sp = message.successful_payment
        user_id = message.from_user.id
        username = message.from_user.username
        full_name = message.from_user.full_name

        await db.ensure_user(user_id, username, full_name)
        prev_payments = await db.fetchone(
            "SELECT COUNT(*) AS cnt FROM payments WHERE user_id = ?", (user_id,)
        )
        is_renewal = bool(prev_payments and int(prev_payments["cnt"]) > 0)
        payment_type = "продление" if is_renewal else "первая оплата"

        try:
            await db.execute(
                """
                INSERT INTO payments (
                    user_id, username, telegram_payment_charge_id, provider_payment_charge_id,
                    amount_stars, days, payment_type, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    username,
                    sp.telegram_payment_charge_id,
                    sp.provider_payment_charge_id,
                    sp.total_amount,
                    SUBSCRIPTION_DAYS,
                    payment_type,
                    iso_now(),
                ),
            )
        except sqlite3.IntegrityError:
            logger.info("Duplicate payment charge ignored: %s", sp.telegram_payment_charge_id)
            return

        updated_user = await grant_subscription(
            db, user_id=user_id, days=SUBSCRIPTION_DAYS, lifetime=False, sub_type="paid"
        )
        auto_renew_enabled = bool(updated_user["auto_renew"])

        if is_renewal:
            text = (
                "🔄 Подписка автоматически продлена!\n\n"
                f"⭐️ Оплачено: {sp.total_amount} Stars\n"
                f"📅 Срок: {SUBSCRIPTION_DAYS} дней\n"
                f"📆 Действует до: {format_dt(updated_user['subscription_until'])}"
            )
        else:
            text = (
                "🎉 Ваша подписка успешно оформлена!\n\n"
                f"⭐️ Оплачено: {sp.total_amount} Stars\n"
                f"📅 Срок: {SUBSCRIPTION_DAYS} дней\n"
                + (
                    "🔄 Автоматическое продление включено."
                    if auto_renew_enabled
                    else "⏸ Автоматическое продление отключено."
                )
            )
        await message.answer(text, reply_markup=main_menu_keyboard(user_id))

        admin_text = (
            "💰 НОВАЯ ОПЛАТА ПОДПИСКИ\n\n"
            f"👤 Пользователь: @{username if username else 'без_username'}\n"
            f"🆔 ID: {user_id}\n"
            f"⭐️ Получено: {sp.total_amount} Stars\n"
            f"📅 Срок: {SUBSCRIPTION_DAYS} дней\n"
            f"🔄 Тип: {payment_type}"
        )
        try:
            await bot.send_message(chat_id=ADMIN_ID, text=admin_text)
        except Exception as exc:
            logger.warning("Failed to notify admin on payment: %s", exc)

    # 2. TELEGRAM BUSINESS
    @router.business_connection()
    async def on_business_connection(conn: BusinessConnection) -> None:
        logger.info(
            "BIZ_CONN id=%s user_id=%s enabled=%s can_reply=%s",
            conn.id,
            conn.user.id,
            conn.is_enabled,
            conn.can_reply,
        )
        await db.ensure_user(conn.user.id, conn.user.username, conn.user.full_name)
        await db.execute(
            """
            INSERT INTO business_connections (
                business_connection_id, user_id, user_chat_id, can_reply, is_enabled, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(business_connection_id) DO UPDATE SET
                user_id = excluded.user_id,
                user_chat_id = excluded.user_chat_id,
                can_reply = excluded.can_reply,
                is_enabled = excluded.is_enabled,
                updated_at = excluded.updated_at
            """,
            (
                conn.id,
                conn.user.id,
                conn.user_chat_id,
                int(bool(conn.can_reply)),
                int(bool(conn.is_enabled)),
                iso_now(),
            ),
        )

    @router.business_message()
    async def on_business_message(message: Message) -> None:
        conn_id = message.business_connection_id
        logger.info("BIZ_MSG conn_id=%s chat_id=%s msg_id=%s", conn_id, message.chat.id, message.message_id)
        if not conn_id:
            return
        conn = await db.fetchone(
            "SELECT user_id, is_enabled FROM business_connections WHERE business_connection_id = ?",
            (conn_id,),
        )
        if not conn or not conn["is_enabled"]:
            logger.warning("BIZ_MSG skipped: connection missing or disabled (%s)", conn_id)
            return
        owner_id = int(conn["user_id"])
        owner = await db.ensure_user(owner_id)
        if owner["is_banned"] or not owner["history_consent"]:
            return
        sender = message.from_user.username or message.from_user.full_name if message.from_user else "unknown"
        body = message.text or message.caption or f"[{message.content_type}]"
        now = iso_now()
        await db.execute(
            """
            INSERT INTO business_messages (
                business_connection_id, chat_id, message_id, owner_id, sender, content, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(business_connection_id, chat_id, message_id) DO UPDATE SET
                sender = excluded.sender,
                content = excluded.content,
                updated_at = excluded.updated_at
            """,
            (conn_id, message.chat.id, message.message_id, owner_id, sender, body[:4000], now),
        )
        content = f"chat={message.chat.id} from={sender}: {body}"
        await db.execute(
            "INSERT INTO archives (user_id, source, content, created_at) VALUES (?, 'business', ?, ?)",
            (owner_id, content[:4000], now),
        )

    @router.edited_business_message()
    async def on_edited_business_message(message: Message, bot: Bot) -> None:
        conn_id = message.business_connection_id
        logger.info("BIZ_EDITED conn_id=%s chat_id=%s msg_id=%s", conn_id, message.chat.id, message.message_id)
        if not conn_id:
            return
        conn = await db.fetchone(
            "SELECT user_id, is_enabled FROM business_connections WHERE business_connection_id = ?",
            (conn_id,),
        )
        if not conn or not conn["is_enabled"]:
            return
        owner_id = int(conn["user_id"])
        owner = await db.ensure_user(owner_id)
        if owner["is_banned"] or not owner["history_consent"]:
            return
        prev = await db.fetchone(
            """
            SELECT content FROM business_messages
            WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?
            """,
            (conn_id, message.chat.id, message.message_id),
        )
        old_body = prev["content"] if prev else "[неизвестно]"
        new_body = message.text or message.caption or f"[{message.content_type}]"
        now = iso_now()
        await db.execute(
            """
            INSERT INTO business_messages (
                business_connection_id, chat_id, message_id, owner_id, sender, content, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(business_connection_id, chat_id, message_id) DO UPDATE SET
                content = excluded.content,
                updated_at = excluded.updated_at
            """,
            (
                conn_id,
                message.chat.id,
                message.message_id,
                owner_id,
                message.from_user.username if message.from_user else "unknown",
                new_body[:4000],
                now,
            ),
        )
        archive_text = f"chat={message.chat.id} msg={message.message_id}: «{old_body[:500]}» → «{new_body[:500]}»"
        await db.execute(
            "INSERT INTO archives (user_id, source, content, created_at) VALUES (?, 'business_edit', ?, ?)",
            (owner_id, archive_text[:4000], now),
        )
        try:
            await bot.send_message(
                chat_id=owner_id,
                text=(
                    f"✏️ <b>Изменено Business-сообщение</b> (чат <code>{message.chat.id}</code>)\n"
                    f"Было: {old_body[:800]}\n"
                    f"Стало: {new_body[:800]}"
                ),
            )
        except Exception as exc:
            logger.warning("Failed to notify owner %s on edit: %s", owner_id, exc)

    @router.deleted_business_messages()
    async def on_deleted_business_messages(event: BusinessMessagesDeleted, bot: Bot) -> None:
        conn_id = event.business_connection_id
        logger.info("BIZ_DELETED conn_id=%s chat_id=%s ids=%s", conn_id, event.chat.id, event.message_ids)
        if not conn_id:
            return
        conn = await db.fetchone(
            "SELECT user_id, is_enabled FROM business_connections WHERE business_connection_id = ?",
            (conn_id,),
        )
        if not conn or not conn["is_enabled"]:
            return
        owner_id = int(conn["user_id"])
        owner = await db.ensure_user(owner_id)
        if owner["is_banned"] or not owner["history_consent"]:
            return
        saved_items: list[str] = []
        for mid in event.message_ids:
            row = await db.fetchone(
                """
                SELECT sender, content FROM business_messages
                WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?
                """,
                (conn_id, event.chat.id, mid),
            )
            if row:
                saved_items.append(f"#{mid} ({row['sender'] or '—'}): {row['content'][:300]}")
            else:
                saved_items.append(f"#{mid}: [текст не был сохранён]")
        summary = "; ".join(saved_items)
        now = iso_now()
        await db.execute(
            "INSERT INTO archives (user_id, source, content, created_at) VALUES (?, 'business_delete', ?, ?)",
            (owner_id, f"chat={event.chat.id} {summary}"[:4000], now),
        )
        try:
            await bot.send_message(
                chat_id=owner_id,
                text=(
                    f"🗑 <b>Удалены Business-сообщения</b> (чат <code>{event.chat.id}</code>)\n"
                    + "\n".join(f"• {item}" for item in saved_items[:20])
                ),
            )
        except Exception as exc:
            logger.warning("Failed to notify owner %s on delete: %s", owner_id, exc)

    # 3. КОМАНДЫ И ГЛАВНОЕ МЕНЮ
    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        await state.clear()
        user = await db.ensure_user(
            message.from_user.id, message.from_user.username, message.from_user.full_name
        )
        if user["is_banned"]:
            await message.answer("🚫 Ваш аккаунт заблокирован.")
            return
        await message.answer(
            "Добро пожаловать! Выберите нужный раздел в меню ниже.",
            reply_markup=main_menu_keyboard(user["user_id"]),
        )

    @router.message(Command("menu"))
    async def cmd_menu(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        await state.clear()
        user = await db.ensure_user(
            message.from_user.id, message.from_user.username, message.from_user.full_name
        )
        if user["is_banned"]:
            await message.answer("🚫 Ваш аккаунт заблокирован.")
            return
        await message.answer("Главное меню:", reply_markup=main_menu_keyboard(user["user_id"]))

    async def render_subscription_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
        user = await db.ensure_user(user_id)
        info = get_subscription_info(user)
        auto_renew = bool(user["auto_renew"])
        trial_used = bool(user["trial_used"])
        text = (
            "💎 <b>Моя подписка</b>\n\n"
            f"• Статус: {info['status_text']}\n"
            f"• Дата окончания: {info['until_text']}\n"
            f"• Осталось: {info['remaining_text']}\n"
            f"• Стоимость продления: {SUBSCRIPTION_PRICE_STARS} Stars ({SUBSCRIPTION_DAYS} дней)\n"
            f"• Автопродление: {'включено' if auto_renew else 'отключено'}\n"
            f"• Telegram ID: <code>{user_id}</code>"
        )
        return text, subscription_menu_keyboard(auto_renew, trial_used, info["active"])

    @router.message(F.text == "💎 Моя подписка")
    async def menu_my_sub(message: Message) -> None:
        assert message.from_user is not None
        user = await db.ensure_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
        if user["is_banned"]:
            return
        text, kb = await render_subscription_menu(message.from_user.id)
        await message.answer(text, reply_markup=kb)

    @router.message(F.text == "💳 Купить подписку")
    async def menu_buy_sub(message: Message, bot: Bot) -> None:
        assert message.from_user is not None
        user = await db.ensure_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
        if user["is_banned"]:
            return
        await send_subscription_invoice(bot, message.chat.id, message.from_user.id, is_renewal=False)

    @router.message(F.text == "🔗 Подключить Business")
    async def menu_business(message: Message) -> None:
        assert message.from_user is not None
        user = await db.ensure_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
        if user["is_banned"]:
            return
        conns = await db.fetchall(
            "SELECT business_connection_id, is_enabled, can_reply FROM business_connections WHERE user_id = ?",
            (message.from_user.id,),
        )
        active_cnt = sum(1 for c in conns if c["is_enabled"])
        consent = bool(user["history_consent"])
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Дать согласие на сохранение истории" if not consent else "🚫 Отозвать согласие",
                        callback_data="biz_toggle_consent",
                    )
                ]
            ]
        )
        await message.answer(
            "🔗 <b>Подключение Telegram Business</b>\n\n"
            "1. Откройте Настройки Telegram → Telegram для бизнеса → Чат-боты.\n"
            "2. Выберите этого бота и подтвердите подключение.\n\n"
            f"Активных подключений: <b>{active_cnt}</b>\n"
            f"Согласие на сохранение истории: {'да' if consent else 'нет'}",
            reply_markup=kb,
        )

    @router.message(F.text == "📁 Мой архив")
    async def menu_archive(message: Message) -> None:
        assert message.from_user is not None
        user = await db.ensure_user(message.from_user.id, message.from_user.username, message.from_user.full_name)
        if user["is_banned"]:
            return
        rows = await db.fetchall(
            "SELECT id, source, content, created_at FROM archives WHERE user_id = ? ORDER BY id DESC LIMIT 10",
            (message.from_user.id,),
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="✍️ Добавить запись", callback_data="arch_add")],
                [InlineKeyboardButton(text="🗑 Очистить архив", callback_data="arch_clear")],
            ]
        )
        if not rows:
            await message.answer("📁 Ваш архив пока пуст.", reply_markup=kb)
            return
        lines = ["📁 <b>Последние записи архива:</b>\n"]
        for r in rows:
            lines.append(f"• [{r['source']}] {r['content'][:200]} <i>({format_dt(r['created_at'])})</i>")
        await message.answer("\n".join(lines), reply_markup=kb)

    @router.message(F.text == "📖 Инструкция")
    async def menu_help(message: Message) -> None:
        await message.answer(
            "📖 <b>Инструкция</b>\n\n"
            "• <b>Подписка</b>: доступна бесплатная неделя (1 раз) или подписка на 30 дней за 100 Stars.\n"
            "• <b>Telegram Business</b>: подключите бота в настройках Telegram и при необходимости включите согласие на сохранение истории.\n"
            "• <b>Архив</b>: хранит ваши личные заметки и сохранённые записи (изолированы по ID пользователя)."
        )

    @router.message(F.text == "🆘 Поддержка")
    async def menu_support(message: Message) -> None:
        await message.answer(
            f"🆘 <b>Поддержка</b>\n\nПо вопросам оплаты и работы бота обращайтесь к администратору (ID: <code>{ADMIN_ID}</code>)."
        )

    # 4. CALLBACKS ПОДПИСКИ И АРХИВА
    @router.callback_query(F.data == "back_main")
    async def cb_back_main(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        if isinstance(callback.message, Message):
            await callback.message.answer("Главное меню:", reply_markup=main_menu_keyboard(callback.from_user.id))
        await callback.answer()

    @router.callback_query(F.data == "sub_buy_stars")
    async def cb_sub_buy(callback: CallbackQuery, bot: Bot) -> None:
        user = await db.ensure_user(callback.from_user.id, callback.from_user.username, callback.from_user.full_name)
        if user["is_banned"]:
            await callback.answer("Аккаунт заблокирован", show_alert=True)
            return
        if isinstance(callback.message, Message):
            await send_subscription_invoice(bot, callback.message.chat.id, callback.from_user.id, is_renewal=False)
        await callback.answer()

    @router.callback_query(F.data == "sub_start_trial")
    async def cb_start_trial(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        user = await db.ensure_user(user_id, callback.from_user.username, callback.from_user.full_name)
        if user["is_banned"]:
            await callback.answer("Аккаунт заблокирован", show_alert=True)
            return
        if user["trial_used"]:
            await callback.answer("Пробный период уже был использован.", show_alert=True)
            return
        await db.execute("UPDATE users SET trial_used = 1, updated_at = ? WHERE user_id = ?", (iso_now(), user_id))
        updated = await grant_subscription(db, user_id=user_id, days=TRIAL_DAYS, lifetime=False, sub_type="trial")
        await notify_safe(
            callback.bot,
            db,
            user_id,
            f"trial_activated_{updated['subscription_until']}",
            (
                "🎁 Бесплатная неделя активирована!\n\n"
                f"📅 Срок: {TRIAL_DAYS} дней\n"
                f"📆 Действует до: {format_dt(updated['subscription_until'])}"
            ),
        )
        text, kb = await render_subscription_menu(user_id)
        if isinstance(callback.message, Message):
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer("Пробный период активирован")

    @router.callback_query(F.data == "sub_check")
    async def cb_sub_check(callback: CallbackQuery) -> None:
        text, kb = await render_subscription_menu(callback.from_user.id)
        if isinstance(callback.message, Message):
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer("Статус обновлён")

    @router.callback_query(F.data == "sub_autorenew_off")
    async def cb_autorenew_off(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        await db.execute("UPDATE users SET auto_renew = 0, updated_at = ? WHERE user_id = ?", (iso_now(), user_id))
        await notify_safe(
            callback.bot,
            db,
            user_id,
            f"autorenew_off_{iso_now()[:16]}",
            "⏸ Автоматическое продление подписки отключено.",
        )
        text, kb = await render_subscription_menu(user_id)
        if isinstance(callback.message, Message):
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer("Автопродление отключено")

    @router.callback_query(F.data == "sub_autorenew_on")
    async def cb_autorenew_on(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        await db.execute("UPDATE users SET auto_renew = 1, updated_at = ? WHERE user_id = ?", (iso_now(), user_id))
        text, kb = await render_subscription_menu(user_id)
        if isinstance(callback.message, Message):
            await callback.message.edit_text(text, reply_markup=kb)
        await callback.answer("Автопродление включено")

    @router.callback_query(F.data == "biz_toggle_consent")
    async def cb_biz_consent(callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        user = await db.ensure_user(user_id)
        new_val = 0 if user["history_consent"] else 1
        await db.execute("UPDATE users SET history_consent = ?, updated_at = ? WHERE user_id = ?", (new_val, iso_now(), user_id))
        if isinstance(callback.message, Message):
            await callback.message.answer(
                "✅ Согласие на сохранение истории включено." if new_val else "🚫 Согласие на сохранение истории отозвано."
            )
        await callback.answer()

    @router.callback_query(F.data == "arch_add")
    async def cb_arch_add(callback: CallbackQuery, state: FSMContext) -> None:
        await state.set_state(ArchiveStates.waiting_note)
        if isinstance(callback.message, Message):
            await callback.message.answer("Отправьте текст записи для сохранения в ваш архив:")
        await callback.answer()

    @router.message(ArchiveStates.waiting_note)
    async def process_arch_note(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        text = (message.text or "").strip()
        if not text:
            await message.answer("Отправьте непустой текст.")
            return
        await db.execute(
            "INSERT INTO archives (user_id, source, content, created_at) VALUES (?, 'manual', ?, ?)",
            (message.from_user.id, text[:4000], iso_now()),
        )
        await state.clear()
        await message.answer("✅ Запись сохранена в архив.", reply_markup=main_menu_keyboard(message.from_user.id))

    @router.callback_query(F.data == "arch_clear")
    async def cb_arch_clear(callback: CallbackQuery) -> None:
        await db.execute("DELETE FROM archives WHERE user_id = ?", (callback.from_user.id,))
        if isinstance(callback.message, Message):
            await callback.message.answer("🗑 Архив очищен.")
        await callback.answer()

    # 5. АДМИН-ПАНЕЛЬ (строго ADMIN_ID = 8186302179)
    @router.message(F.text == "👑 Админ-панель")
    async def menu_admin(message: Message) -> None:
        assert message.from_user is not None
        if not is_admin(message.from_user.id):
            await message.answer("⛔ Доступ запрещён.")
            return
        await message.answer("👑 <b>Админ-панель</b>", reply_markup=admin_menu_keyboard())

    async def admin_guard_cb(callback: CallbackQuery) -> bool:
        if not is_admin(callback.from_user.id):
            await callback.answer("⛔ Доступ запрещён", show_alert=True)
            return False
        return True

    @router.callback_query(F.data.startswith("adm_grant_"))
    async def cb_adm_grant(callback: CallbackQuery, state: FSMContext) -> None:
        if not await admin_guard_cb(callback):
            return
        assert callback.data is not None
        mode = callback.data.removeprefix("adm_grant_")
        if mode == "custom":
            await state.set_state(AdminStates.waiting_grant_custom)
            if isinstance(callback.message, Message):
                await callback.message.answer("Введите: <code>USER_ID ДНИ</code> (например: <code>123456789 45</code>)")
            await callback.answer()
            return
        await state.update_data(grant_mode=mode)
        await state.set_state(AdminStates.waiting_grant_custom)
        if isinstance(callback.message, Message):
            await callback.message.answer("Введите <code>USER_ID</code> получателя подписки:")
        await callback.answer()

    @router.message(AdminStates.waiting_grant_custom)
    async def process_adm_grant(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        if not is_admin(message.from_user.id):
            return
        data = await state.get_data()
        mode = data.get("grant_mode", "custom")
        parts = (message.text or "").strip().split()
        try:
            if mode == "custom":
                if len(parts) != 2:
                    raise ValueError
                target_id, days = int(parts[0]), int(parts[1])
                if days <= 0:
                    raise ValueError
                row = await grant_subscription(db, target_id, days=days, lifetime=False, sub_type="paid")
            elif mode == "life":
                target_id = int(parts[0])
                row = await grant_subscription(db, target_id, days=None, lifetime=True, sub_type="lifetime")
            else:
                days = int(mode)
                target_id = int(parts[0])
                row = await grant_subscription(db, target_id, days=days, lifetime=False, sub_type="paid")
        except Exception:
            await message.answer("❌ Неверный формат. Повторите ввод.")
            return
        await state.clear()
        await message.answer(
            f"✅ Подписка выдана пользователю <code>{target_id}</code>. До: {format_dt(row['subscription_until']) if not row['is_lifetime'] else 'Бессрочно'}.",
            reply_markup=admin_menu_keyboard(),
        )

    @router.callback_query(F.data == "adm_revoke")
    async def cb_adm_revoke(callback: CallbackQuery, state: FSMContext) -> None:
        if not await admin_guard_cb(callback):
            return
        await state.set_state(AdminStates.waiting_revoke_id)
        if isinstance(callback.message, Message):
            await callback.message.answer("Введите <code>USER_ID</code> для отзыва подписки:")
        await callback.answer()

    @router.message(AdminStates.waiting_revoke_id)
    async def process_adm_revoke(message: Message, state: FSMContext) -> None:
        assert message.from_user is not None
        if not is_admin(message.from_user.id):
            return
        try:
            target_id = int((message.text or "").strip())
        except ValueError:
            await message.answer("❌ Укажите числовой USER_ID.")
            return
        await db.execute(
            "UPDATE users SET is_lifetime = 0, subscription_until = NULL, subscription_type = 'none', updated_at = ? WHERE user_id = ?",
            (iso_now(), target_id),
        )
        await state.clear()
        await message.answer(f"🗑 Подписка у <code>{target_id}</code> отозвана.", reply_markup=admin_menu_keyboard())

    @router.callback_query(F.data == "adm_active")
    async def cb_adm_active(callback: CallbackQuery) -> None:
        if not await admin_guard_cb(callback):
            return
        rows = await db.fetchall("SELECT * FROM users")
        active = [r for r in rows if get_subscription_info(r)["active"]]
        if isinstance(callback.message, Message):
            if not active:
                await callback.message.answer("Активных подписок нет.")
            else:
                lines = [f"📋 <b>Активные подписки ({len(active)}):</b>"]
                for r in active[:30]:
                    info = get_subscription_info(r)
                    lines.append(f"• <code>{r['user_id']}</code> (@{r['username'] or '—'}) — {info['until_text']}")
                await callback.message.answer("\n".join(lines))
        await callback.answer()

    @router.callback_query(F.data == "adm_users")
    async def cb_adm_users(callback: CallbackQuery) -> None:
        if not await admin_guard_cb(callback):
            return
        rows = await db.fetchall("SELECT user_id, username, is_banned FROM users ORDER BY updated_at DESC LIMIT 30")
        lines = [f"👥 <b>Пользователи (последние {len(rows)}):</b>"]
        for r in rows:
            ban_mark = " 🚫" if r["is_banned"] else ""
            lines.append(f"• <code>{r['user_id']}</code> @{r['username'] or '—'}{ban_mark}")
        if isinstance(callback.message, Message):
            await callback.message.answer("\n".join(lines))
        await callback.answer()

    @router.callback_query(F.data == "adm_stats")
    async def cb_adm_stats(callback: CallbackQuery) -> None:
        if not await admin_guard_cb(callback):
            return
        rows = await db.fetchall("SELECT * FROM users")
        total_users = len(rows)
        banned = sum(1 for r in rows if r["is_banned"])
        active_rows = [r for r in rows if get_subscription_info(r)["active"]]
        trial_cnt = sum(1 for r in active_rows if r["subscription_type"] == "trial")
        paid_cnt = sum(1 for r in active_rows if r["subscription_type"] in ("paid", "lifetime"))
        pay_row = await db.fetchone("SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_stars), 0) AS total FROM payments")
        if isinstance(callback.message, Message) and pay_row:
            await callback.message.answer(
                "📊 <b>Статистика</b>\n\n"
                f"• Всего пользователей: {total_users}\n"
                f"• Заблокировано: {banned}\n"
                f"• Активных подписок: {len(active_rows)}\n"
                f"• Пробных активных: {trial_cnt}\n"
                f"• Платных/бессрочных активных: {paid_cnt}\n"
                f"• Оплат: {pay_row['cnt']} (на {pay_row['total']} Stars)"
            )
        await callback.answer()

    @router.callback_query(F.data == "adm_broadcast")
    async def cb_adm_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
        if not await admin_guard_cb(callback):
            return
        await state.set_state(AdminStates.waiting_broadcast)
        if isinstance(callback.message, Message):
            await callback.message.answer("Введите текст массовой рассылки:")
        await callback.answer()

    @router.message(AdminStates.waiting_broadcast)
    async def process_adm_broadcast(message: Message, state: FSMContext, bot: Bot) -> None:
        assert message.from_user is not None
        if not is_admin(message.from_user.id):
            return
        text = (message.text or "").strip()
        await state.clear()
        rows = await db.fetchall("SELECT user_id FROM users WHERE is_banned = 0")
        sent = 0
        failed = 0
        for r in rows:
            try:
                await bot.send_message(chat_id=int(r["user_id"]), text=text)
                sent += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed += 1
        await message.answer(f"📣 Рассылка завершена. Доставлено: {sent}, ошибок: {failed}.", reply_markup=admin_menu_keyboard())

    @router.callback_query(F.data == "adm_ban")
    async def cb_adm_ban(callback: CallbackQuery, state: FSMContext) -> None:
        if not await admin_guard_cb(callback):
            return
        await state.set_state(AdminStates.waiting_ban_id)
        if isinstance(callback.message, Message):
            await callback.message.answer("Введите <code>USER_ID</code> для блокировки:")
        await callback.answer()

    @router.message(AdminStates.waiting_ban_id)
    async def process_adm_ban(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        try:
            target_id = int((message.text or "").strip())
        except ValueError:
            await message.answer("❌ Неверный ID.")
            return
        await db.execute("UPDATE users SET is_banned = 1, updated_at = ? WHERE user_id = ?", (iso_now(), target_id))
        await state.clear()
        await message.answer(f"🚫 Пользователь <code>{target_id}</code> заблокирован.", reply_markup=admin_menu_keyboard())

    @router.callback_query(F.data == "adm_unban")
    async def cb_adm_unban(callback: CallbackQuery, state: FSMContext) -> None:
        if not await admin_guard_cb(callback):
            return
        await state.set_state(AdminStates.waiting_unban_id)
        if isinstance(callback.message, Message):
            await callback.message.answer("Введите <code>USER_ID</code> для разблокировки:")
        await callback.answer()

    @router.message(AdminStates.waiting_unban_id)
    async def process_adm_unban(message: Message, state: FSMContext) -> None:
        if not message.from_user or not is_admin(message.from_user.id):
            return
        try:
            target_id = int((message.text or "").strip())
        except ValueError:
            await message.answer("❌ Неверный ID.")
            return
        await db.execute("UPDATE users SET is_banned = 0, updated_at = ? WHERE user_id = ?", (iso_now(), target_id))
        await state.clear()
        await message.answer(f"✅ Пользователь <code>{target_id}</code> разблокирован.", reply_markup=admin_menu_keyboard())

    @router.callback_query(F.data == "adm_stars_balance")
    async def cb_adm_stars(callback: CallbackQuery, bot: Bot) -> None:
        if not await admin_guard_cb(callback):
            return
        total_from_db = await db.fetchone("SELECT COALESCE(SUM(amount_stars), 0) AS s FROM payments")
        db_sum = int(total_from_db["s"]) if total_from_db else 0
        try:
            txs = await bot.get_star_transactions(limit=20)
            tx_count = len(getattr(txs, "transactions", []) or [])
            api_note = f"Записей в getStarTransactions (последние 20): {tx_count}"
        except Exception as exc:
            api_note = f"getStarTransactions недоступен/ошибка: {exc}"
        if isinstance(callback.message, Message):
            await callback.message.answer(
                f"⭐️ <b>Баланс / транзакции Stars</b>\n\n"
                f"• Учтено в БД бота: {db_sum} Stars\n"
                f"• {api_note}"
            )
        await callback.answer()

    @router.callback_query(F.data == "adm_payments")
    async def cb_adm_payments(callback: CallbackQuery) -> None:
        if not await admin_guard_cb(callback):
            return
        rows = await db.fetchall("SELECT * FROM payments ORDER BY id DESC LIMIT 15")
        if isinstance(callback.message, Message):
            if not rows:
                await callback.message.answer("История платежей пуста.")
            else:
                lines = ["🧾 <b>Последние платежи:</b>"]
                for r in rows:
                    lines.append(
                        f"• <code>{r['user_id']}</code> (@{r['username'] or '—'}) — {r['amount_stars']} Stars "
                        f"({r['payment_type']}, <code>{r['telegram_payment_charge_id'][:14]}…</code>)"
                    )
                await callback.message.answer("\n".join(lines))
        await callback.answer()

    return router


async def main() -> None:
    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

    data_dir = os.getenv("DATA_DIR", "./data").strip()
    db_path = os.path.join(data_dir, "bot.db")
    db = Database(db_path)

    bot = Bot(
        token=bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(build_router(db))

    watcher_task = asyncio.create_task(subscription_watcher_loop(bot, db))
    try:
        allowed = dp.resolve_used_update_types()
        logger.info("Starting polling with DB at %s; allowed_updates=%s", db_path, allowed)
        await dp.start_polling(
            bot,
            allowed_updates=allowed,
        )
    finally:
        watcher_task.cancel()
        await asyncio.gather(watcher_task, return_exceptions=True)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
