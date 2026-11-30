import asyncio
import sqlite3
from datetime import datetime
from html.parser import HTMLParser

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from access import Access
from config import Config
from handlers import build_router
from journal import Journal
from main import handle_event
from notifier import Notifier
from stars import Stars, build_stars_router
from stats import Stats
from test_bot import book, sale

ADMIN, GUEST, STRANGER = 1354713977, 222, 333
CFG = Config(admin_id=ADMIN, sub_days=30, sales_contact="", stars_price=0)


class TelegramHTMLParser(HTMLParser):
    allowed = {
        "b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "span", "a",
        "tg-spoiler", "tg-emoji", "tg-time", "code", "pre", "blockquote",
    }

    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        assert tag in self.allowed, f"Unsupported Telegram HTML tag: {tag}"
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f"Invalid Telegram HTML nesting: {tag}"
        self.stack.pop()


def assert_telegram_html(text: str) -> None:
    parser = TelegramHTMLParser()
    parser.feed(text)
    parser.close()
    assert not parser.stack, "Unclosed Telegram HTML tag"


class FakeSession(BaseSession):
    """Подменяет Telegram: запоминает исходящие сообщения."""
    def __init__(self):
        super().__init__()
        self.sent = []
        self.edits = []
        self.markups = []
        self.answers = []

    def validate_text(self, method):
        if getattr(method, "parse_mode", None) == "HTML":
            assert_telegram_html(method.text)

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            return User(id=1, is_bot=True, first_name="b", username="test_bot")
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method.text)
            return True
        if isinstance(method, EditMessageText):
            self.validate_text(method)
            self.edits.append((method.chat_id, method.message_id, method.text))
            self.sent.append((method.chat_id, method.text))
            self.markups.append(method.reply_markup)
            return None
        assert isinstance(method, SendMessage)
        self.validate_text(method)
        self.sent.append((method.chat_id, method.text))
        self.markups.append(method.reply_markup)
        return None

    async def stream_content(self, *a, **kw):
        yield b""

    async def close(self):
        pass


def setup(cfg=CFG, stats=None, with_stars=False):
    journal = Journal(":memory:")
    access = Access(journal.db, cfg)
    stars = Stars(access) if with_stars else None
    session = FakeSession()
    bot = Bot("1:test", session=session)
    dp = Dispatcher()
    if stars:
        dp.include_router(build_stars_router(stars))
    dp.include_router(build_router(access, stats=stats, stars=stars))

    async def say(uid, text, chat_type="private"):
        session.sent.clear()
        msg = Message(message_id=1, date=datetime.now(), text=text,
                      chat=Chat(id=uid, type=chat_type),
                      from_user=User(id=uid, is_bot=False, first_name=f"u{uid}"))
        await dp.feed_update(bot, Update(update_id=1, message=msg))
        return list(session.sent)

    async def tap(uid, data, with_message=True):
        session.sent.clear()
        user = User(id=uid, is_bot=False, first_name=f"u{uid}")
        bot_user = User(id=1, is_bot=True, first_name="b", username="test_bot")
        message = Message(
            message_id=1, date=datetime.now(), text="old menu",
            chat=Chat(id=uid, type="private"), from_user=bot_user).as_(bot)
        query = CallbackQuery(
            id="callback", from_user=user, chat_instance="c", data=data,
            message=message if with_message else None)
        await dp.feed_update(bot, Update(update_id=2, callback_query=query))
        return list(session.sent)

    return journal, access, bot, session, say, tap


