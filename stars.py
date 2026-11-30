"""Продажа подписки за Telegram Stars (валюта XTR)."""
import logging
import time
from decimal import Decimal, ROUND_HALF_UP

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
                           LabeledPrice, LinkPreviewOptions, Message, PreCheckoutQuery)

from access import Access, Promo
from billing import date
from ui import escape, field, screen

log = logging.getLogger("stars")
FOREVER = float("inf")
PREVIEW_OFF = LinkPreviewOptions(is_disabled=True)


class Stars:
    def __init__(self, access: Access) -> None:
        self.access, self.db, self.cfg = access, access.db, access.cfg
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS star_payments (
                charge_id TEXT PRIMARY KEY, user_id INTEGER, amount INTEGER,
                days INTEGER, status TEXT, created REAL)""")

    def refusal(self, user_id: int) -> str | None:
        """Почему этому ID нельзя продавать подписку."""
        if self.access.is_banned(user_id):
            return "Доступ заблокирован. Обратитесь к администратору."
        user = self.access.get(user_id)
        if user and user.expires_at is None:
            return "У вас уже бессрочный доступ."
        return None

    def quote(self, user_id: int) -> tuple[int, Promo | None]:
        promo = self.access.active_promo(user_id)
        amount = self.cfg.stars_price
        if promo:
            amount = int((Decimal(amount) * (100 - promo.percent) / 100).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP))
            amount = max(1, amount)
        return amount, promo

    def payload(self, user_id: int) -> str:
        promo = self.access.active_promo(user_id)
        code = promo.code if promo else "-"
        return f"sub:{user_id}:{self.cfg.sub_days}:{code}"

    def payload_info(self, user_id: int, payload: str) -> tuple[int, str | None] | None:
        parts = payload.split(":")
        if len(parts) == 3:
            prefix, uid, days, code = *parts, None
        elif len(parts) == 4:
            prefix, uid, days, code = parts
            code = None if code == "-" else code
        else:
            return None
        try:
            valid = (prefix == "sub" and int(uid) == user_id
                     and int(days) == self.cfg.sub_days and int(days) > 0)
        except ValueError:
            return None
        return (int(days), code) if valid else None

    def offer(self, user_id: int, crypto: bool) -> tuple[str, InlineKeyboardMarkup]:
        c = self.cfg
        price, promo = self.quote(user_id)
        body = (
            f"{field('Срок доступа', f'{c.sub_days} дней')}\n"
            f"{field('Telegram Stars', f'{price} Stars · оплата прямо в Telegram')}")
        if promo:
            body += (
                f"\n{field('Промокод', promo.code)}\n"
                f"{field('Скидка', f'−{promo.percent}%')}\n"
                f"{field('Базовая стоимость', f'{c.stars_price} Stars')}")
        if c.sales_contact:
            crypto_price = c.sub_price
            if promo and crypto:
                crypto_price = format(max(
                    Decimal("0.01"),
                    (Decimal(c.sub_price) * (100 - promo.percent) / 100).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP)), "f")
            body += (
                f"\n{field('Альтернативная оплата', f'{crypto_price} {c.sub_asset}')}\n"
                f"{field('Менеджер', c.sales_contact)}\n"
                f"{field('Ваш ID', user_id)}")
        body += (
            "\n\n<i>Автопродления нет. Нажимая кнопку оплаты, "
            "вы соглашаетесь с условиями подписки.</i>")
        rows = [[InlineKeyboardButton(
            text=f"Оплатить {price} Stars", callback_data="stars")]]
        if crypto:
            crypto_price = c.sub_price
            if promo:
                crypto_price = format(max(
                    Decimal("0.01"),
                    (Decimal(c.sub_price) * (100 - promo.percent) / 100).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP)), "f")
            rows.append([InlineKeyboardButton(
                text=f"Оплатить {crypto_price} {c.sub_asset}", callback_data="buy")])
        rows.append([InlineKeyboardButton(text="Промокод", callback_data="menu:promo")])
        rows.append([InlineKeyboardButton(text="Условия подписки", callback_data="menu:terms")])
        rows.append([InlineKeyboardButton(text="В главное меню", callback_data="menu:home")])
        return (
            screen("Подписка SnapBid", body, "Доступ к персональным сигналам"),
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    def terms(self) -> str:
        c = self.cfg
        body = (
            f"<b>01 · Доступ</b><br/>"
            f"{c.sub_days} дн. доступа к сигналам о лотах CS2 на Skinport, BitSkins "
            f"и CSFloat. Автопродления нет.<br/><br/>"
            f"<b>02 · Расчётная прибыль</b><br/>"
            f"Прибыль в сигналах расчётная и не гарантирована. Цена может упасть, "
            f"лот могут купить раньше. Решение о покупке принимаете вы.<br/><br/>"
            f"<b>03 · Роль бота</b><br/>"
            f"Бот ничего не покупает и не продаёт за вас.<br/><br/>"
            f"<b>04 · Наличие сигналов</b><br/>"
            f"Количество сигналов зависит от рынка и ваших фильтров. "
            f"Возможны перерывы в работе.<br/><br/>"
            f"<b>05 · Поддержка</b><br/>"
            f"Вопросы и возвраты: <code>/paysupport</code>. Поддержка Telegram и "
            f"поддержка ботов с покупками в этом боте не помогают.")
        return screen("Условия подписки", body, "Пожалуйста, прочитайте перед оплатой")

    def check(self, user_id: int, payload: str, currency: str, amount: int) -> str | None:
        info = self.payload_info(user_id, payload)
        if not info:
            return "Счёт устарел. Отправьте /buy и оплатите новый."
        _, promo_code = info
        price, promo = self.quote(user_id)
        if promo_code != (promo.code if promo else None):
            return "Промокод изменился. Отправьте /buy и оплатите новый."
        if currency != "XTR" or amount != price:
            return "Сумма счёта не совпадает. Отправьте /buy и оплатите новый."
        return self.refusal(user_id)

    def settle(self, charge_id: str, user_id: int, name: str, amount: int,
               days: int, grant_access: bool = True,
               promo_code: str | None = None) -> float | bool | None:
        """False: duplicate; None: no access granted; inf: existing permanent access."""
        with self.db:  # запись о платеже и доступ меняются вместе
            cur = self.db.execute(
                "INSERT OR IGNORE INTO star_payments VALUES (?, ?, ?, ?, 'paid', ?)",
                (charge_id, user_id, amount, days, time.time()))
            if cur.rowcount != 1:
                return False
            if not grant_access or self.access.is_banned(user_id):
                return None
            expires = self.access.grant(user_id, name, days)
            if expires != FOREVER:
                self.access.consume_promo(user_id, promo_code)
            return expires

    def payment(self, charge_id: str) -> tuple[int, int, str] | None:
        return self.db.execute(
            "SELECT user_id, days, status FROM star_payments WHERE charge_id = ?",
            (charge_id,)).fetchone()

    def mark_refunded(self, charge_id: str, take_days: bool = True) -> None:
        with self.db:
            cur = self.db.execute(
                "UPDATE star_payments SET status = 'refunded' "
                "WHERE charge_id = ? AND status = 'paid'", (charge_id,))
            if cur.rowcount == 1 and take_days:
                user_id, days, _ = self.payment(charge_id)
                self.db.execute(
                    "UPDATE users SET expires_at = expires_at - ? "
                    "WHERE user_id = ? AND expires_at IS NOT NULL", (days * 86400, user_id))


def build_stars_router(stars: Stars, crypto: bool = False) -> Router:
    """Подключать раньше основного роутера, иначе платёж перехватит справка."""
    router = Router()
    router.message.filter(F.chat.type == "private", F.from_user)
    cfg = stars.cfg

    @router.message(F.successful_payment)
    async def paid(m: Message):
        p, uid = m.successful_payment, m.from_user.id
        charge = p.telegram_payment_charge_id
        error = stars.check(uid, p.invoice_payload, p.currency, p.total_amount)
        info = stars.payload_info(uid, p.invoice_payload)
        days, promo_code = info if info else (0, None)
        result = stars.settle(
            charge, uid, m.from_user.full_name, p.total_amount, days,
            grant_access=error is None and days > 0, promo_code=promo_code)
        if result is False:
            return
        if result is None or result == FOREVER:
            try:
                await m.bot.refund_star_payment(user_id=uid, telegram_payment_charge_id=charge)
                stars.mark_refunded(charge, take_days=False)
                note = ("Подписка недоступна, звёзды возвращены."
                        if result is None else
                        "Подписка не нужна, звёзды возвращены.")
            except Exception as e:
                log.error("Возврат %s не прошёл: %s", charge, e)
                note = "Подписка не выдана. Администратор проверит возврат."
            admin_note = (
                screen("Платёж без выдачи доступа",
                       f"{field('ID', uid)}<br/>{field('Платёж', charge)}<br/>"
                       f"{field('Статус', note)}<br/><br/>"
                       f"<code>/refund {escape(charge)}</code>"))
        else:
            note = screen(
                "Оплата получена",
                f"{field('Доступ до', date(result))}<br/><br/>"
                "<i>Настройте площадки и фильтры командой /start.</i>",
                "Подписка активна")
            admin_note = screen(
                "Новый платёж Stars",
                f"{field('Сумма', f'{p.total_amount} Stars')}<br/>"
                f"{field('Пользователь', f'{uid} · {m.from_user.full_name}')}<br/>"
                f"{field('Платёж', charge)}<br/><br/>"
                f"<code>/refund {escape(charge)}</code>")
        await m.answer(note, parse_mode="HTML", link_preview_options=PREVIEW_OFF)
        await m.bot.send_message(
            cfg.admin_id, admin_note, parse_mode="HTML",
            link_preview_options=PREVIEW_OFF)

    @router.pre_checkout_query()
    async def pre_checkout(q: PreCheckoutQuery):
        # Telegram ждёт ответ не дольше 10 секунд
        error = stars.check(q.from_user.id, q.invoice_payload, q.currency, q.total_amount)
        await q.answer(ok=error is None, error_message=error)

    @router.message(Command("terms"))
    async def terms(m: Message):
        await m.answer(stars.terms(), parse_mode="HTML",
                       link_preview_options=PREVIEW_OFF,
                       reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                           InlineKeyboardButton(text="К покупке", callback_data="menu:buy"),
                           InlineKeyboardButton(text="В главное меню", callback_data="menu:home"),
                       ]]))

    @router.callback_query(F.data == "menu:terms", F.message.chat.type == "private")
    async def terms_button(q: CallbackQuery):
        await q.answer()
        if not isinstance(q.message, Message):
            return
        await q.bot.edit_message_text(
            chat_id=q.message.chat.id, message_id=q.message.message_id,
            text=stars.terms(), parse_mode="HTML", link_preview_options=PREVIEW_OFF,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="К покупке", callback_data="menu:buy"),
                InlineKeyboardButton(text="В главное меню", callback_data="menu:home"),
            ]]))

    @router.message(Command("buy"))
    async def buy(m: Message):
        error = stars.refusal(m.from_user.id)
        if error:
            return await m.answer(screen("Подписка", error), parse_mode="HTML",
                                  link_preview_options=PREVIEW_OFF,
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                      InlineKeyboardButton(
                                          text="В главное меню", callback_data="menu:home")
                                  ]]))
        text, keyboard = stars.offer(m.from_user.id, crypto)
        await m.answer(text, reply_markup=keyboard, parse_mode="HTML",
                       link_preview_options=PREVIEW_OFF)

    @router.callback_query(F.data == "stars", F.message.chat.type == "private")
    async def invoice(q: CallbackQuery):
        uid = q.from_user.id
        error = stars.refusal(uid)
        if error:
            await q.answer(error, show_alert=True)
            return
        await q.answer()
        price, _ = stars.quote(uid)
        await q.bot.send_invoice(
            chat_id=uid, title=f"Подписка на {cfg.sub_days} дн.",
            description=f"Сигналы о лотах на {cfg.sub_days} дн. Прибыль не гарантирована.",
            payload=stars.payload(uid), provider_token="", currency="XTR",
            prices=[LabeledPrice(label=f"{cfg.sub_days} дн.", amount=price)])

    async def admin(m: Message) -> bool:
        return stars.access.is_admin(m.from_user.id)

    @router.message(Command("refund"), admin)
    async def refund(m: Message, command: CommandObject):
        charge = (command.args or "").strip()
        row = stars.payment(charge)
        if not row or row[2] != "paid":
            return await m.answer(screen(
                "Возврат Stars", "Платёж не найден или уже возвращён."),
                parse_mode="HTML", link_preview_options=PREVIEW_OFF)
        try:
            await m.bot.refund_star_payment(user_id=row[0], telegram_payment_charge_id=charge)
        except Exception as e:
            return await m.answer(screen(
                "Возврат не выполнен", f"Telegram ответил: {escape(e)}"),
                parse_mode="HTML", link_preview_options=PREVIEW_OFF)
        stars.mark_refunded(charge)
        await m.answer(screen(
            "Stars возвращены",
            f"{field('ID', row[0])}<br/>{field('Платёж', charge)}<br/><br/>"
            "<i>Оплаченные дни доступа списаны.</i>"),
            parse_mode="HTML", link_preview_options=PREVIEW_OFF)

    return router
