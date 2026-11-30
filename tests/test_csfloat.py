import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import csfloat
from csfloat import (
    CSFloatAPIError, CSFloatClient, CSFloatListing, CSFloatPriceBook,
    CSFloatRateLimitError, CSFloatSale, CSFloatStats, parse_listing, parse_sales,
    summarize_sales,
)


class Response:
    def __init__(self, payload, status=200, headers=None):
        self.payload = payload
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self):
        return self.payload


class Session:
    def __init__(self, payload, status=200, headers=None):
        self.payload = payload
        self.status = status
        self.headers = headers or {}
        self.request = None

    def get(self, url, **kwargs):
        self.request = (url, kwargs)
        return Response(self.payload, self.status, self.headers)


def test_csfloat_requires_api_key():
    with pytest.raises(ValueError, match="API key"):
        CSFloatClient("")


def test_csfloat_uses_authorization_and_parses_prices_in_cents():
    async def run():
        session = Session({"data": [
            {"id": "listing-1", "price": 99,
             "item": {"market_hash_name": "AK | Test", "float_value": 0.15}},
        ]})
        listings = [
            listing async for listing in
            CSFloatClient("secret").listings(
                session, 1, 50, min_float=0.1, max_float=0.2)
        ]
        assert listings == [
            CSFloatListing(
                "listing-1", "AK | Test", 0.99, 0.15,
                "https://csfloat.com/item/listing-1?id=listing-1"),
        ]
        url, request = session.request
        assert url == "https://csfloat.com/api/v1/listings"
        assert request["headers"] == {"Authorization": "secret"}
        assert request["params"]["min_price"] == "100"
        assert request["params"]["min_float"] == "0.1"
        assert request["params"]["max_float"] == "0.2"

    asyncio.run(run())


def test_csfloat_single_listing_checks_state_and_identity():
    async def run():
        item = {
            "id": "listing-1",
            "state": "listed",
            "price": 99,
            "item": {"market_hash_name": "AK | Test", "float_value": 0.15},
        }
        client = CSFloatClient("secret")
        session = Session(item)
        assert await client.listing(session, "listing-1") == CSFloatListing(
            "listing-1", "AK | Test", 0.99, 0.15,
            "https://csfloat.com/item/listing-1?id=listing-1")
        url, request = session.request
        assert url == "https://csfloat.com/api/v1/listings/listing-1"
        assert request["headers"] == {"Authorization": "secret"}

        assert await client.listing(
            Session(item | {"state": "sold"}), "listing-1") is None
        assert await client.listing(
            Session(item | {"type": "auction"}), "listing-1") is None
        assert await client.listing(Session({}, status=404), "listing-1") is None
        with pytest.raises(ValueError, match="different listing"):
            await client.listing(Session(item | {"id": "other"}), "listing-1")

    asyncio.run(run())


class PagedSession:
    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def get(self, url, **kwargs):
        kwargs["params"] = dict(kwargs["params"])
        self.requests.append((url, kwargs))
        return Response(self.pages.pop(0))


def item(listing_id, **extra):
    return {"id": listing_id, "state": "listed", "type": "buy_now", "price": 99,
            "item": {"market_hash_name": "AK | Test", "float_value": 0.15}} | extra


def test_csfloat_listings_follow_cursors_and_deduplicate():
    async def run():
        session = PagedSession([
            {"data": [item("1")], "cursor": "next-1"},
            {"data": [item("1"), item("2")], "cursor": "next-2"},
            {"data": [item("3")], "cursor": "next-2"},
        ])
        listings = [
            listing async for listing in
            CSFloatClient("secret").listings(session, 1, 50, sort_by="best_deal")
        ]
        assert [listing.listing_id for listing in listings] == ["1", "2", "3"]
        assert len(session.requests) == 3
        first, second, third = [request["params"] for _, request in session.requests]
        assert first["sort_by"] == "best_deal"
        assert first["type"] == "buy_now"
        assert "cursor" not in first and "page" not in first
        assert second["cursor"] == "next-1"
        assert third["cursor"] == "next-2"

    asyncio.run(run())


