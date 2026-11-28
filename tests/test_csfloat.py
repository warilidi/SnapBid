import asyncio

import pytest

from csfloat import CSFloatClient, CSFloatListing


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
    def __init__(self, payload):
        self.payload = payload
        self.request = None

    def get(self, url, **kwargs):
        self.request = (url, kwargs)
        return Response(self.payload)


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
