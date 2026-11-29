"""Public CSFloat listings client and response parser."""
import asyncio
import math
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp

API = "https://csfloat.com/api/v1/listings"
PAGE_SIZE = 50


@dataclass(frozen=True)
class CSFloatListing:
    listing_id: str
    name: str
    price: float
    wear: float | None
    url: str
    phase: str | None = None


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_listing(item: dict) -> CSFloatListing:
    listing_id = _text(item.get("id") or item.get("listing_id"))
    nested = item.get("item")
    item_data = nested if isinstance(nested, dict) else {}
    name = _text(
        item_data.get("market_hash_name")
        or item_data.get("item_name")
        or item.get("name")
        or item.get("market_hash_name"))
    raw_price = item.get("price")
    if isinstance(raw_price, dict):
        raw_price = raw_price.get("amount") or raw_price.get("value")
    if isinstance(raw_price, bool):
        raise ValueError("CSFloat listing has an invalid price")
    try:
        price = float(raw_price) / 100
    except (TypeError, ValueError):
        raise ValueError("CSFloat listing has an invalid price")
    if not listing_id or not name or not math.isfinite(price) or price <= 0:
        raise ValueError("CSFloat listing has invalid listing data")

    raw_wear = item_data.get("float_value")
    if raw_wear is None:
        raw_wear = item_data.get("float")
    if raw_wear is None:
        raw_wear = item.get("float_value")
    try:
        wear = float(raw_wear)
    except (TypeError, ValueError):
        wear = None
    if wear is not None and (not math.isfinite(wear) or not 0 <= wear <= 1):
        wear = None
    phase = _text(item_data.get("phase") or item.get("phase")) or None
    return CSFloatListing(
        listing_id, name, price, wear,
        f"https://csfloat.com/item/{listing_id}?id={listing_id}", phase)


class CSFloatClient:
    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("CSFloat API key is required")
        self.api_key = api_key

    async def listing(self, session: aiohttp.ClientSession,
                      listing_id: str) -> CSFloatListing | None:
        async with session.get(
                f"{API}/{quote(listing_id, safe='')}",
                headers={"Authorization": self.api_key},
                allow_redirects=False) as response:
            if response.status == 404:
                return None
            if response.status >= 400:
                raise RuntimeError(f"CSFloat API returned HTTP {response.status}")
            payload = await response.json()
        if not isinstance(payload, dict):
            raise ValueError("CSFloat API returned an invalid listing response")
        if payload.get("state") != "listed" or payload.get("type", "buy_now") != "buy_now":
            return None
        listing = parse_listing(payload)
        if listing.listing_id != listing_id:
            raise ValueError("CSFloat API returned a different listing")
        return listing

    async def listings(self, session: aiohttp.ClientSession, low: float, high: float,
                       *, max_pages: int = 5, sort_by: str = "most_recent"):
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        params = {
            "limit": str(PAGE_SIZE),
            "sort_by": sort_by,
            "type": "buy_now",
            "min_price": str(max(0, math.floor(low * 100))),
            "max_price": str(math.ceil(high * 100)),
        }
        cursor = ""
        seen_cursors = set()
        seen_ids = set()
        for _ in range(max_pages):
            if cursor:
                params["cursor"] = cursor
            async with session.get(
                    API,
                    params=params,
                    headers={"Authorization": self.api_key},
                    allow_redirects=False) as response:
                if response.status >= 400:
                    raise RuntimeError(f"CSFloat API returned HTTP {response.status}")
                payload = await response.json()
            rows = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(rows, dict):
                rows = rows.get("listings") or rows.get("items")
            if not isinstance(rows, list):
                raise ValueError("CSFloat API returned an invalid listings response")
            if not rows:
                break
            for item in rows:
                if not isinstance(item, dict):
                    raise ValueError("CSFloat API returned an invalid listing")
                if (item.get("state", "listed") != "listed"
                        or item.get("type", "buy_now") != "buy_now"):
                    continue
                listing = parse_listing(item)
                if listing.listing_id in seen_ids:
                    continue
                seen_ids.add(listing.listing_id)
                yield listing
            cursor = _text(payload.get("cursor")) if isinstance(payload, dict) else ""
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            await asyncio.sleep(0)