def test_invite_first_only_and_permissions():
    async def run():
        _, access, _, _, say, _ = setup()
        response = await say(STRANGER, "/start")
        assert len(response) == 1 and "Нет доступа." in response[0][1]
        for cmd in ("/invite", "/users", "/settings", "/roi 5", "hi"):
            assert await say(STRANGER, cmd) == []
        link = next(line for line in (await say(ADMIN, "/invite"))[0][1].splitlines()
                    if "https://t.me/" in line)
        code = link.split("start=")[1].split("<")[0]
        await say(ADMIN, f"/start {code}")  # у админа ссылка не сгорает
        assert "Доступ открыт" in (await say(GUEST, f"/start {code}"))[0][1]
        reused = await say(STRANGER, f"/start {code}")
        assert len(reused) == 1 and "Нет доступа." in reused[0][1]
        assert {u.user_id for u in access.users()} == {ADMIN, GUEST}
        assert "/invite" not in (await say(GUEST, "/start"))[0][1]
        await say(GUEST, "/invite")
        assert access.db.execute("select count(*) from invites").fetchone()[0] == 1
        await say(GUEST, f"/revoke {ADMIN}")
        await say(ADMIN, f"/revoke {ADMIN}")
        assert access.get(ADMIN)
        await say(ADMIN, f"/revoke {GUEST}")
        assert access.get(GUEST) is None
        assert "Доступ заблокирован" in (await say(GUEST, f"/start {code}"))[0][1]
        assert await say(ADMIN, "/settings", chat_type="group") == []
    asyncio.run(run())


def test_expired_invite():
    _, access, *_ = setup()
    code = access.create_invite()
    access.db.execute("update invites set created = 0")
    assert not access.redeem(code, GUEST, "g")


def test_promo_codes_are_unlimited_but_single_use_per_user():
    access = Access(sqlite3.connect(":memory:"), CFG)
    promo = access.create_promo("friends", 25)
    assert promo == access.get_promo("FRIENDS")

    for uid in range(1000, 1010):
        assert access.redeem_promo(" friends ", uid).percent == 25
        assert access.active_promo(uid).code == "FRIENDS"
    assert access.get_promo("friends").uses == 10

    with pytest.raises(ValueError, match="уже активировали"):
        access.redeem_promo("FRIENDS", 1000)
    with pytest.raises(ValueError, match="уже есть активный"):
        access.create_promo("OTHER", 10)
        access.redeem_promo("OTHER", 1000)

    assert access.consume_promo(1000, "FRIENDS")
    assert access.active_promo(1000) is None
    assert not access.consume_promo(1000, "FRIENDS")
    with pytest.raises(ValueError, match="уже активировали"):
        access.redeem_promo("FRIENDS", 1000)
    assert access.cancel_promo(1001)
    with pytest.raises(ValueError, match="уже активировали"):
        access.redeem_promo("FRIENDS", 1001)

    assert access.disable_promo("friends")
    assert not access.get_promo("friends").active
    with pytest.raises(ValueError, match="не найден или отключён"):
        access.redeem_promo("FRIENDS", 2000)

    access.create_promo("OLDCODE", 10)
    access.redeem_promo("OLDCODE", 2001)
    access.disable_promo("OLDCODE")
    assert access.active_promo(2001) is None
    assert access.pending_promo(2001).active is False
    assert access.cancel_promo(2001)


