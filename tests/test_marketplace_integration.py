import asyncio
import sqlite3

import pytest

import csgomarket
import main
from access import Access
from config import Config
from csfloat import CSFloatListing, CSFloatPriceBook, CSFloatStats
from main import handle_csfloat_listing, handle_marketplace_listing, scan_csgomarket
from notifier import (
    ListingPage, MarketplaceSignal, Notifier, confirms_listing, render_marketplace,
)
from pricing import PriceBook
from stats import Stats
from test_access import ADMIN, GUEST, setup


def reference_book():
    book = PriceBook()
    book.load([
        {"market_hash_name": name, "version": phase,
         "last_7_days": {"median": price, "volume": 10},
         "last_30_days": {"median": price, "volume": 30}}
        for name, phase, price in [("AK", None, 25), ("AWP", None, 50),
                                   ("★ Knife | Doppler", "Phase 2", 35)]
    ])
    return book


def csfloat_history(price=25):
    return CSFloatStats(price, price, 10, 30)


class CaptureNotifier:
    def __init__(self):
        self.sent = []

    def push(self, user_id, signal):
        self.sent.append((user_id, signal))


def test_market_settings_are_independent_and_commands_apply():
    async def run():
        _, access, _, session, say, tap = setup(Config(admin_id=ADMIN))
        assert access.redeem(access.create_invite(), GUEST, "guest")
        assert access.market_settings(ADMIN, "csfloat").enabled
        assert not access.market_settings(ADMIN, "csgomarket").enabled
        await tap(ADMIN, "markets:toggle:csfloat")
        assert not access.market_settings(ADMIN, "csfloat").enabled
        assert access.market_settings(GUEST, "csfloat").enabled
        with pytest.raises(ValueError, match="временно отключён"):
            access.set_market_enabled(ADMIN, "csgomarket", True)
        await say(ADMIN, "/marketprice csfloat 10 30")
        await say(ADMIN, "/marketfloat csfloat 0.1 0.2")
        s = access.market_settings(ADMIN, "csfloat")
        assert (s.min_price, s.max_price, s.min_float, s.max_float) == (10, 30, .1, .2)
        await tap(ADMIN, "markets:open")
        assert "USD" in session.sent[-1][1]
        callbacks = {
            button.callback_data
            for row in session.markups[-1].inline_keyboard for button in row
        }
        assert "markets:toggle:csfloat" in callbacks
        assert "markets:toggle:csgomarket" not in callbacks
        await say(ADMIN, "/marketfloat csfloat off")
        assert access.market_settings(ADMIN, "csfloat").min_float is None
        await say(ADMIN, "/marketprice csfloat 30 10")
        assert access.market_settings(ADMIN, "csfloat").min_price == 10
        await tap(333, "markets:toggle:csfloat")
        assert session.answers[-1] == "Доступ закрыт."
    asyncio.run(run())


def test_marketplace_delivery_is_per_user_and_deduplicated():
    async def run():
        journal, access, bot, session, _, _ = setup(Config(admin_id=ADMIN))
        access.redeem(access.create_invite(), GUEST, "guest")
        access.set_market_enabled(GUEST, "csfloat", False)
        access.set_market_enabled(ADMIN, "csfloat", True)
        notifier, stats = CaptureNotifier(), Stats()
        signal = MarketplaceSignal(
            "CSFloat", "123", "AK", 12, "USD", .15,
            "https://csfloat.com/item/123?id=123")
        handle_marketplace_listing(signal, journal, notifier, access, stats, csfloat_history())
        access.set_market_enabled(GUEST, "csfloat", True)
        handle_marketplace_listing(signal, journal, notifier, access, stats, csfloat_history())
        handle_marketplace_listing(signal, journal, notifier, access, stats, csfloat_history())
        assert [uid for uid, _ in notifier.sent] == [ADMIN, GUEST]
        assert all(s.url == "https://csfloat.com/item/123?id=123" and s.currency == "USD"
                   for _, s in notifier.sent)
        await Notifier(bot, access).send(ADMIN, notifier.sent[0][1])
        assert session.markups[-1].inline_keyboard[0][0].url == notifier.sent[0][1].url
    asyncio.run(run())


def test_market_selections_survive_restart():
    journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
    access.set_market_enabled(ADMIN, "csfloat", False)
    restarted = Access(journal.db, Config(admin_id=ADMIN))
    assert not restarted.market_settings(ADMIN, "csfloat").enabled
    assert not restarted.market_settings(ADMIN, "csgomarket").enabled


