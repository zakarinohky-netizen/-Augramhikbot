"""Telegram Business. Python 3.12+, один процесс на базу данных.

Render → Web Service, один экземпляр с постоянным диском /var/data.
Build Command: pip install -r requirements.txt
Start Command: python main.py
BOT_TOKEN — секрет из @BotFather. DATA_DIR=/var/data
Включите Business Mode в @BotFather. Администратор должен отправить /start.
База business.sqlite3 создаётся автоматически. Не публикуйте её и токен.
"""

import asyncio
import logging
import os
import secrets
import sqlite3
import time
from datetime import datetime
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    InlineKeyboardButton as Button,
    InlineKeyboardMarkup as Markup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    LabeledPrice,
    Message,
)
from aiogram.exceptions import (
    TelegramConflictError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramNetworkError,
    TelegramServerError,
)

ADMIN = 8186302179
DAY = 86400
PERIOD = 30 * DAY
PRICE = 100
KYIV = ZoneInfo("Europe/Kyiv")
os.umask(0o077)
folder = Path(os.getenv("DATA_DIR") or "./data")
folder.mkdir(parents=True, exist_ok=True)
db = sqlite3.connect(folder / "business.sqlite3", timeout=5)
db.row_factory = sqlite3.Row
sql = db.execute
db.executescript("""
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA secure_delete=ON;
CREATE TABLE IF NOT EXISTS users(
 uid INTEGER PRIMARY KEY,name TEXT,username TEXT,started INTEGER,trial INTEGER DEFAULT 0,
 gift INTEGER DEFAULT 0,blocked INTEGER DEFAULT 0,mode TEXT DEFAULT '',state TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS connections(cid TEXT PRIMARY KEY,uid INTEGER,enabled INTEGER);
CREATE TABLE IF NOT EXISTS consent(
 token TEXT PRIMARY KEY,cid TEXT,owner INTEGER,peer INTEGER,created INTEGER,accepted INTEGER,revoked INTEGER);
CREATE INDEX IF NOT EXISTS partners ON consent(cid,peer,revoked);
CREATE TABLE IF NOT EXISTS history(token TEXT,mid INTEGER,author INTEGER,name TEXT,username TEXT,
 sent INTEGER,body TEXT, PRIMARY KEY(token,mid));
CREATE TABLE IF NOT EXISTS files(id INTEGER PRIMARY KEY AUTOINCREMENT,uid INTEGER,mid INTEGER,
 kind TEXT,fid TEXT,label TEXT,created INTEGER,UNIQUE(uid,mid));
CREATE TABLE IF NOT EXISTS cleanup(uid INTEGER,mid INTEGER,due INTEGER,PRIMARY KEY(uid,mid));
CREATE TABLE IF NOT EXISTS orders(payload TEXT PRIMARY KEY,uid INTEGER,created INTEGER,
 checkout TEXT,locked INTEGER DEFAULT 0,root TEXT,auto INTEGER DEFAULT 1,closed INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS buyers ON orders(uid);
CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY AUTOINCREMENT,charge TEXT UNIQUE,
 uid INTEGER,payload TEXT,amount INTEGER,paid INTEGER,expires INTEGER,first INTEGER,refunded INTEGER DEFAULT 0,revoked INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS subscribers ON payments(uid,expires);
CREATE TABLE IF NOT EXISTS notices(key TEXT PRIMARY KEY,uid INTEGER,body TEXT,action TEXT,
 due INTEGER,sent INTEGER DEFAULT 0,scope TEXT,attempts INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS pending ON notices(sent,due);
CREATE TABLE IF NOT EXISTS processed(id INTEGER PRIMARY KEY,stamp INTEGER);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);
""")
dp = Dispatcher()
bot: Bot
handle = ""


def now():
    return int(time.time())


def date(t):
    return (
        datetime.fromtimestamp(t, KYIV).strftime("%d.%m.%Y %H:%M:%S")
        if t
        else "нет данных"
    )


def one(q, *a):
    return sql(q, a).fetchone()


def rows(q, *a):
    return sql(q, a).fetchall()


def user(u):
    return one("SELECT * FROM users WHERE uid=?", u)


def paid(u):
    return one(
        """SELECT p.*,o.root,o.auto FROM payments p JOIN orders o USING(payload)
 WHERE p.uid=? AND refunded=0 AND revoked=0 ORDER BY expires DESC LIMIT 1""",
        u,
    )


def ends(u):
    r = user(u)
    if u == ADMIN:
        return 10**12
    if not r or r["blocked"]:
        return 0
    p = paid(u)
    return max(r["trial"], r["gift"], p["expires"] if p else 0)


def active(u):
    return ends(u) > now()


def entitle(u):
    r = user(u)
    if u == ADMIN:
        return "Администратор"
    if r["blocked"]:
        return "Заблокирован"
    if not active(u):
        return "Доступ закончился"
    if r["gift"] == 10**12:
        return "Бессрочная"
    p = paid(u)
    if p and p["expires"] > now():
        return "Платная"
    return "Подарочная" if r["gift"] > now() else "Пробная"


def queue(u, body, key=None, action="", scope=None):
    sql(
        "INSERT OR IGNORE INTO notices(key,uid,body,action,due,scope) VALUES(?,?,?,?,?,?)",
        (key or secrets.token_hex(16), u, body, action, now(), scope),
    )


def inline(*pairs):
    return Markup(
        inline_keyboard=[
            [
                (
                    Button(text=s, url=a)
                    if a.startswith(("https://", "tg://"))
                    else Button(text=s, callback_data=a)
                )
            ]
            for s, a in [
                (
                    s,
                    {
                        "buy": "stars_buy",
                        "status": "stars_status",
                        "off": "stars_cancel",
                        "on": "stars_resume",
                    }.get(a, a),
                )
                for s, a in pairs
            ]
        ]
    )


MENU = [
    "🔗 Подключить Business",
    "💎 Моя подписка",
    "💳 Купить подписку",
    "📁 Мой архив",
    "📖 Инструкция",
    "🆘 Поддержка",
    "👑 Админ-панель",
]


def menu(u):
    keys = MENU if u == ADMIN else MENU[:-1]
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=x) for x in keys[i : i + 2]]
            for i in range(0, len(keys), 2)
        ],
        resize_keyboard=True,
    )


async def say(u, s, k=None, html=False):
    return await bot.send_message(
        chat_id=u,
        text=s,
        reply_markup=k,
        parse_mode="HTML" if html else None,
        disable_web_page_preview=True,
    )


