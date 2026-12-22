import asyncio
import logging
import time
import secrets

from aiogram import Bot, Router, F
from aiogram.filters import Command
from aiogram.types import (
    Message,
    PreCheckoutQuery,
    CallbackQuery,
    LabeledPrice,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
)

PRICE = 100
PERIOD = 2592000
TRIAL_DAYS = 7

router = Router()


def setup_payments(
    dp,
    db,
    admin_id,
    is_blocked,
    format_date,
):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS star_payments (
        charge_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        paid_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL
    );

    CREATE TABLE IF NOT EXISTS star_subscriptions (
        user_id INTEGER PRIMARY KEY,
        charge_id TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        canceled INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS payment_invoices (
        payload TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        used INTEGER DEFAULT 0
    );

    CREATE TABLE IF NOT EXISTS expiry_notifications (
        user_id INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, expires_at)
    );
    """)

    db.commit()

    def get_expiry(user_id):
        row = db.execute("""
            SELECT expires_at
            FROM subscriptions
            WHERE user_id = ?
        """, (user_id,)).fetchone()

        return row[0] if row else None

    def get_paid(user_id):
        return db.execute("""
            SELECT charge_id, expires_at, canceled
            FROM star_subscriptions
            WHERE user_id = ?
        """, (user_id,)).fetchone()

    def purchase_keyboard():
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="⭐ Оформить подписку — 100 Stars",
                        callback_data="stars_buy",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="📅 Проверить подписку",
                        callback_data="stars_status",
                    )
                ],
            ]
        )

    def subscription_menu(user_id):
        expires = get_expiry(user_id)
        paid = get_paid(user_id)
        now = int(time.time())

        if user_id == admin_id:
            return (
                "👑 Администратор\n\n"
                "♾ Бессрочная бесплатная подписка",
                None,
            )

        if is_blocked(user_id):
            return "🚫 Доступ заблокирован.", None

        if expires == -1:
            return (
                "💎 Ваша подписка\n\n"
                "♾ Бессрочный доступ",
                None,
            )

        active = bool(expires and expires > now)

        text = (
            "💎 ПРЕМИУМ-ПОДПИСКА\n\n"
            "🎁 Первые 7 дней бесплатно\n"
            "⭐ Стоимость: 100 Stars / 30 дней\n\n"
        )

        if active:
            remaining = expires - now
            days = remaining // 86400
            hours = remaining % 86400 // 3600

            text += (
                "🟢 Подписка активна\n"
                f"📅 До: {format_date(expires)}\n"
                f"⏳ Осталось: {days} д. {hours} ч.\n\n"
            )
        else:
            text += "🔴 Подписка неактивна\n\n"

        rows = []

        if paid and paid[1] > now:
            if paid[2]:
                text += "🔕 Автопродление отключено"

                rows.append([
                    InlineKeyboardButton(
                        text="🔄 Включить автопродление",
                        callback_data="stars_resume",
                    )
                ])
            else:
                text += (
                    "🔄 Автопродление включено\n"
                    "⭐ Следующая оплата: 100 Stars"
                )

                rows.append([
                    InlineKeyboardButton(
                        text="❌ Отключить автопродление",
                        callback_data="stars_cancel",
                    )
                ])

        elif not active:
            rows.append([
                InlineKeyboardButton(
                    text="⭐ Оформить подписку — 100 Stars",
                    callback_data="stars_buy",
                )
            ])

        else:
            text += (
                "После окончания текущего периода "
                "вы сможете оформить платную подписку."
            )

        rows.append([
            InlineKeyboardButton(
                text="🔄 Обновить информацию",
                callback_data="stars_status",
            )
        ])

        return text, InlineKeyboardMarkup(
            inline_keyboard=rows
        )

    @router.message(
        F.chat.type == "private",
        F.text.in_({
            "💎 Моя подписка",
            "💳 Купить подписку",
            "⭐ Подписка",
        }),
    )
    @router.message(
        Command("subscription"),
        F.chat.type == "private",
    )
    async def show_subscription(message: Message):
        text, markup = subscription_menu(
            message.from_user.id
        )

        await message.answer(
            text,
            reply_markup=markup,
        )

    @router.callback_query(F.data == "stars_status")
    async def show_status(query: CallbackQuery):
        text, markup = subscription_menu(
            query.from_user.id
        )

        await query.answer()

        if isinstance(query.message, Message):
            await query.message.answer(
                text,
                reply_markup=markup,
            )

    @router.callback_query(F.data == "stars_buy")
    async def buy_subscription(
        query: CallbackQuery,
        bot: Bot,
    ):
        user_id = query.from_user.id
        now = int(time.time())
        expires = get_expiry(user_id)
        paid = get_paid(user_id)

        if is_blocked(user_id):
            await query.answer(
                "Ваш доступ заблокирован.",
                show_alert=True,
            )
            return

        if (
            user_id == admin_id
            or expires == -1
            or (expires and expires > now)
            or (paid and paid[1] > now)
        ):
            await query.answer(
                "У вас уже есть активная подписка.",
                show_alert=True,
            )
            return

        payload = (
            f"premium:{user_id}:"
            f"{secrets.token_hex(12)}"
        )

        with db:
            db.execute("""
                INSERT INTO payment_invoices
                (payload, user_id, created_at)
                VALUES (?, ?, ?)
            """, (payload, user_id, now))

        try:
            link = await bot.create_invoice_link(
                title="Премиум-подписка",
                description=(
                    "Доступ на 30 дней. "
                    "Автоматическое продление "
                    "за 100 Telegram Stars каждые 30 дней. "
                    "Автопродление можно отключить."
                ),
                payload=payload,
                provider_token="",
                currency="XTR",
                prices=[
                    LabeledPrice(
                        label="Подписка на 30 дней",
                        amount=PRICE,
                    )
                ],
                subscription_period=PERIOD,
            )

            await query.answer()

            await bot.send_message(
                user_id,
                "💎 ОФОРМЛЕНИЕ ПОДПИСКИ\n\n"
                "⭐ Стоимость: 100 Stars\n"
                "📅 Срок: 30 дней\n"
                "🔄 Автоматическое продление\n\n"
                "Нажмите кнопку для оплаты:",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⭐ Оплатить 100 Stars",
                                url=link,
                            )
                        ]
                    ]
                ),
            )

        except Exception:
            logging.exception(
                "Ошибка создания счёта"
            )

            await bot.send_message(
                user_id,
                "❌ Не удалось создать счёт. "
                "Попробуйте позже.",
            )

    @router.pre_checkout_query()
    async def checkout(query: PreCheckoutQuery):
        user_id = query.from_user.id
        now = int(time.time())

        invoice = db.execute("""
            SELECT user_id, created_at, used
            FROM payment_invoices
            WHERE payload = ?
        """, (query.invoice_payload,)).fetchone()

        expires = get_expiry(user_id)
        paid = get_paid(user_id)

        valid = (
            invoice is not None
            and invoice[0] == user_id
            and invoice[2] == 0
            and now - invoice[1] <= 3600
            and query.currency == "XTR"
            and query.total_amount == PRICE
            and user_id != admin_id
            and not is_blocked(user_id)
            and expires != -1
            and not (expires and expires > now)
            and not (paid and paid[1] > now)
        )

        if not valid:
            await query.answer(
                ok=False,
                error_message=(
                    "Счёт недействителен или "
                    "у вас уже есть подписка. "
                    "Создайте новый счёт."
                ),
            )
            return

        with db:
            result = db.execute("""
                UPDATE payment_invoices
                SET used = 1
                WHERE payload = ?
                AND used = 0
            """, (query.invoice_payload,))

        if result.rowcount != 1:
            await query.answer(
                ok=False,
                error_message="Счёт уже обработан.",
            )
            return

        await query.answer(ok=True)

    @router.message(
        F.chat.type == "private",
        F.successful_payment,
    )
    async def successful_payment(
        message: Message,
        bot: Bot,
    ):
        payment = message.successful_payment
        user_id = message.from_user.id

        invoice = db.execute("""
            SELECT user_id
            FROM payment_invoices
            WHERE payload = ?
        """, (payment.invoice_payload,)).fetchone()

        if (
            not invoice
            or invoice[0] != user_id
            or payment.currency != "XTR"
            or payment.total_amount != PRICE
            or not payment.subscription_expiration_date
        ):
            logging.error(
                "Неизвестный платёж: %s",
                payment.telegram_payment_charge_id,
            )

            await bot.send_message(
                admin_id,
                "⚠️ Получен платёж, "
                "требующий ручной проверки.\n"
                f"ID: {user_id}\n"
                f"Сумма: {payment.total_amount}",
            )
            return

        charge_id = (
            payment.telegram_payment_charge_id
        )

        expires = int(
            payment.subscription_expiration_date.timestamp()
        )

        now = int(time.time())

        previous = get_paid(user_id)

        first_payment = bool(
            payment.is_first_recurring
            or not previous
        )

        original_charge = (
            charge_id
            if first_payment
            else previous[0]
        )

        canceled = (
            0 if first_payment
            else previous[2]
        )

        with db:
            result = db.execute("""
                INSERT OR IGNORE INTO star_payments
                (
                    charge_id,
                    user_id,
                    amount,
                    paid_at,
                    expires_at
                )
                VALUES (?, ?, ?, ?, ?)
            """, (
                charge_id,
                user_id,
                payment.total_amount,
                now,
                expires,
            ))

            if result.rowcount == 0:
                return

            db.execute("""
                INSERT INTO star_subscriptions
                (
                    user_id,
                    charge_id,
                    expires_at,
                    canceled
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id)
                DO UPDATE SET
                    charge_id = excluded.charge_id,
                    expires_at = MAX(
                        star_subscriptions.expires_at,
                        excluded.expires_at
                    ),
                    canceled = excluded.canceled
            """, (
                user_id,
                original_charge,
                expires,
                canceled,
            ))

            db.execute("""
                INSERT INTO subscriptions
                (user_id, expires_at)
                VALUES (?, ?)
                ON CONFLICT(user_id)
                DO UPDATE SET expires_at =
                    CASE
                        WHEN subscriptions.expires_at = -1
                        THEN -1
                        ELSE MAX(
                            subscriptions.expires_at,
                            excluded.expires_at
                        )
                    END
            """, (user_id, expires))

            db.execute("""
                INSERT OR IGNORE INTO trials
                (user_id, activated_at)
                VALUES (?, ?)
            """, (user_id, now))

        title = (
            "🎉 Подписка успешно оформлена!"
            if first_payment
            else "🔄 Ваша подписка продлена!"
        )

        await message.answer(
            f"{title}\n\n"
            "⭐ Оплачено: 100 Stars\n"
            "💎 Подписка активна\n"
            f"📅 До: {format_date(expires)}\n\n"
            "Спасибо за использование бота!"
        )

        username = (
            f"@{message.from_user.username}"
            if message.from_user.username
            else "Без username"
        )

        try:
            await bot.send_message(
                admin_id,
                "💰 НОВАЯ ОПЛАТА\n\n"
                f"👤 {message.from_user.full_name}\n"
                f"📱 {username}\n"
                f"🆔 ID: {user_id}\n"
                "⭐ Получено: 100 Stars\n"
                f"📅 До: {format_date(expires)}\n"
                f"🔄 Тип: "
                f"{'Первая оплата' if first_payment else 'Продление'}"
            )

        except Exception:
            logging.exception(
                "Ошибка уведомления администратора"
            )

    @router.callback_query(
        F.data.in_({
            "stars_cancel",
            "stars_resume",
        })
    )
    async def change_renewal(
        query: CallbackQuery,
        bot: Bot,
    ):
        user_id = query.from_user.id
        paid = get_paid(user_id)

        if not paid or paid[1] <= time.time():
            await query.answer(
                "Нет активной платной подписки.",
                show_alert=True,
            )
            return

        cancel = query.data == "stars_cancel"

        try:
            await bot.edit_user_star_subscription(
                user_id=user_id,
                telegram_payment_charge_id=paid[0],
                is_canceled=cancel,
            )

            with db:
                db.execute("""
                    UPDATE star_subscriptions
                    SET canceled = ?
                    WHERE user_id = ?
                """, (int(cancel), user_id))

            await query.answer(
                "Настройки обновлены."
            )

            if cancel:
                text = (
                    "🔕 Автопродление отключено.\n\n"
                    "Доступ сохранится до:\n"
                    f"{format_date(paid[1])}\n\n"
                    "Следующая оплата не будет списана."
                )
            else:
                text = (
                    "🔄 Автопродление включено.\n\n"
                    "Следующая оплата: 100 Stars."
                )

            await bot.send_message(user_id, text)

        except Exception:
            logging.exception(
                "Ошибка изменения автопродления"
            )

            await query.answer(
                "Не удалось изменить подписку. "
                "Проверьте её в настройках Telegram.",
                show_alert=True,
            )

    @router.message(
        Command("paysupport"),
        F.chat.type == "private",
    )
    async def payment_support(message: Message):
        await message.answer(
            "🆘 Поддержка по платежам\n\n"
            f"Ваш ID: {message.from_user.id}\n\n"
            f'<a href="tg://user?id={admin_id}">'
            "Связаться с администратором</a>",
            parse_mode="HTML",
        )

    async def expiry_worker(bot: Bot):
        while True:
            try:
                now = int(time.time())

                rows = db.execute("""
                    SELECT s.user_id, s.expires_at
                    FROM subscriptions s
                    LEFT JOIN expiry_notifications n
                    ON n.user_id = s.user_id
                    AND n.expires_at = s.expires_at
                    WHERE s.expires_at > 0
                    AND s.expires_at <= ?
                    AND n.user_id IS NULL
                """, (now,)).fetchall()

                for user_id, expires in rows:
                    if (
                        user_id == admin_id
                        or is_blocked(user_id)
                    ):
                        continue

                    if get_expiry(user_id) != expires:
                        continue

                    try:
                        await bot.send_message(
                            user_id,
                            "🔔 Ваша подписка закончилась!\n\n"
                            "Для дальнейшего использования "
                            "бота продлите подписку.\n\n"
                            "⭐ Стоимость: 100 Stars\n"
                            "📅 Срок: 30 дней",
                            reply_markup=purchase_keyboard(),
                        )

                        with db:
                            db.execute("""
                                INSERT OR IGNORE INTO
                                expiry_notifications
                                (user_id, expires_at)
                                VALUES (?, ?)
                            """, (user_id, expires))

                    except Exception:
                        logging.warning(
                            "Не удалось уведомить %s",
                            user_id,
                        )

                    await asyncio.sleep(0.1)

            except asyncio.CancelledError:
                raise

            except Exception:
                logging.exception(
                    "Ошибка проверки подписок"
                )

            await asyncio.sleep(30)

    tasks = set()

    async def on_startup(bot: Bot):
        task = asyncio.create_task(
            expiry_worker(bot)
        )

        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def on_shutdown():
        for task in list(tasks):
            task.cancel()

        if tasks:
            await asyncio.gather(
                *list(tasks),
                return_exceptions=True,
            )

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    dp.include_router(router)
    
