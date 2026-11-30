"""Команды бота. Всё работает только в личке и только для допущенных ID."""
import logging
import math

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions,
    Message,
)

from access import Access, Promo, User, marketplace_currency
from billing import Billing, date, pay_keyboard
from keyboards import (
    admin_menu, back_to_menu, main_menu, marketplaces_menu, promo_menu, promos_menu,
    settings_menu, status_menu,
)
from stars import Stars
from stats import Stats
from ui import escape, field, screen, status

log = logging.getLogger("handlers")

PREVIEW_OFF = LinkPreviewOptions(is_disabled=True)


async def reply(message: Message, text: str,
                keyboard: InlineKeyboardMarkup | None = None) -> None:
    await message.answer(
        text, reply_markup=keyboard, parse_mode="HTML", link_preview_options=PREVIEW_OFF)


async def edit(query: CallbackQuery, text: str,
               keyboard: InlineKeyboardMarkup | None = None) -> None:
    message = query.message
    if not isinstance(message, Message):
        return
    try:
        await query.bot.edit_message_text(
            chat_id=message.chat.id, message_id=message.message_id, text=text,
            reply_markup=keyboard, parse_mode="HTML", link_preview_options=PREVIEW_OFF)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("Не удалось обновить сообщение, отправляю новый экран: %s", exc)
            await query.bot.send_message(
                chat_id=message.chat.id, text=text, reply_markup=keyboard,
                parse_mode="HTML", link_preview_options=PREVIEW_OFF)


def numbers(args: str | None, count: int) -> list[float] | None:
    try:
        values = [float(x.replace(",", ".")) for x in (args or "").split()]
    except ValueError:
        return None
    ok = len(values) == count and all(math.isfinite(v) and v >= 0 for v in values)
    return values if ok else None