BACK = ("🔙 Назад", "home")
BUY = ("⭐ Оформить подписку — 100 Stars", "buy")
RENEW = ("⭐ Продлить подписку", "buy")
TARIFF = "⭐ 100 Stars за 30 дней. Автопродление каждые 30 дней до отмены."


async def status(u):
    p = paid(u)
    end = ends(u)
    auto = "нет активной оплаты"
    keys = []
    if p and p["expires"] > now():
        auto = "включено по данным бота" if p["auto"] else "отключено ботом"
        keys.append(
            ("❌ Отключить автопродление", "off")
            if p["auto"]
            else ("🔄 Включить автопродление", "on")
        )
    elif end < 10**12 and not user(u)["blocked"]:
        keys.append(BUY)
    hours = max(0, end - now()) // 3600
    until = (
        "бессрочно"
        if end == 10**12
        else f"{date(end)}\nОсталось {hours//24} дн. {hours%24} ч."
    )
    await say(
        u,
        f"💎 {entitle(u)}\nID {u}\nДоступ до {until}\n⭐ 100 Stars за 30 дней\n🔄 Автопродление — {auto}\nВремя по Киеву. Фактический статус проверьте в Telegram → Мои звёзды → Подписки.",
        inline(*keys, ("📅 Проверить подписку", "status"), BACK),
    )


async def buy(u):
    p = paid(u)
    if ends(u) == 10**12 or user(u)["blocked"] or (p and p["expires"] > now()):
        return await status(u)
    if one("SELECT 1 FROM orders WHERE uid=? AND locked>? AND root IS NULL", u, now()):
        return await say(
            u, "Уже есть платёж в обработке. Проверьте подписку через несколько минут."
        )
    payload = f"premium:{u}:{secrets.token_hex(12)}"
    url = await bot.create_invoice_link(
        title="Business • 30 дней",
        description=TARIFF,
        payload=payload,
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label="30 дней", amount=PRICE)],
        subscription_period=PERIOD,
    )
    with db:
        sql("UPDATE orders SET closed=1 WHERE uid=? AND root IS NULL", (u,))
        sql(
            "INSERT INTO orders(payload,uid,created) VALUES(?,?,?)", (payload, u, now())
        )
    await say(
        u,
        TARIFF
        + "\nСрок начинается сразу. Пробные и подарочные дни могут совпасть с платными. Ссылка действует 30 минут до начала оплаты. Условия /terms, помощь /paysupport.",
        inline(("⭐ Оплатить 100 Stars", url), BACK),
    )


@dp.pre_checkout_query()
async def checkout(q):
    u = q.from_user.id
    o = one("SELECT * FROM orders WHERE payload=? AND uid=?", q.invoice_payload, u)
    p = paid(u)
    ok = bool(
        o
        and user(u)
        and not user(u)["blocked"]
        and ends(u) < 10**12
        and q.currency == "XTR"
        and q.total_amount == PRICE
        and not o["closed"]
        and not o["root"]
        and o["created"] >= now() - 1800
        and (not o["checkout"] or o["checkout"] == q.id)
        and (not p or p["expires"] <= now())
        and not one(
            "SELECT 1 FROM orders WHERE uid=? AND payload<>? AND root IS NULL AND locked>?",
            u,
            o["payload"],
            now(),
        )
    )
    if ok:
        with db:
            sql(
                "UPDATE orders SET checkout=?,locked=? WHERE payload=?",
                (q.id, now() + 1800, o["payload"]),
            )
    await bot.answer_pre_checkout_query(
        pre_checkout_query_id=q.id,
        ok=ok,
        error_message=(
            None
            if ok
            else "Счёт недействителен или подписка уже оформлена. Проверьте /start."
        ),
        request_timeout=6,
    )


@dp.message(F.successful_payment)
async def success(m):
    p = m.successful_payment
    u = m.chat.id
    charge = p.telegram_payment_charge_id
    o = one("SELECT * FROM orders WHERE payload=? AND uid=?", p.invoice_payload, u)
    if one("SELECT 1 FROM payments WHERE charge=?", charge):
        return
    with db:
        if not (
            m.chat.type == "private"
            and m.from_user
            and m.from_user.id == u
            and o
            and o["checkout"]
            and charge
            and p.currency == "XTR"
            and p.total_amount == PRICE
            and p.is_recurring
            and p.subscription_expiration_date
        ):
            queue(
                ADMIN,
                f"⚠️ Требуется проверка платежа {charge} пользователя {u}.",
                f"review:{charge}",
            )
            queue(u, "Платёж требует проверки. Напишите /paysupport.", f"help:{charge}")
            return
        first = bool(p.is_first_recurring)
        expiry = int(p.subscription_expiration_date)
        prev = paid(u)
        duplicate = bool(
            (first and o["root"])
            or (
                prev
                and prev["expires"] > int(m.date.timestamp())
                and prev["payload"] != o["payload"]
            )
        )
        sql(
            "INSERT INTO payments(charge,uid,payload,amount,paid,expires,first,revoked) VALUES(?,?,?,?,?,?,?,?)",
            (
                charge,
                u,
                o["payload"],
                PRICE,
                int(m.date.timestamp()),
                expiry,
                first,
                duplicate,
            ),
        )
        if not duplicate:
            sql(
                "UPDATE orders SET root=coalesce(root,?),locked=0,auto=1 WHERE payload=?",
                (charge, o["payload"]),
            )
        ident = (
            "@" + m.from_user.username
            if m.from_user.username
            else m.from_user.full_name
        )
        kind = "первая оплата" if first else "продление"
        queue(
            ADMIN,
            f"💰 НОВАЯ ОПЛАТА ПОДПИСКИ\n\n👤 Пользователь: {ident}\n🆔 ID: {u}\n⭐ Получено: 100 Stars\n📅 Срок: 30 дней\n🔄 Тип: {kind}\nПлатёж №{sql('SELECT last_insert_rowid()').fetchone()[0]}"
            + ("\n⚠️ Дубликат. Проверьте и верните платёж." if duplicate else ""),
            f"admin:{charge}",
        )
        if duplicate:
            queue(
                u,
                "Обнаружена повторная оплата. Администратор уведомлён. Проверьте подписки Telegram и обратитесь в /paysupport.",
            )
        else:
            action = "оформлена" if first else "автоматически продлена"
            queue(
                u,
                f"🎉 Ваша подписка успешно {action}!\n⭐ Оплачено: 100 Stars\n📅 Срок: 30 дней, до {date(expiry)}\n🔄 Автоматическое продление включено."
                + (
                    "\nДоступ заблокирован. Свяжитесь с поддержкой."
                    if user(u)["blocked"]
                    else ""
                ),
                f"paid:{charge}",
            )