def test_promo_commands_and_permissions():
    async def run():
        _, access, _, session, say, tap = setup()
        assert await say(STRANGER, "/promo_new HACK 99") == []
        assert access.get_promo("HACK") is None

        created = await say(ADMIN, "/promo_new sale20 20")
        assert "SALE20" in created[0][1] and "неограниченный" in created[0][1]
        assert access.get_promo("sale20").percent == 20

        activated = await say(GUEST, "/promo SaLe20")
        assert "Промокод активирован" in activated[0][1]
        assert access.active_promo(GUEST).code == "SALE20"
        assert "Промокод активен" in (await say(GUEST, "/promo"))[0][1]
        assert "уже активировали" in (await say(GUEST, "/promo SALE20"))[0][1]

        promo_screen = await tap(GUEST, "menu:promo")
        assert "SALE20" in promo_screen[0][1]
        await tap(GUEST, "promo:off")
        assert access.active_promo(GUEST) is None
        assert "уже активировали" in (await say(GUEST, "/promo SALE20"))[0][1]

        listed = await say(ADMIN, "/promos")
        assert "SALE20" in listed[0][1] and "активаций: 1" in listed[0][1]
        disabled = await say(ADMIN, "/promo_disable sale20")
        assert "отключён" in disabled[0][1]
        assert not access.get_promo("SALE20").active

        automatic = await say(ADMIN, "/promo_new 15")
        assert "SNAP-" in automatic[0][1]
        assert "от 1 до 99" in (await say(ADMIN, "/promo_new BAD 100"))[0][1]

        await say(ADMIN, "/promo_new OLDCODE 10")
        await say(GUEST, "/promo OLDCODE")
        await say(ADMIN, "/promo_disable OLDCODE")
        disabled_screen = await say(GUEST, "/promo")
        assert "Промокод отключён" in disabled_screen[0][1]
        assert "promo:off" in {
            button.callback_data for row in session.markups[-1].inline_keyboard
            for button in row}
        await tap(GUEST, "promo:off")
        assert access.pending_promo(GUEST) is None
    asyncio.run(run())


def test_payment_grant_does_not_remove_admin_block():
    _, access, *_ = setup()
    assert access.redeem(access.create_invite(), GUEST, "guest")
    assert access.revoke(GUEST)
    with pytest.raises(PermissionError):
        access.grant(GUEST, "guest", 30)
    assert access.is_banned(GUEST) and access.get(GUEST) is None
    assert access.subscribe(GUEST, 30) > 0
    assert not access.is_banned(GUEST) and access.get(GUEST) is not None


def test_settings_commands():
    async def run():
        _, access, _, _, say, _ = setup()
        await say(ADMIN, "/roi 12,5")
        await say(ADMIN, "/price 10 50")
        await say(ADMIN, "/pause")
        u = access.get(ADMIN)
        assert (u.min_roi, u.min_price, u.max_price, u.paused) == (0.125, 10, 50, True)
        for bad in ("/roi nan", "/roi -1", "/price 50 10", "/price x y"):
            await say(ADMIN, bad)
        assert access.get(ADMIN) == u
        assert "12.5%" in (await say(ADMIN, "/settings"))[0][1]
    asyncio.run(run())


def test_marketplace_settings_migrate_and_remain_per_user():
    cfg = Config(admin_id=ADMIN, dmarket_api_key="configured",
                 dmarket_secret_key="configured")
    _, access, *_ = setup(cfg)
    assert access.redeem(access.create_invite(), GUEST, "guest")

    assert access.market_settings(ADMIN, "skinport").enabled
    assert access.market_settings(GUEST, "skinport").enabled
    assert not access.market_settings(ADMIN, "dmarket").enabled
    assert not access.market_settings(GUEST, "dmarket").enabled

    with pytest.raises(ValueError, match="России и Беларуси"):
        access.set_market_enabled(ADMIN, "dmarket", True)
    access.set_market_price(ADMIN, "dmarket", 20, 40)
    access.set_market_float(ADMIN, "dmarket", 0.1, 0.2)
    access.set_roi(ADMIN, 0.25)
    access.set_price(ADMIN, 10, 100)

    assert not access.market_settings(ADMIN, "dmarket").enabled
    assert (access.market_settings(ADMIN, "dmarket").min_price,
            access.market_settings(ADMIN, "dmarket").max_price,
            access.market_settings(ADMIN, "dmarket").min_float,
            access.market_settings(ADMIN, "dmarket").max_float) == (20, 40, 0.1, 0.2)
    assert not access.market_settings(GUEST, "dmarket").enabled
    assert (access.market_settings(GUEST, "dmarket").min_price,
            access.market_settings(GUEST, "dmarket").max_price) == (5, 300)
    assert (access.market_settings(ADMIN, "skinport").min_roi,
            access.market_settings(ADMIN, "skinport").min_price,
            access.market_settings(ADMIN, "skinport").max_price) == (0.25, 10, 100)


