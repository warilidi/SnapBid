import asyncio

import pytest

from waxpeer import WaxpeerListing, WaxpeerMarketData, listen, parse_listing


def test_parse_waxpeer_listing():
    assert parse_listing({
        "game": "csgo", "item_id": "53927617185", "name": "AK | Test",
        "price": 12920, "float": 0.1452,
    }) == WaxpeerListing("53927617185", "AK | Test", 12.92, 0.1452)
    assert parse_listing({
        "game": "csgo", "item_id": "1", "name": "AK", "price": 1,
        "float": float("nan"),
    }).wear is None


def test_waxpeer_market_data_checks_cheapest_listing_and_enriches_float():
    class Response:
        status = 200

        def __init__(self, payload):
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self):
            return self.payload

    class Session:
        def __init__(self):
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(("get", url, kwargs))
            return Response({"success": True, "items": [
                {"name": "Charm | Baby Karat CT", "min": 5681},
                {"name": "Charm | Baby Karat T", "min": 8692},
            ]})

        def post(self, url, **kwargs):
            self.calls.append(("post", url, kwargs))
            return Response({"success": True, "items": [
                {"item_id": "54655214905", "name": "Charm | Baby Karat T",
                 "price": 11070, "float": 0.1234},
            ]})

    async def run():
        session = Session()
        market_data = WaxpeerMarketData("waxpeer-secret")
        listing = WaxpeerListing("54655214905", "Charm | Baby Karat T", 11.07)
        assert await market_data.minimum_price(session, listing.name) == 8.692
        assert await market_data.minimum_price(
            session, "Charm | Baby Karat CT") == 5.681
        enriched = await market_data.enrich_float(session, listing)
        assert enriched == WaxpeerListing(
            "54655214905", "Charm | Baby Karat T", 11.07, .1234)
        assert [call[0] for call in session.calls] == ["get", "post"]
        assert session.calls[0][2]["params"] == {"game": "csgo"}
        assert session.calls[1][2]["params"] == {"api": "waxpeer-secret"}

    asyncio.run(run())


def test_waxpeer_price_feed_failure_is_rate_limited():
    class Response:
        status = 503

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class Session:
        def __init__(self):
            self.calls = 0

        def get(self, url, **kwargs):
            self.calls += 1
            return Response()

    async def run():
        session = Session()
        market_data = WaxpeerMarketData()
        assert await market_data.minimum_price(session, "AK") is None
        assert await market_data.minimum_price(session, "AWP") is None
        assert session.calls == 1

    asyncio.run(run())


@pytest.mark.parametrize("changes", [
    {"game": "rust"}, {"item_id": ""}, {"item_id": "1/2"},
    {"name": " "}, {"price": True}, {"price": 0}, {"price": "1000"},
])
def test_invalid_listing_is_rejected(changes):
    data = {"game": "csgo", "item_id": "123", "name": "AK", "price": 1000}
    with pytest.raises(ValueError):
        parse_listing(data | changes)


def test_feed_subscribes_and_only_dispatches_valid_new_listings(monkeypatch):
    calls, received, delays = [], [], []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise asyncio.CancelledError

    class Client:
        def __init__(self, **kwargs):
            self.handlers = {}
            calls.append(("init", kwargs))

        def event(self, fn):
            self.handlers[fn.__name__] = fn
            return fn

        def on(self, event):
            def register(fn):
                self.handlers[event] = fn
                return fn
            return register

        async def emit(self, event, data):
            calls.append(("emit", event, data))

        async def connect(self, site, transports):
            calls.append(("connect", site, transports))
            await self.handlers["connect"]()

        async def wait(self):
            await self.handlers["new"]({"game": "csgo", "item_id": "1",
                                        "name": "AK", "price": 12000})
            await self.handlers["new"]({"game": "csgo", "item_id": "1"})
            raise asyncio.CancelledError

        async def disconnect(self):
            calls.append(("disconnect",))

    monkeypatch.setattr("waxpeer.socketio.AsyncClient", Client)
    monkeypatch.setattr("waxpeer.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(listen(received.append))
    assert ("connect", "https://waxpeer.com", ["websocket"]) in calls
    assert ("emit", "sub", {"name": "csgo"}) in calls
    assert calls.count(("disconnect",)) == 2
    assert delays == [15, 30]
    assert received == [
        WaxpeerListing("1", "AK", 12.0),
        WaxpeerListing("1", "AK", 12.0),
    ]