def refund(charge):
    p = one("SELECT * FROM payments WHERE charge=?", charge)
    if not p or p["refunded"]:
        return
    with db:
        sql("UPDATE payments SET refunded=? WHERE charge=?", (now(), charge))
        for target in (p["uid"], ADMIN):
            queue(
                target,
                f"↩️ Возврат 100 Stars по платежу №{p['id']}. Доступ за этот период снят. Проверьте автопродление в Telegram.",
                f"refund:{charge}:{target}",
            )


@dp.message(F.refunded_payment)
async def returned(m):
    p = m.refunded_payment
    if (
        p.currency == "XTR"
        and p.total_amount == PRICE
        and one(
            "SELECT 1 FROM payments WHERE charge=? AND payload=? AND uid=?",
            p.telegram_payment_charge_id,
            p.invoice_payload,
            m.chat.id,
        )
    ):
        refund(p.telegram_payment_charge_id)
    else:
        with db:
            queue(
                ADMIN,
                f"Неопознанный возврат {p.telegram_payment_charge_id}. Проверьте операции Stars.",
            )


async def toggle(u, enable):
    p = paid(u)
    if not p or p["expires"] <= now() or bool(p["auto"]) == enable:
        return
    if enable and user(u)["blocked"]:
        return
    await bot.edit_user_star_subscription(
        user_id=u, telegram_payment_charge_id=p["root"], is_canceled=not enable
    )
    with db:
        sql("UPDATE orders SET auto=? WHERE payload=?", (enable, p["payload"]))
        queue(
            u,
            (
                "🔄 Telegram разрешил повторное включение. Подтвердите его в разделе подписок Telegram."
                if enable
                else "❌ Автопродление отключено."
            )
            + f" Оплачено до {date(p['expires'])}.",
        )


POLICY = """Журнал личного чата хранит текст, подписи, имя, username, ID и время до 30 дней на сервере бота. Владелец Business получит в личку предыдущую и новую версии при изменении, последнюю версию при удалении. Медиа из чата не сохраняются. Обе стороны могут отозвать согласие через /consents. Журнал и очередь этого чата будут очищены. Уже доставленные уведомления останутся у получателя."""
HELP = """1. Откройте настройки Telegram → Telegram Business → Чат-боты и добавьте этого бота. Выберите личные чаты.
2. В нужном чате отправьте /journal со своего Business-аккаунта. Или здесь отправьте /invite 123456 с ID собеседника.
3. Прочитайте условия, подтвердите и передайте ссылку собеседнику. Он должен открыть её, нажать «Старт» и согласиться. Ссылка на 24 часа.
4. Управляйте журналами через /consents. Уведомления приходят только владельцу. Для архива отправьте обычный файл прямо сюда.
/privacy — данные и сроки
/terms — условия оплаты
/paysupport — помощь по платежам"""


def revoke(t):
    sql("UPDATE consent SET revoked=? WHERE token=? AND revoked IS NULL", (now(), t))
    sql("DELETE FROM history WHERE token=?", (t,))
    sql("DELETE FROM notices WHERE scope=? AND sent=0", (t,))


def connection(u):
    return one("SELECT * FROM connections WHERE uid=? AND enabled=1", u)


@dp.business_connection()
async def connect(c):
    u = c.user.id
    with db:
        old = one("SELECT * FROM connections WHERE cid=?", c.id)
        if old and old["uid"] != u:
            return
        if c.is_enabled:
            sql("UPDATE connections SET enabled=0 WHERE uid=?", (u,))
        sql("INSERT OR REPLACE INTO connections VALUES(?,?,?)", (c.id, u, c.is_enabled))
        for r in rows(
            "SELECT token FROM consent WHERE owner=? AND revoked IS NULL AND cid IN (SELECT cid FROM connections WHERE enabled=0)",
            u,
        ):
            revoke(r["token"])
        if user(u) and (not old or old["enabled"] != c.is_enabled):
            queue(
                u,
                (
                    "✅ Business подключён. /help"
                    if c.is_enabled
                    else "Business отключён. Журналы подключения удалены."
                ),
            )


async def invite(u, v, confirm=False, cid=None):
    c = connection(u)
    if not c or not active(u):
        return await say(u, "Нужны подключение Business и активная подписка.")
    if not 0 < v < 2**52 or v == u:
        return await say(u, "Укажите ID другого пользователя.")
    if cid and cid != c["cid"]:
        return await say(u, "Подключение изменилось. Создайте приглашение заново.")
    if not confirm:
        return await say(
            u,
            f"Владелец {u}, собеседник {v}.\n" + POLICY,
            inline(("Согласен, создать ссылку", f"invite:{v}"), BACK),
        )
    r = one(
        "SELECT * FROM consent WHERE cid=? AND peer=? AND revoked IS NULL", c["cid"], v
    )
    if r and r["accepted"]:
        return await say(u, "Журнал уже включён. /consents")
    t = secrets.token_urlsafe(16)
    with db:
        if r:
            revoke(r["token"])
        sql(
            "INSERT INTO consent(token,cid,owner,peer,created) VALUES(?,?,?,?,?)",
            (t, c["cid"], u, v, now()),
        )
    await say(
        u,
        f"Отправьте ссылку только собеседнику {v}.\nhttps://t.me/{handle}?start=log_{t}",
    )


async def consent(u, t, accept=False):
    r = one(
        "SELECT * FROM consent JOIN connections USING(cid) WHERE token=? AND peer=? AND revoked IS NULL AND enabled=1 AND created>?",
        t,
        u,
        now() - DAY,
    )
    if not r or r["accepted"] or not active(r["owner"]):
        return await say(u, "Приглашение недоступно или уже использовано. /consents")
    owner = r["owner"]
    if not accept:
        return await say(
            u,
            f"Владелец Business {user(owner)['name']} (ID {owner}) предлагает вести журнал вашей переписки с ним.\n"
            + POLICY,
            inline(("Согласен на сохранение", "yes:" + t), ("Отказаться", "stop:" + t)),
        )
    with db:
        sql("UPDATE consent SET accepted=? WHERE token=?", (now(), t))
        queue(owner, f"✅ Собеседник {u} согласился. Журнал включён. /consents")
    await say(u, "Журнал включён. Отозвать согласие можно через /consents.")