def test_csfloat_listings_respects_page_limit():
    async def run():
        session = PagedSession([
            {"data": [item("1")], "cursor": "next-1"},
            {"data": [item("2")], "cursor": "next-2"},
        ])
        listings = [
            listing async for listing in
            CSFloatClient("secret").listings(session, 1, 50, max_pages=2)
        ]
        assert [listing.listing_id for listing in listings] == ["1", "2"]
        assert len(session.requests) == 2
        with pytest.raises(ValueError, match="positive"):
            [listing async for listing in
             CSFloatClient("secret").listings(session, 1, 50, max_pages=0)]

    asyncio.run(run())


def test_csfloat_listings_filter_state_type_and_parse_phase():
    async def run():
        session = PagedSession([{"data": [
            item("sold", state="sold"),
            item("auction", type="auction"),
            item("doppler", item={"market_hash_name": "★ Knife | Doppler",
                                  "float_value": 0.01, "phase": "Phase 2"}),
        ]}])
        listings = [
            listing async for listing in CSFloatClient("secret").listings(session, 1, 50)
        ]
        assert listings == [CSFloatListing(
            "doppler", "★ Knife | Doppler", 0.99, 0.01,
            "https://csfloat.com/item/doppler?id=doppler", "Phase 2")]

    asyncio.run(run())


def test_csfloat_listings_skip_malformed_rows(caplog):
    async def run():
        session = Session({"data": [
            None,
            item("bad-price", price=0),
            item("ok"),
        ]})
        listings = [
            listing async for listing in
            CSFloatClient("secret").listings(session, 1, 50)
        ]
        assert [listing.listing_id for listing in listings] == ["ok"]
        assert "Skipping invalid CSFloat listing" in caplog.text

    asyncio.run(run())


def test_csfloat_listings_honor_rate_limit_headers():
    async def run():
        class RateLimitSession:
            def __init__(self):
                self.requests = 0

            def get(self, url, **kwargs):
                self.requests += 1
                return Response(
                    {"data": [item("1")], "cursor": "next"},
                    headers={
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(csfloat.time.time() + 120),
                    })

        session = RateLimitSession()
        with pytest.raises(CSFloatRateLimitError) as error:
            [listing async for listing in
             CSFloatClient("secret").listings(session, 1, 50)]
        assert 0 < error.value.retry_after <= 120
        assert session.requests == 1

    asyncio.run(run())


def test_csfloat_listings_report_rate_limit_and_http_errors():
    async def run():
        client = CSFloatClient("secret")
        with pytest.raises(CSFloatRateLimitError) as error:
            [listing async for listing in client.listings(
                Session({}, status=429, headers={"Retry-After": "120"}), 1, 50)]
        assert error.value.retry_after == 120

        with pytest.raises(CSFloatAPIError) as error:
            [listing async for listing in CSFloatClient("secret").listings(
                Session({}, status=503), 1, 50)]
        assert error.value.status == 503

    asyncio.run(run())


def test_csfloat_listing_keeps_paint_index_for_variant_history():
    listing = parse_listing(item("doppler", item={
        "market_hash_name": "★ Knife | Doppler", "float_value": 0.01,
        "phase": "Phase 2", "paint_index": 449,
    }))
    assert listing.paint_index == 449
    assert parse_listing(item("doppler", item={
        "market_hash_name": "★ Knife | Doppler", "paint_index": True,
    })).paint_index is None