def test_journal_drops_obsolete_csgomarket_snapshot(tmp_path):
    from journal import Journal

    path = str(tmp_path / "signals.db")
    journal = Journal(path)
    with journal.db:
        journal.db.execute(
            "CREATE TABLE csgomarket_snapshot "
            "(currency TEXT, listing_id TEXT, price REAL NOT NULL, "
            "PRIMARY KEY (currency, listing_id))")
        journal.db.execute("INSERT INTO csgomarket_snapshot VALUES ('EUR', 'old', 20)")
        journal.complete_market_baseline("csgomarket:EUR")
    journal.db.close()

    restarted = Journal(path)
    assert restarted.db.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name = 'csgomarket_snapshot'").fetchone() is None
    assert not restarted.market_baseline_completed("csgomarket:EUR")
    restarted.db.close()


def test_csgomarket_monitor_limits_full_snapshot_frequency(monkeypatch):
    async def run():
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        calls = []

        async def scan(*args):
            calls.append("scan")

        async def sleep(delay):
            calls.append(delay)
            raise asyncio.CancelledError

        monkeypatch.setattr(main.aiohttp, "ClientSession", lambda **kwargs: Session())
        monkeypatch.setattr(main, "has_market_users", lambda *args: True)
        monkeypatch.setattr(main, "scan_csgomarket", scan)
        monkeypatch.setattr(main.asyncio, "sleep", sleep)
        journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
        with pytest.raises(asyncio.CancelledError):
            await main.monitor_csgomarket(
                journal, CaptureNotifier(), access, Stats(), reference_book())
        assert calls == ["scan", main.CSGOMARKET_SCAN_INTERVAL]
        journal.db.close()

    asyncio.run(run())


def test_csfloat_monitor_waits_between_successful_scans(monkeypatch):
    async def run():
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        calls = []

        class Client:
            def __init__(self, api_key):
                assert api_key == "test-key"

            async def listings(self, session, low, high, *, max_pages, sort_by,
                               min_float=None, max_float=None):
                calls.append((sort_by, max_pages, min_float, max_float))
                if False:
                    yield None

        async def sleep(delay):
            calls.append(delay)
            raise asyncio.CancelledError

        monkeypatch.setattr(main.aiohttp, "ClientSession", lambda **kwargs: Session())
        monkeypatch.setattr(main, "CSFloatClient", Client)
        monkeypatch.setattr(main.asyncio, "sleep", sleep)
        journal, access, _, _, _, _ = setup(
            Config(admin_id=ADMIN, csfloat_api_key="test-key"))
        with pytest.raises(asyncio.CancelledError):
            await main.monitor_csfloat(
                journal, CaptureNotifier(), access, Stats(), CSFloatPriceBook())
        assert calls == [("most_recent", main.CSFLOAT_SCAN_PAGES, None, None),
                         ("best_deal", main.CSFLOAT_SCAN_PAGES, None, None),
                         main.CSFLOAT_SCAN_INTERVAL]
        journal.db.close()

    asyncio.run(run())


def test_csfloat_search_rotates_secondary_sorts():
    assert [main.csfloat_search_sorts(i)[1] for i in range(5)] == [
        "best_deal", "highest_discount", "lowest_price", "expires_soon", "best_deal",
    ]


def test_csfloat_monitor_separates_rate_limit_from_api_errors(monkeypatch):
    async def run():
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        calls = []

        class Client:
            def __init__(self, api_key):
                assert api_key == "test-key"

            async def listings(self, session, low, high, *, max_pages, sort_by,
                               min_float=None, max_float=None):
                raise main.CSFloatRateLimitError("limited", retry_after=420)
                yield

        async def sleep(delay):
            calls.append(delay)
            raise asyncio.CancelledError

        monkeypatch.setattr(main.aiohttp, "ClientSession", lambda **kwargs: Session())
        monkeypatch.setattr(main, "CSFloatClient", Client)
        monkeypatch.setattr(main.asyncio, "sleep", sleep)
        journal, access, _, _, _, _ = setup(
            Config(admin_id=ADMIN, csfloat_api_key="test-key"))
        stats = Stats()
        with pytest.raises(asyncio.CancelledError):
            await main.monitor_csfloat(
                journal, CaptureNotifier(), access, stats, CSFloatPriceBook())
        assert stats.results == {"CSFloat: лимит API": 1}
        assert calls == [420]
        journal.db.close()

    asyncio.run(run())