async def agreements(u, page=0):
    data = rows(
        "SELECT * FROM consent WHERE (owner=? OR peer=?) AND revoked IS NULL AND (accepted IS NOT NULL OR created>?) ORDER BY created DESC LIMIT 9 OFFSET ?",
        u,
        u,
        now() - DAY,
        page * 8,
    )
    keys = [
        (
            f"Отозвать • {r['peer'] if u==r['owner'] else r['owner']} • {'активно' if r['accepted'] else 'ожидание'}",
            "stop:" + r["token"],
        )
        for r in data[:8]
    ]
    if len(data) > 8:
        keys.append(("Далее", f"list:{page+1}"))
    await say(
        u, "Согласия и приглашения" if data else "Нет согласий.", inline(*keys, BACK)
    )


def allowed(m):
    if (
        m.has_protected_content
        or m.paid_media
        or m.is_paid_post
        or m.guest_query_id
        or m.message_auto_delete_timer_changed
    ):
        return False

    def restricted(x):
        if isinstance(x, dict):
            return any(
                (
                    key
                    in (
                        "ttl_seconds",
                        "ttl",
                        "view_once",
                        "is_view_once",
                        "self_destruct_time",
                        "message_auto_delete_time",
                        "has_protected_content",
                        "is_ephemeral",
                    )
                    and value
                )
                or restricted(value)
                for key, value in x.items()
            )
        if isinstance(x, list):
            return any(map(restricted, x))
        return False

    return not restricted(m.model_dump(exclude_none=True))


def identity(a, n, w):
    if not a:
        return "Автор неизвестен"
    return f"""{"@"+escape(w) if w else "Без username"} (<a href="tg://user?id={a}">{escape(n or str(a))}</a>)\n[{a}]"""


def journal(cid, v):
    return one(
        """SELECT * FROM consent JOIN connections USING(cid) WHERE cid=? AND peer=? AND accepted IS NOT NULL AND revoked IS NULL AND enabled=1 AND owner=uid""",
        cid,
        v,
    )


def quote(s):
    s = s or "Текст недоступен"
    part = s.encode("utf-16-le")[:3300].decode("utf-16-le", errors="ignore")
    return "<blockquote>" + escape(part + ("…" if part != s else "")) + "</blockquote>"


@dp.business_message()
@dp.edited_business_message()
async def business(m, event_update):
    cid = m.business_connection_id
    v = m.chat.id
    c = one("SELECT * FROM connections WHERE cid=? AND enabled=1", cid)
    if (
        not c
        or m.chat.type != "private"
        or not m.from_user
        or m.from_user.id not in (v, c["uid"])
        or m.sender_business_bot
    ):
        return
    u = c["uid"]
    edit = event_update.edited_business_message is not None
    if not edit and m.text == "/journal" and m.from_user.id == u and active(u):
        return await invite(u, v)
    r = journal(cid, v)
    if not r:
        return
    t = r["token"]
    mid = m.message_id
    old = one("SELECT * FROM history WHERE token=? AND mid=?", t, mid)
    sent = int(m.date.timestamp())
    if (
        not active(u)
        or not allowed(m)
        or sent <= r["accepted"]
        or sent <= now() - PERIOD
    ):
        with db:
            sql("DELETE FROM history WHERE token=? AND mid=?", (t, mid))
        return
    a = m.from_user
    body = m.text or m.caption
    if not body and m.content_type not in (
        "photo",
        "audio",
        "video",
        "voice",
        "document",
        "animation",
        "video_note",
    ):
        return
    with db:
        if edit and (not old or old["body"] != body):
            stamp = date(m.edit_date) if m.edit_date else "нет данных"
            queue(
                u,
                f"{identity(a.id,a.full_name,a.username)} изменил(а) сообщение:\n\n🕒 Отправлено: {date(sent)}\n✏️ Изменено: {stamp}\n\nOld:\n{quote(old['body'] if old else None)}\n\nNew:\n{quote(body)}\n\n@{handle}",
                f"edit:{event_update.update_id}:{t}",
                scope=t,
            )
        sql(
            "INSERT OR REPLACE INTO history VALUES(?,?,?,?,?,?,?)",
            (t, mid, a.id, a.full_name, a.username, sent, body),
        )


@dp.deleted_business_messages()
async def deleted(d):
    stamp = now()
    r = journal(d.business_connection_id, d.chat.id)
    if not r:
        return
    t = r["token"]
    with db:
        for mid in d.message_ids:
            p = one(
                "SELECT * FROM history WHERE token=? AND mid=? AND sent>?",
                t,
                mid,
                stamp - PERIOD,
            )
            sql("DELETE FROM history WHERE token=? AND mid=?", (t, mid))
            if not active(r["owner"]):
                continue
            who = (
                identity(p["author"], p["name"], p["username"])
                if p
                else "Автор неизвестен"
            )
            queue(
                r["owner"],
                f"{who}\n\n🗑 Сообщение удалено\nЧат ID {d.chat.id} • №{mid}\n🕒 Отправлено: {date(p['sent'] if p else None)}\n🗑 Событие получено: {date(stamp)}\n\nDeleted:\n{quote(p['body'] if p else None)}\n\n@{handle}",
                f"del:{t}:{mid}",
                scope=t,
            )


MEDIA = {
    "photo": "Фото",
    "video": "Видео",
    "animation": "GIF",
    "voice": "Голосовое",
    "video_note": "Кружок",
    "audio": "Аудио",
    "document": "Документ",
}


async def archive(u, page=0):
    data = rows(
        "SELECT * FROM files WHERE uid=? ORDER BY id DESC LIMIT 9 OFFSET ?", u, page * 8
    )
    keys = [
        (f"#{x['id']} {x['label'][:32]} • {date(x['created'])}", f"file:{x['id']}")
        for x in data[:8]
    ]
    if page:
        keys.append(("←", f"archive:{page-1}"))
    if len(data) > 8:
        keys.append(("→", f"archive:{page+1}"))
    await say(
        u,
        "📁 Отправьте мне файл напрямую. Хранятся ссылки Telegram (file_id). Удаление копии через 30 секунд не удаляет запись архива.",
        inline(*keys, BACK),
    )