def test_csfloat_sales_use_encoded_name_and_paint_index():
    async def run():
        name = "★ Knife | Doppler"
        payload = {"data": [
            {"id": "sale-1", "state": "sold", "sold_at": "2026-11-29T12:00:00Z",
             "price": 123, "item": {"market_hash_name": name, "paint_index": 449}},
            {"id": "sale-2", "state": "sold", "sold_at": "2026-11-29T12:00:00Z",
             "price": 999, "item": {"market_hash_name": name, "paint_index": 450}},
            {"id": "sale-3", "state": "listed", "sold_at": "2026-11-29T12:00:00Z",
             "price": 999, "item": {"market_hash_name": name, "paint_index": 449}},
        ]}
        session = Session(payload)
        sales = await CSFloatClient("secret").sales(session, name, 449)
        assert sales == [CSFloatSale(
            "sale-1", datetime(2026, 11, 29, 12, tzinfo=timezone.utc), 1.23, 449)]
        url, request = session.request
        assert url == (
            "https://csfloat.com/api/v1/history/"
            "%E2%98%85%20Knife%20%7C%20Doppler/sales")
        assert request["params"] == {"paint_index": "449"}
        assert request["headers"] == {"Authorization": "secret"}
    asyncio.run(run())


def test_csfloat_medians_use_only_sales_inside_each_window():
    now = datetime(2026, 11, 29, tzinfo=timezone.utc).timestamp()

    def sale(days_ago, price, listing_id):
        return CSFloatSale(
            listing_id, datetime(2026, 11, 29, tzinfo=timezone.utc)
            - timedelta(days=days_ago), price, None)

    stats = summarize_sales([
        sale(1, 10, "1"), sale(2, 20, "2"), sale(3, 30, "3"),
        sale(10, 40, "4"), sale(20, 100, "5"), sale(31, 1000, "old"),
        sale(2, 20, "2"),
    ], now)
    assert stats == CSFloatStats(20, 30, 3, 5)
    assert stats.fair == 20
    assert summarize_sales([sale(40, 10, "old")], now) == CSFloatStats(0, 0, 0, 0)


def test_csfloat_history_cache_variant_and_daily_budget(monkeypatch):
    async def run():
        class Client:
            history_remaining = None
            history_reset_at = 0.0

            def __init__(self):
                self.calls = []

            async def sales(self, session, name, paint_index):
                self.calls.append((name, paint_index))
                return []

        client, book = Client(), CSFloatPriceBook()
        assert await book.get(client, None, "AK", None, now=1000) == CSFloatStats(0, 0, 0, 0)
        await book.get(client, None, "AK", None, now=1010)
        assert client.calls == [("AK", None)]
        await book.get(client, None, "AK", 1, now=1010)
        assert client.calls == [("AK", None), ("AK", 1)]
        assert await book.get(client, None, "★ Knife | Doppler", None, now=1010) is None
        assert len(client.calls) == 2
        await book.get(client, None, "AK", None, now=1000 + csfloat.HISTORY_CACHE_TTL)
        assert client.calls[-1] == ("AK", None)

        monkeypatch.setattr(csfloat, "HISTORY_DAILY_LIMIT", 2)
        assert await book.get(client, None, "AWP", None, now=1010) is None
        assert await book.get(client, None, "AWP", None, now=2800 + 86401) is not None
    asyncio.run(run())


def test_csfloat_history_honors_rate_limit_reset():
    async def run():
        client = CSFloatClient("secret")
        session = Session({}, status=429, headers={
            "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "120",
        })
        with pytest.raises(CSFloatRateLimitError):
            await client.sales(session, "AK")
        assert client.history_remaining == 0
        assert client.history_reset_at > csfloat.time.time()

        book = CSFloatPriceBook()
        assert await book.get(client, None, "AK", None) is None
        assert not book._requests
        assert book._blocked_until == client.history_reset_at
    asyncio.run(run())


def test_csfloat_history_backs_off_after_api_error():
    async def run():
        class Client:
            history_remaining = None
            history_reset_at = 0.0

            def __init__(self):
                self.calls = 0

            async def sales(self, session, name, paint_index):
                self.calls += 1
                raise RuntimeError("temporary failure")

        client, book = Client(), CSFloatPriceBook()
        assert await book.get(client, None, "AK", None, now=1000) is None
        assert await book.get(client, None, "AWP", None, now=1010) is None
        assert client.calls == 1
        assert await book.get(client, None, "AWP", None, now=1060) is None
        assert client.calls == 2
        assert parse_sales({"data": {"sales": []}}, "AK", None) == []
    asyncio.run(run())