def test_csfloat_monitor_loads_native_history_before_delivery(monkeypatch):
    async def run():
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

        listing = CSFloatListing(
            "1", "AK", 20, .15, "https://csfloat.com/item/1?id=1", paint_index=1)
        outside_price = CSFloatListing(
            "2", "AK", 40, .15, "https://csfloat.com/item/2?id=2", paint_index=1)
        outside_float = CSFloatListing(
            "3", "AK", 20, .3, "https://csfloat.com/item/3?id=3", paint_index=1)
        history_calls, api_calls = [], []

        class Client:
            def __init__(self, api_key):
                assert api_key == "test-key"

            async def listings(self, session, low, high, *, max_pages, sort_by,
                               min_float=None, max_float=None):
                api_calls.append((low, high, min_float, max_float))
                yield listing
                yield outside_price
                yield outside_float

        class Book:
            async def get(self, client, session, name, paint_index):
                history_calls.append((type(client).__name__, name, paint_index))
                return csfloat_history()

        async def sleep(delay):
            raise asyncio.CancelledError

        monkeypatch.setattr(main.aiohttp, "ClientSession", lambda **kwargs: Session())
        monkeypatch.setattr(main, "CSFloatClient", Client)
        monkeypatch.setattr(main.asyncio, "sleep", sleep)
        journal, access, _, _, _, _ = setup(
            Config(admin_id=ADMIN, csfloat_api_key="test-key"))
        access.set_market_price(ADMIN, "csfloat", 10, 30)
        access.set_market_float(ADMIN, "csfloat", .1, .2)
        journal.complete_market_baseline("csfloat")
        notifier, stats = CaptureNotifier(), Stats()
        with pytest.raises(asyncio.CancelledError):
            await main.monitor_csfloat(journal, notifier, access, stats, Book())
        assert history_calls == [("Client", "AK", 1)]
        assert api_calls == [(10, 30, .1, .2), (10, 30, .1, .2)]
        assert [(s.listing_id, s.fair) for _, s in notifier.sent] == [("1", 25)]
        assert stats.results["CSFloat: вне фильтров пользователей"] == 2
        journal.db.close()
    asyncio.run(run())


def test_csgomarket_snapshot_baseline_failures_and_changes(monkeypatch):
    async def run():
        journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
        with journal.db:
            journal.db.execute(
                "UPDATE user_market_settings SET enabled = 1 "
                "WHERE user_id = ? AND provider = 'csgomarket'", (ADMIN,))
        access.set_market_price(ADMIN, "csgomarket", 10, 100)
        notifier, stats = CaptureNotifier(), Stats()
        samples = [
            ([csgomarket.Listing("1", "AK", 20, "EUR", .2)], False),
            ([csgomarket.Listing("1", "AK", 15, "EUR", .2)], True),
            ([csgomarket.Listing("1", "AK", 15, "EUR", .2),
              csgomarket.Listing("2", "AWP", 30, "EUR", None)], False),
            ([csgomarket.Listing("1", "AK", 15, "EUR", .2),
              csgomarket.Listing("2", "AWP", 30, "EUR", None)], False),
        ]

        async def feed(session, currency):
            rows, failed = samples.pop(0)
            for row in rows:
                yield row
            if failed:
                raise RuntimeError("incomplete snapshot")

        monkeypatch.setattr(csgomarket, "listings", feed)
        await scan_csgomarket(None, "EUR", journal, notifier, access, stats, reference_book())
        assert notifier.sent == []
        with pytest.raises(RuntimeError):
            await scan_csgomarket(None, "EUR", journal, notifier, access, stats, reference_book())
        assert notifier.sent == []
        assert journal.db.execute("SELECT price FROM csgomarket_snapshot").fetchone() == (20,)
        await scan_csgomarket(None, "EUR", journal, notifier, access, stats, reference_book())
        assert [(s.listing_id, s.price, s.url) for _, s in notifier.sent] == [
            ("1", 15, "https://market.csgo.com/ru/AK?id=1")]
        await scan_csgomarket(None, "EUR", journal, notifier, access, stats, reference_book())
        assert len(notifier.sent) == 1
    asyncio.run(run())