async def file_action(u, action, i):
    x = one("SELECT * FROM files WHERE uid=? AND id=?", u, i)
    if not x:
        return await say(u, "Запись не найдена.")
    kind = x["kind"]
    visual = kind in ("photo", "video", "animation")
    if action == "file":
        return await say(
            u,
            x["label"],
            inline(
                ("Открыть", f"send:{i}"),
                (
                    "🙈 Спойлер • 30 с" if visual else "⏱ Без спойлера • 30 с",
                    f"temp:{i}",
                ),
                ("Удалить из архива", f"erase:{i}"),
                ("К архиву", "archive:0"),
            ),
        )
    if action == "erase":
        with db:
            sql("DELETE FROM files WHERE id=? AND uid=?", (i, u))
        return await archive(u)
    temp = action == "temp"
    kw = {kind: x["fid"], "protect_content": temp}
    if visual:
        kw["has_spoiler"] = temp
    msg = await getattr(bot, "send_" + kind)(chat_id=u, **kw)
    if temp:
        with db:
            sql(
                "INSERT OR IGNORE INTO cleanup VALUES(?,?,?)",
                (u, msg.message_id, now() + 30),
            )


def purchase_keyboard():
    return Markup(
        inline_keyboard=[
            [
                Button(
                    text="⭐ Оформить подписку — 100 Stars",
                    callback_data="stars_buy",
                )
            ],
            [
                Button(
                    text="📅 Проверить подписку",
                    callback_data="stars_status",
                )
            ],
        ]
    )


ADMIN_KEYS = {
    "give": "🎁 Выдать доступ",
    "take": "Отобрать доступ",
    "block": "Заблокировать",
    "unblock": "Разблокировать",
    "active": "Активные подписки",
    "users": "Пользователи",
    "stats": "📊 Статистика",
    "cast": "📢 Рассылка",
    "balance": "⭐ Баланс",
    "payments": "Платежи",
    "refund": "Вернуть платёж",
    "answer": "Ответить пользователю",
}


def state(u, mode="", value=""):
    with db:
        sql("UPDATE users SET mode=?,state=? WHERE uid=?", (mode, str(value), u))


async def panel(u):
    if u != ADMIN:
        return
    state(u)
    await say(
        u,
        "👑 Админ-панель",
        inline(*[(s, "a:" + k) for k, s in ADMIN_KEYS.items()], BACK),
    )


async def admin(u, cmd, arg="0"):
    if u != ADMIN:
        return
    state(u)
    if cmd == "balance":
        amount = await bot.get_my_star_balance()
        return await say(
            u,
            f"Баланс бота {amount.amount} ⭐ и {amount.nanostar_amount or 0} нанозвёзд.",
        )
    if cmd in ("active", "users", "stats"):
        data = rows(
            """SELECT u.*,coalesce(p.until,0) AS until FROM users u LEFT JOIN
  (SELECT uid,max(expires) AS until FROM payments WHERE refunded=0 AND revoked=0 GROUP BY uid) p USING(uid) ORDER BY uid"""
        )
        t = now()
        current = [
            x
            for x in data
            if not x["blocked"]
            and (x["uid"] == ADMIN or max(x["trial"], x["gift"], x["until"]) > t)
        ]
        if cmd == "stats":
            return await say(
                u,
                f"Всего {len(data)}\nАктивных {len(current)}\nПлатных {sum(x['until']>t for x in current)}\nПробных без другого доступа {sum(x['trial']>t and max(x['gift'],x['until'])<=t for x in current)}\nЗаблокировано {sum(x['blocked'] for x in data)}\nBusiness подключений {one('SELECT count(*) FROM connections WHERE enabled=1')[0]}",
            )
        if cmd == "active":
            data = current
        page = int(arg)
        lines = [
            f"{x['uid']} • @{x['username'] or '—'} {x['name'][:35]} • {entitle(x['uid'])} • {date(ends(x['uid'])) if 0<ends(x['uid'])<10**12 else '—'}"
            for x in data[page : page + 15]
        ]
    elif cmd == "payments":
        page = int(arg)
        data = rows("SELECT * FROM payments ORDER BY id DESC LIMIT ?", page + 16)
        lines = [
            f"№{x['id']} • {x['uid']} • {date(x['paid'])} • {x['amount']} ⭐ {'возврат' if x['refunded'] else 'оплата'}\n{x['charge'][:120]}"
            for x in data[page : page + 15]
        ]
    else:
        if cmd not in ADMIN_KEYS:
            return
        state(u, cmd)
        prompt = {
            "cast": "Напишите текст рассылки до 3500 символов.",
            "refund": "Введите номер платежа из истории.",
            "answer": "Введите ID и текст ответа через пробел.",
        }.get(cmd, "Введите Telegram ID пользователя.")
        return await say(u, prompt + " Для отмены /cancel.")
    keys = []
    if page:
        keys.append(("←", f"a:{cmd}:{max(0,page-15)}"))
    if len(data) > page + 15:
        keys.append(("→", f"a:{cmd}:{page+15}"))
    await say(
        u, "\n".join(lines) or "Нет записей.", inline(*keys, ("В панель", "panel"))
    )


async def admin_input(u, mode, s):
    if u != ADMIN:
        return
    if mode == "cast":
        if not 0 < len(s) <= 3500:
            return await say(u, "Допускается от 1 до 3500 символов.")
        nonce = secrets.token_hex(6)
        state(u, "confirmcast", nonce + s)
        return await say(
            u,
            "Отправить всем незаблокированным пользователям?\n" + s,
            inline(("Отправить", "cast:" + nonce), ("Отмена", "panel")),
        )
    if mode == "answer":
        target, _, msg = s.partition(" ")
        if (
            not target.isascii()
            or not target.isdigit()
            or len(target) > 16
            or not user(int(target))
            or not 0 < len(msg) <= 3500
        ):
            return await say(u, "Укажите ID и ответ до 3500 символов.")
        with db:
            queue(int(target), "🆘 Ответ поддержки\n" + msg)
        state(u)
        return await say(u, "Ответ поставлен в очередь.")
    if not s.isascii() or not s.isdigit() or len(s) > 16:
        return await say(u, "Нужно целое положительное число. /cancel")
    n = int(s)
    if mode == "days":
        return await grant(u, int(user(u)["state"]), n)
    if mode == "refund":
        p = one("SELECT * FROM payments WHERE id=? AND refunded=0", n)
        if not p:
            return await say(u, "Платёж не найден или уже возвращён.")
        state(u, "confirmrefund", n)
        return await say(
            u,
            f"Вернуть 100 Stars пользователю {p['uid']} по платежу №{n}? Действие необратимо.",
            inline(("Да, вернуть", f"refund:{n}"), ("Отмена", "panel")),
        )
    if not user(n) or n == ADMIN:
        return await say(u, "Пользователь не найден или является администратором.")
    if mode == "give":
        state(u, "choose", n)
        return await say(
            u,
            f"Срок для {n}",
            inline(
                *[(f"{d} дн.", f"days:{n}:{d}") for d in (1, 7, 30, 90)],
                ("Свой срок", f"days:{n}:custom"),
                ("Бессрочно", f"days:{n}:forever"),
                ("Отмена", "panel"),
            ),
        )
    if mode in ("block", "take", "unblock"):
        state(u, "confirm" + mode, n)
        return await say(
            u,
            f"{ADMIN_KEYS[mode]} • {n}? При блокировке и отзыве бот запросит отмену автопродления. Возврат оформляется отдельно.",
            inline(("Подтвердить", f"mod:{mode}:{n}"), ("Отмена", "panel")),
        )
    await panel(u)