def build_router(access: Access, billing: Billing | None = None,
                 stats: Stats | None = None, stars: Stars | None = None) -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private", F.from_user)

    async def allowed(m: Message) -> bool:
        return access.get(m.from_user.id) is not None

    async def admin(m: Message) -> bool:
        return access.is_admin(m.from_user.id)

    def help_text(user_id: int) -> str:
        body = (
            "<b>Быстрый старт</b>\n"
            "1. Откройте «Площадки и фильтры».\n"
            "2. Настройте ROI, цену и float.\n"
            "3. Получайте только подтверждённые выгодные лоты.\n\n"
            "<b>Основные команды</b>\n"
            "<code>/settings</code> — персональные фильтры\n"
            "<code>/status</code> — статистика мониторинга\n"
            "<code>/roi 12</code> — минимальный ROI, %\n"
            "<code>/price 5 300</code> — цена Skinport\n"
            "<code>/marketprice csfloat 5 300</code> — цена площадки\n"
            "<code>/marketfloat csfloat 0 0.5</code> — float площадки\n"
            "<code>/pause</code> / <code>/resume</code> — сигналы")
        if stars or billing or access.cfg.sales_contact:
            body += "\n<code>/buy</code> — продлить доступ"
            body += "\n<code>/promo КОД</code> — применить промокод"
            body += "\n<code>/promo_off</code> — отключить активный промокод"
        if access.is_admin(user_id):
            body += (
                "\n\n<b>Администрирование</b>\n"
                "<code>/invite</code> — одноразовое приглашение\n"
                "<code>/sub ID</code> — выдать доступ\n"
                "<code>/users</code> — участники\n"
                "<code>/revoke ID</code> — отозвать доступ\n"
                "<code>/promo_new КОД СКИДКА</code> — создать промокод\n"
                "<code>/promos</code> — список промокодов\n"
                "<code>/promo_disable КОД</code> — отключить промокод")
            if stars:
                body += "\n<code>/refund КОД</code> — вернуть Stars"
        return screen("Справка", body, "Всё управление — в одном меню")

    def home_keyboard(user_id: int) -> InlineKeyboardMarkup:
        user = access.get(user_id)
        can_sell = bool(stars or billing or access.cfg.sales_contact)
        can_buy = can_sell and not access.is_banned(user_id) and not (
            user and user.expires_at is None)
        return main_menu(bool(user), can_buy, access.is_admin(user_id))

    def home_text(user_id: int, title: str = "Главное меню") -> str:
        user = access.get(user_id)
        if user is None:
            return screen("Доступ закрыт", "Откройте бота по действующей ссылке-приглашению.")
        enabled = sum(
            bool((settings := access.market_settings(user_id, provider)) and settings.enabled)
            for provider in ("skinport", "bitskins", "csfloat"))
        access_text = "бессрочно" if user.expires_at is None else f"до {date(user.expires_at)}"
        body = (
            f"Привет, <b>{escape(user.name)}</b>.\n\n"
            f"{status(not user.paused, 'сигналы включены', 'сигналы на паузе')}\n"
            f"{field('Активные площадки', f'{enabled} из 3')}\n"
            f"{field('Минимальный ROI', f'{user.min_roi:.0%}')}\n"
            f"{field('Базовый диапазон', f'{user.min_price:g}–{user.max_price:g} {access.cfg.currency}')}\n"
            f"{field('Доступ', access_text)}\n\n"
            "<i>Бот следит за рынком и присылает лот только после подтверждения.</i>")
        return screen(title, body, "Ваш персональный мониторинг рынка")

    def settings_text(u: User) -> str:
        access_text = "бессрочно" if u.expires_at is None else f"до {date(u.expires_at)}"
        body = (
            f"<b>Сигналы: {'включены' if not u.paused else 'на паузе'}</b>\n"
            f"{field('Минимальный ROI', f'{u.min_roi * 100:g}%')}\n"
            f"{field('Диапазон Skinport', f'{u.min_price:g}–{u.max_price:g} {access.cfg.currency}')}\n"
            f"{field('Доступ', access_text)}\n\n"
            "<i>ROI: <code>/roi 12</code>\n"
            "Цена Skinport: <code>/price 5 300</code></i>")
        return screen("Настройки сигналов", body, "Персональные фильтры применяются только к вам")

    def marketplace_keyboard(user_id: int) -> InlineKeyboardMarkup:
        return marketplaces_menu(*[
            bool((settings := access.market_settings(user_id, provider)) and settings.enabled)
            for provider in ("skinport", "bitskins", "csfloat")
        ])

    def marketplaces_text(user_id: int) -> str:
        blocks = []
        for provider, name in (
                ("skinport", "Skinport"), ("bitskins", "BitSkins"), ("csfloat", "CSFloat")):
            s = access.market_settings(user_id, provider)
            if not s:
                continue
            currency = marketplace_currency(provider, access.cfg)
            wear = (f"{s.min_float:g}–{s.max_float:g}"
                    if s.min_float is not None and s.max_float is not None else "без ограничений")
            blocks.append(
                f"<b>{name}</b>  {status(s.enabled, 'включена', 'выключена')}\n"
                f"{field('Цена', f'{s.min_price:g}–{s.max_price:g} {currency}')}\n"
                f"{field('Float', wear)}")
        user = access.get(user_id)
        body = "\n\n".join(blocks)
        body += (
            f"\n\n{field('Общий ROI', f'{user.min_roi:.0%}' if user else '—')}\n"
            "<i>Нажмите на площадку, чтобы включить или выключить её.\n"
            "Цена: <code>/marketprice csfloat 5 300</code>\n"
            "Float: <code>/marketfloat csfloat 0 0.5</code></i>")
        return screen("Площадки и фильтры", body, "Каждый рынок настраивается отдельно")

    def users_text() -> str:
        users = access.users()
        rows = []
        size = 0
        for u in users:
            row = (
                f"<code>{u.user_id}</code> — {escape(u.name)} · "
                f"{'до ' + date(u.expires_at) if u.expires_at else 'бессрочно'}"
                f"{' · пауза' if u.paused else ''}")
            if size + len(row) > 3400:
                break
            rows.append(row)
            size += len(row) + 5
        if rows:
            body = "\n".join(rows)
        else:
            body = "<i>Активных участников пока нет.</i>"
        if len(rows) < len(users):
            body += (f"\n\n<i>Показано {len(rows)} из {len(users)}. "
                     "Список сокращён из-за лимита Telegram.</i>")
        return screen("Участники", body, f"Всего: {len(users)}")

    def promos_text() -> str:
        promos = access.list_promos()
        if not promos:
            body = (
                "<i>Промокодов пока нет.</i>\n\n"
                "Создание: <code>/promo_new SALE20 20</code>\n"
                "Автокод: <code>/promo_new 20</code>")
            return screen("Промокоды", body, "Неограниченные реферальные коды")
        rows = []
        size = 0
        for promo in promos:
            state = "активен" if promo.active else "отключён"
            row = (
                f"<code>{escape(promo.code)}</code> · −{promo.percent}% · "
                f"{state} · активаций: {promo.uses}")
            if size + len(row) > 3200:
                break
            rows.append(row)
            size += len(row) + 5
        body = "\n".join(rows)
        if len(rows) < len(promos):
            body += "\n\n<i>Список сокращён из-за лимита Telegram.</i>"
        body += (
            "\n\n<i>Лимит активаций не задан. Один пользователь может "
            "использовать каждый код только один раз.</i>")
        return screen("Промокоды", body, f"Всего: {len(promos)}")

    def promo_text(user_id: int) -> str:
        promo = access.pending_promo(user_id)
        if not promo:
            return screen(
                "Промокод",
                "Отправьте <code>/promo КОД</code>, чтобы применить скидку.\n\n"
                "<i>Один код можно активировать один раз на аккаунт. "
                "Скидка применится к следующему счёту.</i>",
                "Промокод на скидку")
        if not promo.active:
            return screen(
                "Промокод отключён",
                f"{field('Код', promo.code)}\n\n"
                "<i>Администратор отключил этот код. Нажмите «Отключить промокод», "
                "чтобы активировать другой.</i>",
                "Скидка больше не действует")
        return screen(
            "Промокод активен",
            f"{field('Код', promo.code)}\n{field('Скидка', f'−{promo.percent}%')}\n\n"
            "<i>Скидка применится при оплате Stars или Crypto Bot. "
            "После оплаты промокод будет использован.</i>",
            "Готово к оплате")

    def promo_created_text(promo: Promo) -> str:
        return screen(
            "Промокод создан",
            f"{field('Код', promo.code)}\n{field('Скидка', f'−{promo.percent}%')}\n"
            f"{field('Лимит активаций', 'неограниченный')}\n\n"
            "<i>Пользователи активируют его командой /promo КОД. "
            "На один аккаунт — одно использование.</i>",
            "Реферальный промокод готов")

    async def invite_text(me, code: str) -> str:
        hours = access.cfg.invite_ttl // 3600
        body = (
            f"<code>https://t.me/{escape(me.username)}?start={escape(code)}</code>\n\n"
            f"{field('Срок действия', f'{hours} ч.')}\n"
            f"{field('Использование', 'одноразовое')}\n\n"
            "<i>Доступ получит первый, кто откроет ссылку и нажмёт Start.</i>")
        return screen("Приглашение создано", body, "Передайте ссылку новому участнику")

    def status_text() -> str:
        body = (f"<pre>{escape(stats.text())}</pre>" if stats else
                "<i>Статистика пока недоступна.</i>")
        return screen("Статус мониторинга", body, "Данные с момента запуска процесса")

    def purchase_text(user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
        if access.is_banned(user_id):
            return screen("Доступ заблокирован", "Обратитесь к администратору."), back_to_menu()
        user = access.get(user_id)
        if user and user.expires_at is None:
            return screen("Подписка", "У вас бессрочный доступ.", "Ничего продлевать не нужно"), back_to_menu()
        if stars:
            return stars.offer(user_id, billing is not None)
        if billing:
            quote = billing.quote(user_id)
            extra = (f"\n{field('Менеджер', access.cfg.sales_contact)}"
                     if access.cfg.sales_contact else "")
            body = (
                f"{field('Срок доступа', f'{access.cfg.sub_days} дней')}\n"
                f"{field('Стоимость', f'{quote.amount} {access.cfg.sub_asset}')}"
                f"{extra}")
            if quote.promo:
                body += (
                    f"\n{field('Промокод', quote.promo.code)}\n"
                    f"{field('Скидка', f'−{quote.promo.percent}%')}\n"
                    f"{field('Базовая стоимость', f'{quote.base_amount} {access.cfg.sub_asset}')}")
            body += "\n\n<i>Оплата через Crypto Bot. Доступ откроется автоматически.</i>"
            return screen("Подписка SnapBid", body, "Больше сигналов — больше возможностей"), InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="Перейти к оплате", callback_data="buy")],
                    [InlineKeyboardButton(text="Промокод", callback_data="menu:promo")],
                    [InlineKeyboardButton(text="В главное меню", callback_data="menu:home")],
                ])
        if access.cfg.sales_contact:
            return sales_text(user_id), back_to_menu()
        return screen("Подписка", "Покупка сейчас недоступна."), back_to_menu()

    async def send_invoice(user, chat: Message, query: CallbackQuery | None = None):
        if access.is_banned(user.id):
            text = screen("Доступ заблокирован", "Обратитесь к администратору.")
            return await (edit(query, text) if query else reply(chat, text))
        current = access.get(user.id)
        if current and current.expires_at is None:
            text = screen("Подписка", "У вас бессрочный доступ.")
            return await (edit(query, text) if query else reply(chat, text))
        try:
            url = await billing.invoice_url(user.id, user.full_name)
        except Exception as e:
            log.warning("Счёт не создан: %s", e)
            text = screen("Ошибка оплаты", "Не удалось создать счёт. Попробуйте позже.")
            return await (edit(query, text) if query else reply(chat, text))
        quote = billing.quote(user.id)
        body = (
            f"{field('Срок доступа', f'{billing.cfg.sub_days} дней')}\n"
            f"{field('Стоимость', f'{quote.amount} {billing.cfg.sub_asset}')}")
        if quote.promo:
            body += (
                f"\n{field('Промокод', quote.promo.code)}\n"
                f"{field('Скидка', f'−{quote.promo.percent}%')}")
        body += "\n\n<i>Счёт действует 1 час. Доступ откроется автоматически после оплаты.</i>"
        text = screen("Счёт создан", body, "Остался только один шаг")
        keyboard = pay_keyboard(url)
        if query:
            return await edit(query, text, keyboard)
        await reply(chat, text, keyboard)

    def sales_text(user_id: int) -> str:
        c = access.cfg
        body = (
            f"{field('Срок доступа', f'{c.sub_days} дней')}\n"
            f"{field('Стоимость', f'{c.sub_price} $')}\n"
            f"{field('Менеджер', c.sales_contact)}\n"
            f"{field('Ваш ID', user_id)}\n\n"
            "<i>Отправьте ID менеджеру при оформлении подписки.</i>")
        return screen("Подписка SnapBid", body, "Персональные сигналы о выгодных лотах CS2")

    if access.cfg.sales_contact and not billing:
        @router.message(Command("buy"))
        async def buy_manual(m: Message):
            uid = m.from_user.id
            if access.is_banned(uid):
                return await reply(m, screen("Доступ заблокирован", "Обратитесь к администратору."))
            user = access.get(uid)
            if user and user.expires_at is None:
                return await reply(m, screen("Подписка", "У вас бессрочный доступ."))
            await reply(m, sales_text(uid), back_to_menu())

    if billing:
        @router.message(Command("buy"))
        async def buy(m: Message):
            await send_invoice(m.from_user, m)

        @router.callback_query(F.data == "buy")
        async def buy_button(q: CallbackQuery):
            if not isinstance(q.message, Message) or q.message.chat.type != "private":
                return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
            await q.answer()
            await send_invoice(q.from_user, q.message, q)

    if stars or billing or access.cfg.sales_contact:
        @router.message(Command("support", "paysupport"))
        async def support(m: Message):
            text = (m.text or "").partition(" ")[2].strip()
            if not text:
                contact = access.cfg.sales_contact
                body = (
                    "Опишите вопрос после команды: <code>/paysupport текст</code>"
                    + (f"\n{field('Менеджер', contact)}" if contact else "")
                    + "\n\n<i>Поддержка Telegram с покупками в этом боте не помогает.</i>")
                return await reply(m, screen("Поддержка", body))
            await m.bot.send_message(
                access.cfg.admin_id,
                screen("Новый вопрос", f"{field('ID', m.from_user.id)}\n"
                        f"{field('Пользователь', m.from_user.full_name)}\n\n"
                        f"<pre>{escape(text[:3000])}</pre>"),
                parse_mode="HTML", link_preview_options=PREVIEW_OFF)
            await reply(m, screen("Сообщение отправлено", "Администратор получил ваш вопрос."))

    @router.message(Command("promo"))
    async def promo(m: Message, command: CommandObject):
        uid = m.from_user.id
        if access.is_banned(uid):
            return await reply(m, screen("Доступ заблокирован", "Обратитесь к администратору."))
        code = (command.args or "").strip()
        if not code:
            return await reply(m, promo_text(uid),
                               promo_menu(access.pending_promo(uid) is not None))
        try:
            active = access.redeem_promo(code, uid)
        except (ValueError, PermissionError) as exc:
            return await reply(m, screen(
                "Промокод не активирован", escape(str(exc)),
                "Проверьте код и попробуйте ещё раз"),
                promo_menu(access.pending_promo(uid) is not None))
        await reply(m, screen(
            "Промокод активирован",
            f"{field('Код', active.code)}\n{field('Скидка', f'−{active.percent}%')}\n\n"
            "<i>Откройте /buy, чтобы оплатить со скидкой.</i>",
            "Скидка готова к использованию"), promo_menu(True))

    @router.message(Command("promo_off"))
    async def promo_off(m: Message):
        uid = m.from_user.id
        if access.is_banned(uid):
            return await reply(m, screen("Доступ заблокирован", "Обратитесь к администратору."))
        changed = access.cancel_promo(uid)
        text = ("Промокод отключён." if changed else "Активного промокода нет.")
        await reply(m, screen("Промокод", text), promo_menu(False))

    @router.message(CommandStart())
    async def start(m: Message, command: CommandObject):
        uid = m.from_user.id
        if access.get(uid):
            return await reply(m, home_text(uid), home_keyboard(uid))
        if command.args and access.redeem(command.args, uid, m.from_user.full_name):
            await reply(m, home_text(uid, "Доступ открыт"), home_keyboard(uid))
            await m.bot.send_message(
                access.cfg.admin_id,
                screen("Новый участник", f"{field('Имя', m.from_user.full_name)}\n"
                        f"{field('ID', uid)}"), parse_mode="HTML")
            return
        if access.is_banned(uid):
            return await reply(m, screen("Доступ заблокирован", "Обратитесь к администратору."))
        if stars or billing or access.cfg.sales_contact:
            text, keyboard = purchase_text(uid)
            return await reply(m, text, keyboard)
        await reply(m, screen("Доступ закрыт", "Нет доступа."))

    @router.callback_query(F.data == "menu:home")
    async def menu_home(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        uid = q.from_user.id
        if access.is_banned(uid):
            await q.answer("Доступ заблокирован. Обратитесь к администратору.", show_alert=True)
            return
        await q.answer()
        if access.get(uid):
            await edit(q, home_text(uid), home_keyboard(uid))
        else:
            text, keyboard = purchase_text(uid)
            await edit(q, text, keyboard)

    @router.callback_query(F.data == "menu:buy")
    async def menu_buy(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        uid = q.from_user.id
        if access.is_banned(uid):
            return await q.answer("Доступ заблокирован. Обратитесь к администратору.",
                                  show_alert=True)
        await q.answer()
        text, keyboard = purchase_text(uid)
        await edit(q, text, keyboard)

    @router.callback_query(F.data == "menu:promo")
    async def menu_promo(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if access.is_banned(q.from_user.id):
            return await q.answer("Доступ заблокирован. Обратитесь к администратору.",
                                  show_alert=True)
        await q.answer()
        await edit(q, promo_text(q.from_user.id),
                   promo_menu(access.pending_promo(q.from_user.id) is not None))

    @router.callback_query(F.data == "promo:off")
    async def promo_off_button(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if access.is_banned(q.from_user.id):
            return await q.answer("Доступ заблокирован. Обратитесь к администратору.",
                                  show_alert=True)
        changed = access.cancel_promo(q.from_user.id)
        await q.answer("Промокод отключён." if changed else "Активного промокода нет.")
        await edit(q, promo_text(q.from_user.id), promo_menu(False))

    @router.callback_query(F.data == "menu:status")
    async def menu_status(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.get(q.from_user.id):
            return await q.answer("Доступ закрыт.", show_alert=True)
        await q.answer()
        await edit(q, status_text(), status_menu())

    @router.callback_query(F.data == "menu:settings")
    async def menu_settings(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        user = access.get(q.from_user.id)
        if user is None:
            return await q.answer("Доступ закрыт.", show_alert=True)
        await q.answer()
        await edit(q, settings_text(user), settings_menu(user.paused))

    @router.callback_query(F.data == "markets:open")
    async def menu_markets(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        user = access.get(q.from_user.id)
        if user is None:
            return await q.answer("Доступ закрыт.", show_alert=True)
        await q.answer()
        await edit(q, marketplaces_text(user.user_id), marketplace_keyboard(user.user_id))

    @router.callback_query(F.data.in_({
        "markets:toggle:skinport", "markets:toggle:dmarket",
        "markets:toggle:bitskins", "markets:toggle:csfloat"}))
    async def toggle_market(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        user = access.get(q.from_user.id)
        if user is None:
            return await q.answer("Доступ закрыт.", show_alert=True)
        provider = q.data.rsplit(":", 1)[1]
        settings = access.market_settings(user.user_id, provider)
        if settings is None:
            return await q.answer("Настройки площадки недоступны.", show_alert=True)
        try:
            access.set_market_enabled(user.user_id, provider, not settings.enabled)
        except ValueError as exc:
            return await q.answer(str(exc), show_alert=True)
        await q.answer("Настройки площадки обновлены.")
        await edit(q, marketplaces_text(user.user_id), marketplace_keyboard(user.user_id))

    @router.callback_query(F.data == "markets:filters:dmarket")
    async def menu_dmarket_filters(q: CallbackQuery):
        return await q.answer(
            "DMarket отключён для пользователей из России и Беларуси.",
            show_alert=True)

    @router.callback_query(F.data.in_({"settings:pause", "settings:resume"}))
    async def menu_pause(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        user = access.get(q.from_user.id)
        if user is None:
            return await q.answer("Доступ закрыт.", show_alert=True)
        paused = q.data == "settings:pause"
        access.set_paused(q.from_user.id, paused)
        user = access.get(q.from_user.id)
        if user is None:
            return await q.answer("Доступ истёк.", show_alert=True)
        await q.answer("Сигналы поставлены на паузу." if paused else "Сигналы включены.")
        await edit(q, settings_text(user), settings_menu(user.paused))

    @router.callback_query(F.data == "menu:admin")
    async def menu_admin(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        await q.answer()
        body = (
            f"{field('Участников', len(access.users()))}\n"
            f"{field('Платёжная система', 'Telegram Stars' if stars else 'не подключена')}\n\n"
            "<i>Управление доступом, приглашениями и возвратами.</i>")
        await edit(q, screen("Админ-панель", body, "Управление сообществом SnapBid"),
                   admin_menu(bool(stars)))

    @router.callback_query(F.data == "admin:users")
    async def menu_users(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        await q.answer()
        await edit(q, users_text(), admin_menu(bool(stars)))

    @router.callback_query(F.data == "admin:invite")
    async def menu_invite(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        await q.answer("Одноразовая ссылка создана.")
        me = await q.bot.me()
        await edit(q, await invite_text(me, access.create_invite()), admin_menu(bool(stars)))

    @router.callback_query(F.data.in_({
        "admin:usage:sub", "admin:usage:revoke", "admin:usage:refund"}))
    async def menu_admin_usage(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        if q.data == "admin:usage:refund" and not stars:
            return await q.answer("Возврат Stars сейчас недоступен.", show_alert=True)
        details = {
            "admin:usage:sub": ("Выдача доступа", "/sub USER_ID",
                                "Выдать или продлить подписку на настроенный срок."),
            "admin:usage:revoke": ("Отзыв доступа", "/revoke USER_ID",
                                   "Новые сигналы перестанут приходить сразу после отзыва."),
            "admin:usage:refund": ("Возврат Stars", "/refund CHARGE_ID",
                                   "Вернуть платёж и списать выданный срок доступа."),
        }
        title, command, note = details[q.data]
        await q.answer()
        body = (f"{field('Формат команды', command)}\n\n<i>{note}</i>")
        await edit(q, screen(title, body, "Инструменты администратора"), admin_menu(bool(stars)))

    @router.callback_query(F.data == "admin:promos")
    async def menu_promos(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        await q.answer()
        await edit(q, promos_text(), promos_menu(access.list_promos()))

    @router.callback_query(F.data == "admin:promo:new")
    async def menu_promo_new(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        await q.answer()
        body = (
            "Свой код: <code>/promo_new SALE20 20</code>\n"
            "Автоматический код: <code>/promo_new 20</code>\n\n"
            "<i>СКИДКА — процент от 1 до 99. Лимит активаций не задаётся: "
            "код можно распространять без ограничений.</i>")
        await edit(q, screen("Создание промокода", body, "Реферальная скидка"),
                   promos_menu(access.list_promos()))

    @router.callback_query(F.data.startswith("admin:promo:disable:"))
    async def menu_promo_disable(q: CallbackQuery):
        if not isinstance(q.message, Message) or q.message.chat.type != "private":
            return await q.answer("Сообщение устарело. Нажмите /start.", show_alert=True)
        if not access.is_admin(q.from_user.id):
            return await q.answer("Недостаточно прав.", show_alert=True)
        code = q.data.removeprefix("admin:promo:disable:")
        changed = access.disable_promo(code)
        await q.answer("Промокод отключён." if changed else "Промокод уже отключён.")
        await edit(q, promos_text(), promos_menu(access.list_promos()))

    @router.callback_query()
    async def stale_callback(q: CallbackQuery):
        await q.answer("Кнопка устарела. Нажмите /start.", show_alert=True)

    # Всё, что ниже, для посторонних не существует
    @router.message(Command("invite"), admin)
    async def invite(m: Message):
        me = await m.bot.me()
        await reply(m, await invite_text(me, access.create_invite()), admin_menu(bool(stars)))

    @router.message(Command("sub"), admin)
    async def subscribe(m: Message, command: CommandObject):
        arg = (command.args or "").strip()
        if not (arg.isascii() and arg.isdecimal() and 0 < int(arg) < 2**53):
            return await reply(m, screen(
                "Выдача доступа", "Неверный ID.\n\nПример: <code>/sub 123456789</code>"))
        uid = int(arg)
        expires = access.subscribe(uid, access.cfg.sub_days)
        if expires == float("inf"):
            return await reply(m, screen(
                "Выдача доступа", "У этого ID уже бессрочный доступ."))
        await reply(m, screen(
            "Доступ выдан", f"ID <code>{uid}</code>: подписка до {escape(date(expires))}",
            "Участник получит уведомление"), admin_menu(bool(stars)))
        try:
            await m.bot.send_message(
                uid, screen("Подписка активна", f"{field('Действует до', date(expires))}",
                            "Команды и настройки: /start"), parse_mode="HTML",
                link_preview_options=PREVIEW_OFF)
        except Exception as e:
            log.warning("Не удалось уведомить %s: %s", uid, e)
            await reply(m, screen(
                "Уведомление не доставлено",
                "Пусть участник откроет бота и нажмёт Start."))

    @router.message(Command("users"), admin)
    async def users(m: Message):
        await reply(m, users_text(), admin_menu(bool(stars)))

    @router.message(Command("revoke"), admin)
    async def revoke(m: Message, command: CommandObject):
        arg = (command.args or "").strip()
        ok = (arg.isascii() and arg.isdecimal() and 0 < int(arg) < 2**53
              and access.revoke(int(arg)))
        if ok:
            text = screen("Доступ отозван", f"ID <code>{escape(arg)}</code> больше не получает сигналы.")
        else:
            text = screen(
                "Пользователь не найден", "Не найдено. Пример: <code>/revoke 123456789</code>")
        await reply(m, text, admin_menu(bool(stars)))

    @router.message(Command("promo_new"), admin)
    async def promo_new(m: Message, command: CommandObject):
        parts = (command.args or "").split()
        if len(parts) == 1 and parts[0].isascii() and parts[0].isdecimal():
            code, raw_percent = None, parts[0]
        elif len(parts) == 2:
            code, raw_percent = parts
        else:
            return await reply(m, screen(
                "Создание промокода",
                "Свой код: <code>/promo_new SALE20 20</code>\n"
                "Автокод: <code>/promo_new 20</code>\n\n"
                "<i>Второе число — скидка от 1 до 99%.</i>"), admin_menu(bool(stars)))
        try:
            promo = access.create_promo(code, int(raw_percent))
        except ValueError as exc:
            return await reply(m, screen(
                "Промокод не создан", escape(str(exc))), admin_menu(bool(stars)))
        await reply(m, promo_created_text(promo), promos_menu(access.list_promos()))

    @router.message(Command("promos"), admin)
    async def promos(m: Message):
        await reply(m, promos_text(), promos_menu(access.list_promos()))

    @router.message(Command("promo_disable"), admin)
    async def promo_disable(m: Message, command: CommandObject):
        code = (command.args or "").strip()
        changed = bool(code) and access.disable_promo(code)
        text = (f"Промокод <code>{escape(code.upper())}</code> отключён." if changed else
                "Промокод не найден или уже отключён.")
        await reply(m, screen("Промокоды", text), promos_menu(access.list_promos()))

    @router.message(Command("settings"), allowed)
    async def settings(m: Message):
        u = access.get(m.from_user.id)
        if u is None:
            return await reply(m, screen("Доступ закрыт", "Нет доступа."))
        await reply(m, settings_text(u), settings_menu(u.paused))

    @router.message(Command("status"), allowed)
    async def status_command(m: Message):
        await reply(m, status_text(), status_menu())

    @router.message(Command("roi"), allowed)
    async def roi(m: Message, command: CommandObject):
        v = numbers(command.args, 1)
        if not v or not 1 <= v[0] <= 500:
            return await reply(m, screen(
                "Настройка ROI", "Пример: <code>/roi 12</code>\nДопустимо: от 1 до 500."))
        access.set_roi(m.from_user.id, v[0] / 100)
        user = access.get(m.from_user.id)
        await reply(m, screen(
            "Настройка обновлена", f"Минимальная прибыль: <b>{v[0]:g}%</b>"),
            settings_menu(user.paused) if user else None)

    @router.message(Command("price"), allowed)
    async def price(m: Message, command: CommandObject):
        v = numbers(command.args, 2)
        if not v or v[0] >= v[1]:
            return await reply(m, screen(
                "Диапазон Skinport", "Пример: <code>/price 5 300</code>"))
        access.set_price(m.from_user.id, *v)
        user = access.get(m.from_user.id)
        await reply(m, screen(
            "Настройка обновлена",
            f"Цена: <b>{v[0]:g}–{v[1]:g} {escape(access.cfg.currency)}</b>"),
            settings_menu(user.paused) if user else None)

    @router.message(Command("marketprice", "marketfloat"), allowed)
    async def market_filter(m: Message, command: CommandObject):
        provider, _, args = (command.args or "").strip().partition(" ")
        provider = provider.lower()
        providers = ("bitskins", "csfloat")
        if (provider in providers and command.command == "marketfloat"
                and args.strip().lower() == "off"):
            access.clear_market_float(m.from_user.id, provider)
            return await reply(m, screen(
                "Фильтр обновлён", f"{escape(provider)}: фильтр float выключен."))
        values = numbers(args, 2)
        if provider not in providers or not values or values[0] >= values[1]:
            example = ("5 300" if command.command == "marketprice" else "0 0.5")
            return await reply(m, screen(
                "Фильтр площадки",
                f"Пример: <code>/{command.command} csfloat {example}</code>"))
        try:
            if command.command == "marketprice":
                access.set_market_price(m.from_user.id, provider, *values)
                unit = " " + marketplace_currency(provider, access.cfg)
                label = "Цена"
            else:
                access.set_market_float(m.from_user.id, provider, *values)
                unit = " float"
                label = "Float"
        except ValueError:
            return await reply(m, screen("Ошибка диапазона", "Неверный диапазон."))
        await reply(m, screen(
            "Настройка обновлена",
            f"{escape(provider)}: <b>{label} {values[0]:g}–{values[1]:g}{escape(unit)}</b>"))

    @router.message(Command("pause", "resume"), allowed)
    async def pause(m: Message, command: CommandObject):
        paused = command.command == "pause"
        access.set_paused(m.from_user.id, paused)
        user = access.get(m.from_user.id)
        if user is None:
            return await reply(m, screen("Доступ закрыт", "Нет доступа."))
        await reply(m, settings_text(user), settings_menu(user.paused))

    @router.message(allowed)
    async def fallback(m: Message):
        await reply(m, help_text(m.from_user.id), home_keyboard(m.from_user.id))

    return router