def test_csgomarket_snapshot_migration_keeps_only_alert_candidates(monkeypatch):
    async def run():
        journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
        with journal.db:
            journal.db.execute(
                "UPDATE user_market_settings SET enabled = 1 "
                "WHERE user_id = ? AND provider = 'csgomarket'", (ADMIN,))
        access.set_market_price(ADMIN, "csgomarket", 10, 100)
        with journal.db:
            journal.db.execute(
                "CREATE TABLE csgomarket_snapshot "
                "(currency TEXT, listing_id TEXT, price REAL NOT NULL, "
                "PRIMARY KEY (currency, listing_id))")
            journal.db.execute(
                "INSERT INTO csgomarket_snapshot VALUES ('EUR', 'old', 20)")
            journal.complete_market_baseline("csgomarket:EUR")

        async def feed(session, currency):
            for item in (
                csgomarket.Listing("good", "AK", 20, "EUR", .2),
                csgomarket.Listing("outside-range", "AK", 120, "EUR", .2),
                csgomarket.Listing("no-history", "Unknown", 20, "EUR", .2),
                csgomarket.Listing("unprofitable", "AK", 24, "EUR", .2),
            ):
                yield item

        monkeypatch.setattr(csgomarket, "listings", feed)
        notifier, stats, book = CaptureNotifier(), Stats(), reference_book()
        await scan_csgomarket(None, "EUR", journal, notifier, access, stats, book)

        assert notifier.sent == []
        assert journal.db.execute(
            "SELECT listing_id FROM csgomarket_snapshot").fetchall() == [("good",)]
        assert journal.market_baseline_completed("csgomarket:EUR")
        journal.db.close()

    asyncio.run(run())


def test_main_starts_both_market_monitors(monkeypatch):
    async def run():
        started = {}
        journals = []
        real_journal = main.Journal

        def journal_factory(path):
            journal = real_journal(path)
            journals.append(journal)
            return journal

        def worker(name):
            async def task(*args):
                started[name] = args
                await asyncio.Event().wait()
            return task

        class Session:
            async def close(self):
                pass

        class Bot:
            def __init__(self, token, **kwargs):
                self.session = Session()

        class Notifier:
            def __init__(self, *args, **kwargs):
                pass

            async def close(self):
                pass

        class Dispatcher:
            def include_router(self, router):
                pass

            async def start_polling(self, *args, **kwargs):
                await asyncio.sleep(0)
                raise RuntimeError("stop test")

        for name in ("refresh_prices", "listen", "log_stats", "monitor_csfloat",
                     "monitor_bitskins", "monitor_csgomarket"):
            monkeypatch.setattr(main, name, worker(name))
        monkeypatch.setattr(main.Config, "from_env", lambda: Config(
            token="1:test", admin_id=ADMIN, db_path=":memory:", stars_price=0))
        monkeypatch.setattr(main, "Bot", Bot)
        monkeypatch.setattr(main, "Journal", journal_factory)
        monkeypatch.setattr(main, "Notifier", Notifier)
        monkeypatch.setattr(main, "Dispatcher", Dispatcher)
        monkeypatch.setattr(main, "build_router", lambda *args: None)
        with pytest.raises(ExceptionGroup):
            await main.main()
        assert "monitor_csfloat" in started
        assert "monitor_bitskins" in started
        assert "monitor_csgomarket" not in started
        assert isinstance(started["monitor_csfloat"][4], CSFloatPriceBook)
        assert isinstance(started["monitor_bitskins"][4], PriceBook)
        assert started["monitor_csfloat"][4] is not started["monitor_bitskins"][4]
        with pytest.raises(sqlite3.ProgrammingError):
            journals[0].db.execute("SELECT 1")
    asyncio.run(run())

