import asyncio
from dataclasses import replace

import aiohttp

from access import Access
from config import Config
from journal import Journal
from notifier import MarketplaceSignal, Notifier
from pricing import evaluate
from stats import Stats
from test_bot import CFG, book, sale


def test_new_marketplace_events_do_not_evict_pending_skinport_alert():
    async def run():
        notifier = Notifier(None, None)
        alert = evaluate(sale(), book(), CFG)
        notifier.push(1, alert)
        for i in range(25):
            notifier.push(1, MarketplaceSignal("CSFloat", str(i), "item", 10, "USD"))
        pending = [notifier.queues[1].get_nowait()[1] for _ in range(20)]
        assert pending[0] == alert
        assert [s.listing_id for s in pending[1:]] == [str(i) for i in range(6, 25)]
        await notifier.close()
    asyncio.run(run())


def test_full_queue_of_skinport_alerts_rejects_marketplace_event():
    async def run():
        notifier = Notifier(None, None)
        alert = evaluate(sale(), book(), CFG)
        for _ in range(20):
            notifier.push(1, alert)
        notifier.push(1, MarketplaceSignal("CSFloat", "1", "item", 10, "USD"))
        assert all(notifier.queues[1].get_nowait()[1] == alert for _ in range(20))
        await notifier.close()
    asyncio.run(run())


def test_successful_send_confirms_claim_and_failure_releases_it():
    async def run():
        class Bot:
            fail = False

            async def send_message(self, *args, **kwargs):
                if self.fail:
                    raise RuntimeError("telegram unavailable")

        journal = Journal(":memory:")
        access = Access(journal.db, Config(admin_id=1))
        bot, stats = Bot(), Stats()
        notifier = Notifier(bot, access, pause=0, journal=journal, stats=stats)
        first = MarketplaceSignal("Skinport", "1", "item", 10, "USD")
        assert journal.claim_market_deliveries(
            "skinport", first.listing_id, first.price, [1]) == [1]
        notifier.push(1, first)
        await asyncio.wait_for(notifier.queues[1].join(), 2)
        assert journal.db.execute("SELECT COUNT(*) FROM market_deliveries").fetchone()[0] == 1
        assert journal.db.execute("SELECT COUNT(*) FROM market_delivery_claims").fetchone()[0] == 0
        assert stats.results["Telegram: сигнал отправлен"] == 1
        assert stats.lots == 0

        second = MarketplaceSignal("Skinport", "2", "item", 10, "USD")
        assert journal.claim_market_deliveries(
            "skinport", second.listing_id, second.price, [1]) == [1]
        bot.fail = True
        notifier.push(1, second)
        await asyncio.wait_for(notifier.queues[1].join(), 2)
        assert journal.db.execute("SELECT COUNT(*) FROM market_deliveries").fetchone()[0] == 1
        assert journal.db.execute("SELECT COUNT(*) FROM market_delivery_claims").fetchone()[0] == 0
        assert journal.claim_market_deliveries(
            "skinport", second.listing_id, second.price, [1]) == [1]
        assert stats.results["Telegram: ошибка отправки"] == 1
        await notifier.close()
    asyncio.run(run())


def test_rejected_queue_item_releases_its_delivery_claim():
    async def run():
        journal = Journal(":memory:")
        notifier = Notifier(None, None, journal=journal)
        notifier.workers[1] = asyncio.create_task(asyncio.sleep(3600))
        base = evaluate(sale(), book(), CFG)
        for index in range(20):
            signal = replace(base, uid=str(index), sale_id=str(index))
            assert journal.claim_deliveries([(1, signal)]) == [1]
            assert notifier.push(1, signal)
        incoming = MarketplaceSignal("CSFloat", "1", "item", 10, "USD")
        assert journal.claim_market_deliveries(
            "csfloat", incoming.listing_id, incoming.price, [1]) == [1]
        assert not notifier.push(1, incoming)
        journal.settle_market_deliveries(
            "csfloat", incoming.listing_id, incoming.price, [1], False)
        assert journal.claim_market_deliveries(
            "csfloat", incoming.listing_id, incoming.price, [1]) == [1]
        await notifier.close()
    asyncio.run(run())


def test_unconfirmed_listing_releases_its_delivery_claim(monkeypatch):
    async def run():
        class Bot:
            async def send_message(self, *args, **kwargs):
                raise AssertionError("unconfirmed listing must not be sent")

        journal = Journal(":memory:")
        access = Access(journal.db, Config(admin_id=1, csfloat_api_key="secret"))
        access.set_market_enabled(1, "csfloat", True)
        stats = Stats()
        notifier = Notifier(Bot(), access, pause=0, journal=journal, stats=stats)
        signal = MarketplaceSignal(
            "CSFloat", "1", "item", 10, "USD",
            url="https://csfloat.com/item/1?id=1")

        async def verify(*args, **kwargs):
            return False

        monkeypatch.setattr("notifier.confirms_listing", verify)
        assert journal.claim_market_deliveries(
            "csfloat", signal.listing_id, signal.price, [1]) == [1]
        notifier.push(1, signal)
        await asyncio.wait_for(notifier.queues[1].join(), 2)
        assert journal.db.execute("SELECT COUNT(*) FROM market_deliveries").fetchone()[0] == 0
        assert journal.db.execute("SELECT COUNT(*) FROM market_delivery_claims").fetchone()[0] == 0
        assert journal.claim_market_deliveries(
            "csfloat", signal.listing_id, signal.price, [1]) == [1]
        assert stats.results["Telegram: лот не подтверждён"] == 1
        await notifier.close()
    asyncio.run(run())


def test_transient_confirmation_error_is_retried(monkeypatch):
    async def run():
        class Bot:
            def __init__(self):
                self.sent = 0

            async def send_message(self, *args, **kwargs):
                self.sent += 1

        journal = Journal(":memory:")
        access = Access(journal.db, Config(admin_id=1, csfloat_api_key="secret"))
        access.set_market_enabled(1, "csfloat", True)
        bot = Bot()
        notifier = Notifier(bot, access, pause=0, journal=journal)
        signal = MarketplaceSignal(
            "CSFloat", "1", "item", 10, "USD",
            url="https://csfloat.com/item/1?id=1")
        calls = 0

        async def verify(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise aiohttp.ClientError("temporary failure")
            return True

        monkeypatch.setattr("notifier.confirms_listing", verify)
        assert journal.claim_market_deliveries(
            "csfloat", signal.listing_id, signal.price, [1]) == [1]
        notifier.push(1, signal)
        await asyncio.wait_for(notifier.queues[1].join(), 2)
        assert calls == 2
        assert bot.sent == 1
        assert journal.db.execute("SELECT COUNT(*) FROM market_deliveries").fetchone()[0] == 1
        await notifier.close()
    asyncio.run(run())


def test_confirmation_is_shared_between_recipients_and_session_is_closed(monkeypatch):
    async def run():
        calls = 0

        async def verify(signal, api_key="", **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return True

        monkeypatch.setattr("notifier.confirms_listing", verify)
        notifier = Notifier(None, None)
        signal = MarketplaceSignal(
            "CSFloat", "1", "item", 10, "USD",
            url="https://csfloat.com/item/1?id=1")
        assert await asyncio.gather(
            notifier._confirm(signal, "secret"),
            notifier._confirm(signal, "secret")) == [True, True]
        assert calls == 1
        session = notifier._session
        assert session is not None and not session.closed
        await notifier.close()
        assert session.closed
    asyncio.run(run())
