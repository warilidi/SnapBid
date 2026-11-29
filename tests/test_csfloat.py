import asyncio

import pytest

from csfloat import CSFloatClient, CSFloatListing


class Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def json(self):
        return self.payload


class Session:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status
        self.request = None

    def get(self, url, **kwargs):
        self.request = (url, kwargs)
        return Response(self.payload, self.status)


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
            CSFloatClient("secret").listings(session, 1, 50)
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
        assert await client.listing(Session({}, status=404), "listing-1") is None
        with pytest.raises(ValueError, match="different listing"):
            await client.listing(Session(item | {"id": "other"}), "listing-1")

    asyncio.run(run())