def test_alert_limit_is_per_marketplace_and_user_and_missing_links_are_skipped(monkeypatch, tmp_path):
    from journal import Journal

    now = [1000.0]
    monkeypatch.setattr("journal.time.time", lambda: now[0])
    path = str(tmp_path / "signals.db")
    cfg = Config(admin_id=ADMIN)
    journal = Journal(path)
    access = Access(journal.db, cfg)
    notifier, stats = CaptureNotifier(), Stats()

    def deliver(signal):
        reference = (csfloat_history() if signal.provider.lower() == "csfloat"
                     else reference_book())
        sent_before = len(notifier.sent)
        handle_marketplace_listing(signal, journal, notifier, access, stats, reference)
        for user_id, delivered in notifier.sent[sent_before:]:
            journal.settle_market_deliveries(
                delivered.provider.lower(), delivered.listing_id,
                delivered.price, [user_id], True)

    deliver(MarketplaceSignal("CSFloat", "1", "AK", 10, "USD"))
    assert not notifier.sent
    deliver(MarketplaceSignal(
        "CSFloat", "1", "AK", 10, "USD", url="https://csfloat.com/item/1?id=1"))
    journal.db.close()
    journal = Journal(path)
    access = Access(journal.db, cfg)
    with journal.db:
        journal.db.execute(
            "UPDATE user_market_settings SET enabled = 1 "
            "WHERE user_id = ? AND provider = 'csgomarket'", (ADMIN,))
    item = csgomarket.Listing("2", "★ Knife | Doppler", 20, "EUR", .01, "Phase 2")
    signal = MarketplaceSignal("CSGOMarket", item.item_id, item.name, item.price,
                               item.currency, item.wear, item.url, phase=item.phase)
    assert item.url == (
        "https://market.csgo.com/ru/%E2%98%85%20Knife%20%7C%20Doppler?id=2&phase-product=Phase+2")
    deliver(signal)
    other = MarketplaceSignal(
        "CSFloat", "3", "AK", 12, "USD", url="https://csfloat.com/item/3?id=3")
    now[0] += 599
    deliver(other)
    assert [s.listing_id for _, s in notifier.sent] == ["1", "2"]
    now[0] += 1
    deliver(other)
    assert [s.listing_id for _, s in notifier.sent] == ["1", "2", "3"]
    journal.db.close()

@pytest.mark.parametrize(("signal", "body"), [
    (MarketplaceSignal("CSGOMarket", "12", "AK & More", 10, "USD"),
     '<span data-id="12" data-hash="AK &amp; More">AK &amp; More</span>'),
])
def test_listing_page_rejects_other_lot(signal, body):
    page = ListingPage(signal)
    page.feed(body.replace("12", "123"))
    assert not page.matched
    page = ListingPage(signal)
    page.feed(body)
    assert page.matched


def test_csfloat_and_skinport_price_books_are_not_interchangeable():
    journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
    notifier, stats = CaptureNotifier(), Stats()
    csfloat_signal = MarketplaceSignal(
        "CSFloat", "1", "AK", 20, "USD", url="https://csfloat.com/item/1?id=1")
    handle_marketplace_listing(
        csfloat_signal, journal, notifier, access, stats, reference_book())
    assert not notifier.sent
    handle_marketplace_listing(
        csfloat_signal, journal, notifier, access, stats, csfloat_history())
    assert notifier.sent[0][1].fair == 25

    with journal.db:
        journal.db.execute(
            "UPDATE user_market_settings SET enabled = 1 "
            "WHERE user_id = ? AND provider = 'csgomarket'", (ADMIN,))
    access.set_market_price(ADMIN, "csgomarket", 10, 100)
    skinport_signal = MarketplaceSignal(
        "CSGOMarket", "2", "AK", 20, "EUR", url="https://market.csgo.com/ru/AK?id=2")
    handle_marketplace_listing(
        skinport_signal, journal, notifier, access, stats, csfloat_history(50))
    assert len(notifier.sent) == 1
    handle_marketplace_listing(
        skinport_signal, journal, notifier, access, stats, reference_book())
    assert notifier.sent[1][1].fair == 25
    assert notifier.sent[1][1].roi == pytest.approx(.15)
    journal.db.close()


def test_csfloat_notification_names_its_own_price_source():
    text = render_marketplace(MarketplaceSignal(
        "CSFloat", "1", "AK", 20, "USD", url="https://csfloat.com/item/1?id=1",
        fair=25, profit=4.5, roi=.225, volume_7d=10, volume_30d=30,
        history_limited=True))
    assert "Медиана продаж CSFloat: 25.00 USD" in text
    assert "Продажи CSFloat: 7 дней — 10, 30 дней — 30" in text
    assert "при продаже на CSFloat" in text
    assert "40 последних продаж" in text
    assert "Skinport" not in text


def test_market_filters_by_roi_and_requires_fresh_reference_prices():
    journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
    access.redeem(access.create_invite(), GUEST, "guest")
    access.set_roi(GUEST, .20)
    notifier, stats = CaptureNotifier(), Stats()
    history = csfloat_history()
    # Net resale value: 25 * 0.98 = 24.5; ROI at 21 is about 16.7%.
    item = MarketplaceSignal(
        "CSFloat", "1", "AK", 21, "USD", url="https://csfloat.com/item/1?id=1")
    handle_marketplace_listing(item, journal, notifier, access, stats, PriceBook())
    handle_marketplace_listing(
        MarketplaceSignal("CSFloat", "2", "AK", 23, "USD",
                          url="https://csfloat.com/item/2?id=2"),
        journal, notifier, access, stats, history)
    assert not notifier.sent
    handle_marketplace_listing(item, journal, notifier, access, stats, history)
    assert [uid for uid, _ in notifier.sent] == [ADMIN]
    assert notifier.sent[0][1].roi == pytest.approx((25 * .98 - 21) / 21)
    journal.db.close()