async def grant(u, v, d):
    if u != ADMIN or v == ADMIN or not user(v):
        return
    if d != "forever" and not 1 <= d <= 36500:
        return await say(u, "Выберите срок от 1 до 36500 дней.")
    end = (
        10**12
        if d == "forever"
        else min(10**12, max(now(), ends(v), user(v)["gift"]) + d * DAY)
    )
    with db:
        sql("UPDATE users SET gift=? WHERE uid=?", (end, v))
        queue(
            v,
            "🎁 Выдан доступ "
            + ("бессрочно" if end == 10**12 else "до " + date(end))
            + ". Платная подписка управляется отдельно.",
        )
    state(u)
    await say(u, "Доступ выдан. Блокировка, если установлена, снимается отдельно.")


async def moderate(u, cmd, v):
    if (
        u != ADMIN
        or v == ADMIN
        or not user(v)
        or cmd not in ("block", "unblock", "take")
    ):
        return
    if cmd != "unblock":
        await toggle(v, False)
    with db:
        if cmd == "take":
            sql("UPDATE users SET trial=0,gift=0 WHERE uid=?", (v,))
            sql("UPDATE payments SET revoked=1 WHERE uid=?", (v,))
        else:
            sql("UPDATE users SET blocked=? WHERE uid=?", (cmd == "block", v))
        if cmd != "unblock":
            sql("UPDATE orders SET closed=1 WHERE uid=?", (v,))
            for r in rows(
                "SELECT token FROM consent WHERE owner=? AND revoked IS NULL", v
            ):
                revoke(r[0])
        queue(
            v,
            {
                "take": "Доступ отозван.",
                "block": "Доступ заблокирован.",
                "unblock": "Блокировка снята.",
            }[cmd],
        )
    state(u)
    await say(u, "Готово.")


async def admin_cb(u, a, r):
    if u != ADMIN:
        return
    cmd = a[0]
    if cmd == "panel":
        return await panel(u)
    if cmd == "a":
        return await admin(u, *a[1:])
    if cmd == "cast" and r["mode"] == "confirmcast" and r["state"][:12] == a[1]:
        with db:
            for x in rows("SELECT uid FROM users WHERE blocked=0"):
                queue(x[0], "📢 " + r["state"][12:], f"cast:{a[1]}:{x[0]}")
            sql("UPDATE users SET mode='',state='' WHERE uid=?", (u,))
        return await say(u, "Рассылка в очереди.")
    if cmd == "days" and r["mode"] == "choose" and r["state"] == a[1]:
        if a[2] == "custom":
            state(u, "days", a[1])
            return await say(u, "Введите количество дней.")
        return await grant(u, int(a[1]), a[2] if a[2] == "forever" else int(a[2]))
    if cmd == "mod" and r["mode"] == "confirm" + a[1] and r["state"] == a[2]:
        return await moderate(u, a[1], int(a[2]))
    if cmd == "refund" and r["mode"] == "confirmrefund" and r["state"] == a[1]:
        p = one("SELECT * FROM payments WHERE id=? AND refunded=0", int(a[1]))
        if not p:
            return await say(u, "Уже возвращено.")
        current = paid(p["uid"])
        if current and current["charge"] == p["charge"]:
            await toggle(p["uid"], False)
        await bot.refund_star_payment(
            user_id=p["uid"], telegram_payment_charge_id=p["charge"]
        )
        refund(p["charge"])
        state(u)
        return await say(u, "Возврат подтверждён.")
    await say(u, "Кнопка устарела. Откройте панель заново.")


@dp.callback_query()
async def buttons(q):
    if (
        not q.message
        or q.message.chat.type != "private"
        or q.message.chat.id != q.from_user.id
        or not q.data
    ):
        return
    u = q.from_user.id
    try:
        await bot.answer_callback_query(callback_query_id=q.id)
    except TelegramBadRequest:
        pass
    r = user(u)
    if not r:
        return await say(u, "Запустите /start")
    a = q.data.split(":")
    cmd = {
        "stars_buy": "buy",
        "stars_status": "status",
        "stars_cancel": "off",
        "stars_resume": "on",
    }.get(a[0], a[0])
    if cmd == "home":
        state(u)
        return await say(u, "Главное меню", menu(u))
    if cmd == "status":
        return await status(u)
    if cmd in ("off", "on"):
        await toggle(u, cmd == "on")
        return await status(u)
    if cmd == "list":
        return await agreements(u, int(a[1]))
    if cmd == "stop":
        x = one(
            "SELECT * FROM consent WHERE token=? AND (owner=? OR peer=?) AND revoked IS NULL",
            a[1],
            u,
            u,
        )
        if x:
            with db:
                revoke(a[1])
                if x["accepted"] or u == x["peer"]:
                    queue(
                        x["owner"] if u == x["peer"] else x["peer"],
                        f"Согласие для чата с {u} отозвано. Журнал очищен.",
                    )
        return await agreements(u)
    if cmd == "clear":
        with db:
            sql("DELETE FROM files WHERE uid=?", (u,))
        return await say(u, "Архив очищен.")
    if cmd == "erase":
        return await file_action(u, cmd, int(a[1]))
    if r["blocked"]:
        return await say(u, "Доступ заблокирован.")
    if cmd == "yes":
        return await consent(u, a[1], True)
    if cmd == "buy":
        return await buy(u)
    if not active(u):
        return await status(u)
    if cmd == "invite":
        return await invite(u, int(a[1]), True)
    if cmd == "archive":
        return await archive(u, int(a[1]))
    if cmd in ("file", "send", "temp"):
        return await file_action(u, cmd, int(a[1]))
    if u == ADMIN:
        return await admin_cb(u, a, r)