def test_existing_skinport_user_filters_are_preserved_by_market_migration():
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE users (
        user_id INTEGER PRIMARY KEY, name TEXT, min_roi REAL,
        min_price REAL, max_price REAL, paused INTEGER DEFAULT 0)""")
    db.execute(
        "INSERT INTO users (user_id, name, min_roi, min_price, max_price) "
        "VALUES (?, 'admin', 0.27, 11, 77)", (ADMIN,))

    access = Access(db, Config(admin_id=ADMIN))
    settings = access.market_settings(ADMIN, "skinport")
    assert settings.enabled
    assert (settings.min_roi, settings.min_price, settings.max_price) == (0.27, 11, 77)


def test_existing_dmarket_selections_are_disabled_on_startup():
    cfg = Config(admin_id=ADMIN)
    db = sqlite3.connect(":memory:")
    access = Access(db, cfg)
    access.db.execute(
        "UPDATE user_market_settings SET enabled = 1 WHERE provider = 'dmarket'")

    restarted_access = Access(db, cfg)
    assert not restarted_access.market_settings(ADMIN, "dmarket").enabled


def test_marketplace_inline_controls_disable_dmarket_in_restricted_regions():
    async def run():
        cfg = Config(admin_id=ADMIN, dmarket_api_key="configured",
                     dmarket_secret_key="configured")
        _, access, _, session, say, tap = setup(cfg)
        assert access.redeem(access.create_invite(), GUEST, "guest")

        await tap(GUEST, "markets:open")
        assert "Площадки и фильтры" in session.sent[-1][1]
        assert "DMarket" not in session.sent[-1][1]
        assert "Россия" not in session.sent[-1][1]
        assert all(
            button.callback_data != "markets:toggle:dmarket"
            for row in session.markups[-1].inline_keyboard for button in row)

        await tap(GUEST, "markets:toggle:dmarket")
        assert "России и Беларуси" in session.answers[-1]
        assert not access.market_settings(GUEST, "dmarket").enabled
        await tap(GUEST, "markets:filters:dmarket")
        assert "отключён" in session.answers[-1]

    asyncio.run(run())


def test_marketplace_callback_blocks_dmarket_even_with_credentials():
    async def run():
        cfg = Config(admin_id=ADMIN, dmarket_api_key="configured",
                     dmarket_secret_key="configured")
        _, access, _, session, _, tap = setup(cfg)
        await tap(ADMIN, "markets:toggle:dmarket")
        assert "России и Беларуси" in session.answers[-1]
        assert not access.market_settings(ADMIN, "dmarket").enabled

    asyncio.run(run())


def test_status_command_includes_process_uptime():
    async def run():
        stats = Stats()
        _, _, _, _, say, _ = setup(stats=stats)
        response = await say(ADMIN, "/status")
        assert "Время работы процесса:" in response[0][1]
        assert "Лотов получено с запуска: 0" in response[0][1]

    asyncio.run(run())


def test_personal_filters_delivery_and_dedup():
    async def run():
        journal, access, bot, session, _, _ = setup()
        assert access.redeem(access.create_invite(), GUEST, "g")
        access.set_roi(GUEST, 0.30)
        notifier = Notifier(bot, access, pause=0, journal=journal)
        stats = Stats()
        prices = book()
        event = {"eventType": "listed", "sales": [sale(), sale()]}  # ROI 15%
        handle_event(event, prices, journal, notifier, access, CFG, stats)
        await asyncio.sleep(0.05)
        assert [c for c, _ in session.sent] == [ADMIN]
        session.sent.clear()

        access.set_roi(GUEST, 0.10)
        handle_event({"eventType": "listed", "sales": [sale()]},
                     prices, journal, notifier, access, CFG, stats)
        await asyncio.sleep(0.05)
        assert [c for c, _ in session.sent] == [GUEST]
        assert journal.db.execute(
            "SELECT COUNT(*) FROM signal_deliveries WHERE user_id = ?", (ADMIN,)
        ).fetchone()[0] == 1
        assert journal.db.execute(
            "SELECT COUNT(*) FROM signal_deliveries WHERE user_id = ?", (GUEST,)
        ).fetchone()[0] == 1
        session.sent.clear()

        access.set_roi(GUEST, 0.60)
        handle_event({"eventType": "listed", "sales": [sale(saleId=2, salePrice=6000)]},
                     prices, journal, notifier, access, CFG, stats)
        await asyncio.sleep(0.05)
        assert [c for c, _ in session.sent] == [ADMIN]
        session.sent.clear()

        access.set_roi(GUEST, 0.30)
        handle_event({"eventType": "listed", "sales": [sale(saleId=2, salePrice=6000)]},
                     prices, journal, notifier, access, CFG, stats)
        await asyncio.sleep(0.05)
        assert [c for c, _ in session.sent] == [GUEST]
        session.sent.clear()

        prices.updated_at = 0
        handle_event({"eventType": "listed", "sales": [sale(saleId=3)]},
                     prices, journal, notifier, access, CFG, stats)
        await asyncio.sleep(0.05)
        assert session.sent == []
        assert stats.lots == 6 and stats.results["подошли"] == 2
        assert stats.results["повторы"] == 3
        assert stats.results["цены ещё не загружены или устарели"] == 1
        await notifier.close()
    asyncio.run(run())


def test_manual_subscription():
    async def run():
        _, access, _, _, say, _ = setup(Config(admin_id=ADMIN, sub_days=30, stars_price=0))
        for cmd in ("/start", "/buy"):
            text = (await say(GUEST, cmd))[0][1]
            assert "6 $" in text and "@warilidi" in text and str(GUEST) in text
        assert await say(GUEST, f"/sub {GUEST}") == []
        assert access.get(GUEST) is None
        replies = await say(ADMIN, f"/sub {GUEST}")
        assert [c for c, _ in replies] == [ADMIN, GUEST]
        first = access.get(GUEST).expires_at
        await say(ADMIN, f"/sub {GUEST}")
        assert access.get(GUEST).expires_at == first + 30 * 86400
        await say(ADMIN, f"/revoke {GUEST}")
        for cmd in ("/start", "/buy"):
            text = (await say(GUEST, cmd))[0][1]
            assert "Доступ заблокирован" in text
        await say(ADMIN, f"/sub {GUEST}")
        assert access.get(GUEST)
        for bad in ("/sub", "/sub abc", "/sub -5"):
            assert "Пример" in (await say(ADMIN, bad))[0][1]
        for bad in ("/revoke 999999999999999999999999999", "/revoke １２３"):
            assert "Не найдено" in (await say(ADMIN, bad))[0][1]
    asyncio.run(run())


def test_inline_navigation_authorization_and_repeated_actions():
    async def run():
        _, access, _, session, say, tap = setup()
        assert access.redeem(access.create_invite(), GUEST, "guest")

        await say(GUEST, "/start")
        assert {button.callback_data for row in session.markups[-1].inline_keyboard
                for button in row} == {"menu:status", "menu:settings", "markets:open"}

        await tap(STRANGER, "menu:settings")
        assert session.sent == []
        assert session.answers[-1] == "Доступ закрыт."
        await tap(STRANGER, "admin:users")
        assert session.sent == []
        assert session.answers[-1] == "Недостаточно прав."

        edit_count = len(session.edits)
        await tap(GUEST, "menu:settings")
        assert "Сигналы: включены" in session.sent[-1][1]
        assert len(session.edits) == edit_count + 1
        assert session.edits[-1][:2] == (GUEST, 1)
        await tap(GUEST, "menu:status")
        assert "Статистика пока недоступна." in session.sent[-1][1]
        await tap(GUEST, "settings:pause")
        assert access.get(GUEST).paused
        await tap(GUEST, "settings:pause")
        assert access.get(GUEST).paused
        await tap(GUEST, "settings:resume")
        assert not access.get(GUEST).paused

        await tap(ADMIN, "menu:admin")
        assert {button.callback_data for row in session.markups[-1].inline_keyboard
                for button in row} >= {"admin:users", "admin:invite", "admin:usage:revoke"}
        invite_count = access.db.execute("SELECT COUNT(*) FROM invites").fetchone()[0]
        await tap(ADMIN, "admin:invite")
        assert "https://t.me/test_bot?start=" in session.sent[-1][1]
        assert access.db.execute("SELECT COUNT(*) FROM invites").fetchone()[0] == invite_count + 1
        invite_count += 1
        await tap(GUEST, "admin:invite")
        assert access.db.execute("SELECT COUNT(*) FROM invites").fetchone()[0] == invite_count
        await tap(ADMIN, "admin:usage:refund")
        assert session.answers[-1] == "Возврат Stars сейчас недоступен."

        access.revoke(GUEST)
        await tap(GUEST, "settings:pause")
        assert access.is_banned(GUEST) and session.sent == []
        await tap(STRANGER, "not-a-real-callback", with_message=False)
        assert session.sent == []
        assert session.answers[-1] == "Кнопка устарела. Нажмите /start."
    asyncio.run(run())


def test_telegram_html_rejects_line_break_tag():
    with pytest.raises(AssertionError, match="Unsupported Telegram HTML tag: br"):
        assert_telegram_html("Строка 1<br/>Строка 2")
    assert_telegram_html("<b>Жирный</b> и <code>/command</code>\nНовая строка")


def test_every_admin_panel_button_responds():
    async def run():
        cfg = Config(admin_id=ADMIN, sub_days=30, sales_contact="", stars_price=400)
        _, access, _, session, say, tap = setup(cfg, with_stars=True)

        async def tap_admin(data, expected):
            before = len(session.edits)
            sent = await tap(ADMIN, data)
            assert len(session.edits) == before + 1
            assert expected in sent[-1][1]
            assert "Кнопка устарела" not in (session.answers[-1] or "")

        await tap_admin("menu:admin", "Админ-панель")
        callbacks = {
            button.callback_data for row in session.markups[-1].inline_keyboard
            for button in row}
        assert callbacks == {
            "admin:users", "admin:invite", "admin:usage:sub", "admin:usage:revoke",
            "admin:usage:refund", "admin:promos", "menu:home"}

        await tap_admin("admin:users", "Участники")
        await tap_admin("admin:invite", "Приглашение создано")
        await tap_admin("admin:usage:sub", "Выдача доступа")
        await tap_admin("admin:usage:revoke", "Отзыв доступа")
        await tap_admin("admin:usage:refund", "Возврат Stars")
        await tap_admin("admin:promos", "Промокоды")
        await tap_admin("admin:promo:new", "Создание промокода")

        await say(ADMIN, "/promo_new SALE20 20")
        await tap_admin("admin:promos", "SALE20")
        disable = next(
            button.callback_data for row in session.markups[-1].inline_keyboard
            for button in row if button.callback_data.startswith("admin:promo:disable:"))
        await tap_admin(disable, "отключён")
        assert not access.get_promo("SALE20").active

        await tap_admin("menu:admin", "Админ-панель")
        await tap_admin("menu:home", "Главное меню")
    asyncio.run(run())


def test_admin_button_sends_new_screen_when_old_message_cannot_be_edited():
    async def run():
        _, _, _, session, _, tap = setup()
        original = session.make_request

        async def reject_edit(bot, method, timeout=None):
            if isinstance(method, EditMessageText):
                raise TelegramBadRequest(method=method, message="message can't be edited")
            return await original(bot, method, timeout)

        session.make_request = reject_edit
        sent = await tap(ADMIN, "admin:users")
        assert "Участники" in sent[-1][1]
        assert session.answers[-1] is None
    asyncio.run(run())