def test_csfloat_doppler_uses_paint_index_for_sales_history():
    journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
    notifier, stats = CaptureNotifier(), Stats()
    listing = CSFloatListing(
        "doppler-1", "★ Knife | Doppler", 20, .01,
        "https://csfloat.com/item/doppler-1?id=doppler-1", "Phase 2", 449)
    handle_csfloat_listing(
        listing, journal, notifier, access, stats, csfloat_history(35))
    assert len(notifier.sent) == 1
    signal = notifier.sent[0][1]
    assert signal.phase == "Phase 2"
    assert signal.paint_index == 449
    assert signal.fair == 35
    assert signal.roi == pytest.approx((35 * .98 - 20) / 20)
    journal.db.close()


def test_csfloat_doppler_without_paint_index_is_not_priced():
    journal, access, _, _, _, _ = setup(Config(admin_id=ADMIN))
    notifier, stats = CaptureNotifier(), Stats()
    listing = CSFloatListing(
        "doppler-1", "★ Knife | Doppler", 20, .01,
        "https://csfloat.com/item/doppler-1?id=doppler-1", "Phase 2")
    handle_csfloat_listing(
        listing, journal, notifier, access, stats, csfloat_history(35))
    assert not notifier.sent
    journal.db.close()


def test_telegram_worker_only_sends_confirmed_listing(monkeypatch):
    async def run():
        journal, access, bot, session, _, _ = setup(
            Config(admin_id=ADMIN, csfloat_api_key="test-key"))
        notifier = Notifier(bot, access, pause=0)

        async def verify(signal, api_key, **kwargs):
            assert api_key == "test-key"
            return signal.listing_id == "22"

        monkeypatch.setattr("notifier.confirms_listing", verify)
        for listing_id in ("11", "22"):
            notifier.push(ADMIN, MarketplaceSignal(
                "CSFloat", listing_id, "AK", 10, "USD",
                url=f"https://csfloat.com/item/{listing_id}?id={listing_id}"))
        try:
            await asyncio.wait_for(notifier.queues[ADMIN].join(), 2)
            assert len(session.sent) == 1
            button = session.markups[-1].inline_keyboard[0][0]
            assert button.url == "https://csfloat.com/item/22?id=22"
        finally:
            await notifier.close()
            journal.db.close()
    asyncio.run(run())


def test_csfloat_priced_signal_reaches_telegram_with_native_source(monkeypatch):
    async def run():
        journal, access, bot, session, _, _ = setup(
            Config(admin_id=ADMIN, csfloat_api_key="test-key"))
        notifier = Notifier(bot, access, pause=0)

        async def verify(signal, api_key, **kwargs):
            assert api_key == "test-key"
            assert signal.fair == 25
            return True

        monkeypatch.setattr("notifier.confirms_listing", verify)
        listing = CSFloatListing(
            "123", "AK", 20, .15, "https://csfloat.com/item/123?id=123")
        handle_csfloat_listing(
            listing, journal, notifier, access, Stats(), csfloat_history())
        try:
            await asyncio.wait_for(notifier.queues[ADMIN].join(), 2)
            assert len(session.sent) == 1
            text = session.sent[0][1]
            assert "Медиана продаж CSFloat: 25.00 USD" in text
            assert "при продаже на CSFloat" in text
            assert "Skinport" not in text
        finally:
            await notifier.close()
            journal.db.close()
    asyncio.run(run())


@pytest.mark.parametrize(("confirmed_price", "expected"), [(10, True), (10.01, False)])
def test_csfloat_confirmation_uses_api_and_checks_current_price(
    monkeypatch, confirmed_price, expected,
):
    signal = MarketplaceSignal(
        "CSFloat", "123", "AK", 10, "USD",
        url="https://csfloat.com/item/123?id=123")

    async def listing(self, session, listing_id):
        assert listing_id == "123"
        return CSFloatListing("123", "AK", confirmed_price, None, signal.url)

    monkeypatch.setattr("notifier.CSFloatClient.listing", listing)
    assert asyncio.run(confirms_listing(signal, "secret")) is expected