async def start(m, arg):
    a = m.from_user
    u = a.id
    t = now()
    with db:
        if not user(u) and u != ADMIN:
            queue(
                u,
                "🎉 Пробная неделя активирована до "
                + date(t + 7 * DAY)
                + " по Киеву. Списаний без оплаты нет.",
                "trial:" + str(u),
            )
        sql(
            """INSERT INTO users(uid,name,username,started,trial) VALUES(?,?,?,?,?)
  ON CONFLICT(uid) DO UPDATE SET name=excluded.name,username=excluded.username,mode='',state=''""",
            (u, a.full_name, a.username, t, 0 if u == ADMIN else t + 7 * DAY),
        )
    await say(
        u,
        "Главное меню • /help\nПри подключении журнала требуется согласие обоих участников. /privacy",
        menu(u),
    )
    if arg.startswith("log_") and not user(u)["blocked"]:
        await consent(u, arg[4:])


@dp.message(F.chat.type == "private")
async def private(m: Message):
    if not m.from_user or m.from_user.id != m.chat.id or m.from_user.is_bot:
        return
    u = m.chat.id
    s = (m.text or "").strip()
    cmd, _, arg = s.partition(" ")
    cmd = cmd.split("@")[0]
    if cmd == "/start":
        return await start(m, arg)
    r = user(u)
    if not r:
        return await say(u, "Для начала нажмите /start")
    if (r["name"], r["username"]) != (m.from_user.full_name, m.from_user.username):
        with db:
            sql(
                "UPDATE users SET name=?,username=? WHERE uid=?",
                (m.from_user.full_name, m.from_user.username, u),
            )
    if s in MENU or cmd.startswith("/"):
        state(u)
    if cmd == "/cancel":
        return await say(u, "Главное меню", menu(u))
    if cmd in ("/paysupport", "/support") or s == MENU[5]:
        state(u, "support")
        return await say(
            u,
            "Напишите обращение одним сообщением до 3000 символов. Для оплаты укажите дату и номер операции. Администратор увидит текст и ID. Не отправляйте пароли. /cancel",
            inline(("Связаться с администратором", "tg://user?id=" + str(ADMIN))),
        )
    if cmd == "/terms":
        return await say(
            u,
            TARIFF
            + "\nДоступ с момента оплаты. Пробный период 7 дней один раз, без списаний. Отмена в /subscription или Telegram. Для споров и возвратов /paysupport. Используйте журнал только с согласия участников.",
        )
    if cmd == "/privacy":
        return await say(
            u,
            POLICY
            + "\nПрофиль, учёт пробного срока, записи согласий и платежи хранятся для работы сервиса. Ссылки на личные файлы хранятся до удаления. /cleararchive удаляет все записи архива после подтверждения. По другим вопросам /support.",
        )
    if cmd == "/cleararchive":
        return await say(
            u,
            "Удалить все записи личного архива?",
            inline(("Удалить все", "clear"), BACK),
        )
    if cmd == "/consents":
        return await agreements(u)
    if cmd == "/subscription" or s in (MENU[1], "⭐ Подписка"):
        return await status(u)
    if cmd == "/help" or s == MENU[4]:
        return await say(u, HELP)
    if r["mode"] == "support" and s not in MENU and not cmd.startswith("/"):
        if not 1 <= len(s) <= 3000:
            return await say(u, "Пришлите текст до 3000 символов.")
        with db:
            queue(ADMIN, f"🆘 Запрос от {u}\n{s}\nОтвет через админ-панель.")
        state(u)
        return await say(u, "Обращение поставлено в очередь.")
    if r["blocked"]:
        return await say(u, "Доступ заблокирован. /paysupport")
    if u == ADMIN and (cmd == "/admin" or s == MENU[6]):
        return await panel(u)
    if u == ADMIN and r["mode"] and s not in MENU and not cmd.startswith("/"):
        return await admin_input(u, r["mode"], s)
    if s == MENU[2]:
        return await buy(u)
    if s == MENU[0]:
        return await say(
            u,
            ("✅ Подключено" if connection(u) else "Не подключено")
            + f" • @{handle}\n"
            + HELP,
        )
    if not active(u):
        return await status(u)
    if cmd == "/invite":
        if not arg.isascii() or not arg.isdigit() or len(arg) > 16:
            return await say(u, "Пример /invite 123456")
        return await invite(u, int(arg))
    if s == MENU[3]:
        return await archive(u)
    kind = next((k for k in MEDIA if getattr(m, k, None)), None)
    if kind:
        if not allowed(m) or m.forward_origin or m.via_bot or m.business_connection_id:
            return await say(
                u,
                "Принимаются только обычные файлы, отправленные напрямую без пересылки и защиты.",
            )
        f = m.photo[-1] if kind == "photo" else getattr(m, kind)
        with db:
            sql(
                "INSERT OR IGNORE INTO files(uid,mid,kind,fid,label,created) VALUES(?,?,?,?,?,?)",
                (
                    u,
                    m.message_id,
                    kind,
                    f.file_id,
                    getattr(f, "file_name", None) or MEDIA[kind],
                    now(),
                ),
            )
        return await say(u, "📁 Сохранено.", inline(("Открыть архив", "archive:0")))
    await say(u, "Выберите действие в меню. /help", menu(u))


def expiry_worker():
    t = now()
    with db:
        sql("DELETE FROM history WHERE sent<=?", (t - PERIOD,))
        sql("UPDATE notices SET body='',sent=-1 WHERE sent=0 AND scope IS NOT NULL AND attempts>=12")
        sql("DELETE FROM orders WHERE root IS NULL AND checkout IS NULL AND created<?",(t-DAY,))
        sql("DELETE FROM processed WHERE stamp<?", (t - 3 * DAY,))
        for x in rows("SELECT * FROM users WHERE blocked=0 AND uid!=?", ADMIN):
            u = x["uid"]
            trial = x["trial"]
            p = paid(u)
            if trial and not (p and p["expires"] >= trial) and x["gift"] < trial:
                if 0 < trial - t <= DAY:
                    queue(
                        u,
                        f"🔔 До конца пробного доступа осталось меньше суток. Доступ до {date(trial)}.",
                        f"warn:{u}:{trial}",
                        "renew",
                    )
                if trial <= t and not active(u) and not p:
                    queue(
                        u,
                        "🔔 Пробная подписка закончилась!\n" + TARIFF,
                        f"trialend:{u}:{trial}",
                        "renew",
                    )
            if p and p["expires"] <= t:
                queue(
                    u,
                    "🔔 Платная подписка закончилась!\n"
                    + ("Другой доступ ещё действует." if active(u) else TARIFF),
                    f"end:{u}:{p['expires']}",
                    "renew" if not active(u) else "",
                )
            if x["gift"] and x["gift"] <= t and ends(u) == x["gift"]:
                queue(
                    u,
                    "Подарочный доступ закончился.\n" + TARIFF,
                    f"gift:{u}:{x['gift']}",
                    "renew",
                )


def finish(k, stamp):
    with db:
        sql("UPDATE notices SET sent=?,body='' WHERE key=?", (stamp, k))


async def deliver(x):
    u = x["uid"]
    k = x["key"]
    if x["scope"] and (
        not active(u)
        or not one(
            "SELECT 1 FROM consent WHERE token=? AND revoked IS NULL AND owner=?",
            x["scope"],
            u,
        )
    ):
        return finish(k, -1)
    if k.startswith("cast:") and user(u)["blocked"]:
        return finish(k, -1)
    if k.startswith(("warn:", "trialend:", "gift:", "end:")) and (
        (
            k.startswith("warn:")
            and (user(u)["trial"] <= now() or ends(u) != user(u)["trial"])
        )
        or (not k.startswith("warn:") and active(u) and x["action"])
    ):
        return finish(k, -1)
    try:
        await say(
            u,
            x["body"],
            (
                inline(RENEW)
                if x["action"] == "renew"
                else purchase_keyboard() if k.startswith("trial:") else None
            ),
            bool(x["scope"]),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        logging.warning("Уведомление не доставлено: %s", u)
        return finish(k, -1)
    except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as e:
        delay = getattr(e, "retry_after", min(300, 2 ** min(x["attempts"], 8)))
        with db:
            sql(
                "UPDATE notices SET attempts=attempts+1,due=? WHERE key=?",
                (now() + delay, k),
            )
        return
    finish(k, now())


async def notifications():
    next_check = 0
    while True:
        try:
            if now() >= next_check:
                expiry_worker()
                next_check = now() + 30
            x = one(
                "SELECT * FROM notices WHERE sent=0 AND due<=? ORDER BY due,rowid LIMIT 1",
                now(),
            )
            if x:
                await deliver(x)
            await asyncio.sleep(0.06 if x else 0.5)
        except Exception as e:
            logging.error("Ошибка очереди %s", type(e).__name__)
            await asyncio.sleep(2)


async def cleanup():
    while True:
        try:
            for x in rows("SELECT * FROM cleanup WHERE due<=? LIMIT 30", now()):
                try:
                    await bot.delete_message(chat_id=x["uid"], message_id=x["mid"])
                except (TelegramBadRequest, TelegramForbiddenError):
                    with db:
                        queue(
                            x["uid"],
                            "Проверьте временную копию. Бот не смог подтвердить её удаление.",
                        )
                except (
                    TelegramRetryAfter,
                    TelegramServerError,
                    TelegramNetworkError,
                ) as e:
                    with db:
                        sql(
                            "UPDATE cleanup SET due=? WHERE uid=? AND mid=?",
                            (now() + getattr(e, "retry_after", 5), x["uid"], x["mid"]),
                        )
                    continue
                with db:
                    sql(
                        "DELETE FROM cleanup WHERE uid=? AND mid=?",
                        (x["uid"], x["mid"]),
                    )
        except Exception as e:
            logging.error("Ошибка удаления %s", type(e).__name__)
        await asyncio.sleep(1)


async def process(update):
    if one("SELECT 1 FROM processed WHERE id=?", update.update_id):
        return
    try:
        await dp.feed_update(bot, update)
    except (
        TelegramForbiddenError,
        TelegramBadRequest,
        TelegramNetworkError,
        TelegramServerError,
        TelegramRetryAfter,
    ) as e:
        logging.warning(
            "Ошибка Telegram %s, событие %s", type(e).__name__, update.update_id
        )
        m = update.message or (
            update.callback_query.message if update.callback_query else None
        )
        if m and m.chat.type == "private":
            with db:
                queue(
                    m.chat.id,
                    "Telegram не подтвердил действие. Проверьте состояние перед повтором. При проблемах /paysupport.",
                )
    with db:
        sql("INSERT OR IGNORE INTO processed VALUES(?,?)", (update.update_id, now()))


async def poll():
    # Подтверждение Telegram только после обработки. Один потребитель сохраняет порядок событий.
    offset = None
    while True:
        try:
            batch = await bot.get_updates(
                offset=offset,
                timeout=25,
                allowed_updates=dp.resolve_used_update_types(),
                request_timeout=35,
            )
            for update in batch:
                await process(update)
                offset = update.update_id + 1
        except TelegramConflictError:
            logging.warning("Другой процесс получает обновления. Оставьте один экземпляр бота.")
            await asyncio.sleep(10)
        except (TelegramNetworkError, TelegramServerError, TelegramRetryAfter) as e:
            await asyncio.sleep(getattr(e, "retry_after", 3))


async def health(request):
    return web.Response(text="OK", headers={"Cache-Control": "no-store"})


async def run_service():
    port = int(os.getenv("PORT") or "10000")
    if not 1 <= port <= 65535:
        raise SystemExit("Проверьте значение PORT")
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", port).start()
        print(f"HTTP запущен на 0.0.0.0:{port}. Запускаю Telegram polling.", flush=True)
        async with asyncio.TaskGroup() as group:
            for work in (notifications, cleanup, poll):
                group.create_task(work())
    finally:
        await runner.cleanup()


async def main():
    global bot, handle
    logging.basicConfig(level=logging.WARNING)
    if not os.getenv("BOT_TOKEN"):
        raise SystemExit("Укажите BOT_TOKEN")
    async with Bot(os.environ["BOT_TOKEN"].strip()) as bot:
        me = await bot.get_me()
        handle = me.username
        existing = one("SELECT v FROM meta WHERE k='bot'")
        if existing and existing[0] != str(me.id):
            raise SystemExit("База принадлежит другому боту.")
        with db:
            sql("INSERT OR IGNORE INTO meta VALUES('bot',?)", (str(me.id),))
        await bot.delete_webhook(drop_pending_updates=False)
        await run_service()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    finally:
        db.close()
