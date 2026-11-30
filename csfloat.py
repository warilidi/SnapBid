"""CSFloat listings, sales history and provider-specific price book."""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from statistics import median
from urllib.parse import quote

import aiohttp

API = "https://csfloat.com/api/v1/listings"
HISTORY_API = "https://csfloat.com/api/v1/history"
PAGE_SIZE = 50
HISTORY_CACHE_TTL = 30 * 60
HISTORY_DAILY_LIMIT = 200
HISTORY_ERROR_BACKOFF = 60
SALES_SAMPLE_LIMIT = 40

log = logging.getLogger("csfloat")


@dataclass(frozen=True)
class CSFloatListing:
    listing_id: str
    name: str
    price: float
    wear: float | None
    url: str
    phase: str | None = None
    paint_index: int | None = None


@dataclass(frozen=True)
class CSFloatSale:
    listing_id: str
    sold_at: datetime
    price: float
    paint_index: int | None


@dataclass(frozen=True)
class CSFloatStats:
    median_7d: float
    median_30d: float
    volume_7d: int
    volume_30d: int
    sample_limited: bool = False

    @property
    def fair(self) -> float:
        return min(self.median_7d, self.median_30d)


class CSFloatAPIError(RuntimeError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class CSFloatRateLimitError(RuntimeError):
    def __init__(self, message: str = "CSFloat API rate limit exceeded",
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _header(headers, name: str):
    return headers.get(name) or headers.get(name.lower())


def _reset_delay(value, now: float) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds):
        return None
    if seconds > 10_000_000_000:
        seconds /= 1000
    if seconds > 10_000_000:
        return max(0.0, seconds - now)
    return max(0.0, seconds)


def _retry_after(response) -> float | None:
    headers = getattr(response, "headers", {})
    value = _header(headers, "Retry-After")
    if value is not None:
        delay = _reset_delay(value, time.time())
        if delay is not None:
            return delay
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return max(0.0, parsed.timestamp() - time.time())
    return _reset_delay(_header(headers, "X-RateLimit-Reset"), time.time())


def _paint_index(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _cents(value) -> float:
    if isinstance(value, dict):
        value = value.get("amount") or value.get("value")
    if isinstance(value, bool):
        raise ValueError("CSFloat listing has an invalid price")
    try:
        price = float(value) / 100
    except (TypeError, ValueError):
        raise ValueError("CSFloat listing has an invalid price")
    if not math.isfinite(price) or price <= 0:
        raise ValueError("CSFloat listing has an invalid price")
    return price


def _sold_at(value) -> datetime | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        try:
            return datetime.fromtimestamp(value, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def parse_listing(item: dict) -> CSFloatListing:
    listing_id = _text(item.get("id") or item.get("listing_id"))
    nested = item.get("item")
    item_data = nested if isinstance(nested, dict) else {}
    name = _text(
        item_data.get("market_hash_name")
        or item_data.get("item_name")
        or item.get("name")
        or item.get("market_hash_name"))
    price = _cents(item.get("price"))
    if not listing_id or not name:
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
    paint_index = _paint_index(item_data.get("paint_index"))
    if paint_index is None:
        paint_index = _paint_index(item.get("paint_index"))
    return CSFloatListing(
        listing_id, name, price, wear,
        f"https://csfloat.com/item/{listing_id}?id={listing_id}", phase, paint_index)


def parse_sale(row: dict, name: str, paint_index: int | None) -> CSFloatSale | None:
    if not isinstance(row, dict) or row.get("state", "sold") != "sold":
        return None
    nested = row.get("item")
    item_data = nested if isinstance(nested, dict) else {}
    if item_data.get("market_hash_name") != name:
        return None
    if _paint_index(item_data.get("paint_index")) != paint_index:
        return None
    sold_at = _sold_at(row.get("sold_at"))
    if sold_at is None:
        return None
    try:
        price = _cents(row.get("price"))
    except ValueError:
        return None
    listing_id = _text(
        row.get("id") or row.get("listing_id")
        or item_data.get("id") or item_data.get("asset_id"))
    return CSFloatSale(listing_id, sold_at, price, paint_index)


def parse_sales(payload, name: str, paint_index: int | None) -> list[CSFloatSale]:
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if isinstance(rows, dict):
        data = rows
        rows = data.get("sales")
        if rows is None:
            rows = data.get("items")
    if not isinstance(rows, list):
        raise ValueError("CSFloat API returned an invalid sales response")
    return [sale for row in rows if isinstance(row, dict)
            and (sale := parse_sale(row, name, paint_index)) is not None]


def summarize_sales(sales: list[CSFloatSale], now: float) -> CSFloatStats:
    unique = {}
    for sale in sales:
        key = sale.listing_id or (sale.sold_at, sale.price, sale.paint_index)
        unique.setdefault(key, sale)
    cutoff_7d = datetime.fromtimestamp(now, timezone.utc) - timedelta(days=7)
    cutoff_30d = datetime.fromtimestamp(now, timezone.utc) - timedelta(days=30)
    week = [sale.price for sale in unique.values() if sale.sold_at >= cutoff_7d]
    month = [sale.price for sale in unique.values() if sale.sold_at >= cutoff_30d]
    return CSFloatStats(
        median(week) if week else 0.0,
        median(month) if month else 0.0,
        len(week), len(month), len(unique) >= SALES_SAMPLE_LIMIT)


class CSFloatPriceBook:
    def __init__(self) -> None:
        self._cache: dict[tuple[str, int | None], tuple[float, CSFloatStats]] = {}
        self._requests: deque[float] = deque()
        self._blocked_until = 0.0
        self.updated_at = 0.0

    def _can_request(self, now: float) -> bool:
        cutoff = now - 24 * 3600
        while self._requests and self._requests[0] <= cutoff:
            self._requests.popleft()
        return now >= self._blocked_until and len(self._requests) < HISTORY_DAILY_LIMIT

    def _limit(self, client: CSFloatClient, now: float) -> None:
        reset = getattr(client, "history_reset_at", 0.0)
        self._blocked_until = max(self._blocked_until, reset or now + 3600)

    async def get(self, client: CSFloatClient, session: aiohttp.ClientSession,
                  name: str, paint_index: int | None, *, now: float | None = None
                  ) -> CSFloatStats | None:
        now = time.time() if now is None else now
        if "doppler" in name.lower() and paint_index is None:
            return None
        key = (name, paint_index)
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] < HISTORY_CACHE_TTL:
            return cached[1]
        if not self._can_request(now):
            return None
        if (getattr(client, "history_remaining", None) == 0
                and getattr(client, "history_reset_at", 0.0) > now):
            self._limit(client, now)
            return None
        self._requests.append(now)
        try:
            sales = await client.sales(session, name, paint_index)
        except CSFloatRateLimitError:
            self._limit(client, now)
            return None
        except (aiohttp.ClientError, RuntimeError, ValueError) as error:
            self._blocked_until = max(self._blocked_until, now + HISTORY_ERROR_BACKOFF)
            log.warning("CSFloat history failed for %s: %s", name, error)
            return None
        if getattr(client, "history_remaining", None) == 0:
            self._limit(client, now)
        stats = summarize_sales(sales, now)
        self._cache[key] = (now, stats)
        self.updated_at = now
        return stats


class CSFloatClient:
    def __init__(self, api_key: str) -> None:
        if not api_key:
            raise ValueError("CSFloat API key is required")
        self.api_key = api_key
        self.history_remaining: int | None = None
        self.history_reset_at = 0.0
        self.listing_remaining: int | None = None
        self.listing_reset_at = 0.0

    def _record_rate_limit(self, response) -> None:
        headers = getattr(response, "headers", {})
        remaining = _header(headers, "X-RateLimit-Remaining")
        reset = _header(headers, "X-RateLimit-Reset")
        try:
            self.history_remaining = int(remaining) if remaining is not None else None
        except (TypeError, ValueError):
            self.history_remaining = None
        delay = _reset_delay(reset, time.time())
        if delay is not None:
            self.history_reset_at = max(self.history_reset_at, time.time() + delay)

    def _record_listing_rate_limit(self, response) -> None:
        headers = getattr(response, "headers", {})
        remaining = _header(headers, "X-RateLimit-Remaining")
        reset = _header(headers, "X-RateLimit-Reset")
        try:
            self.listing_remaining = int(remaining) if remaining is not None else None
        except (TypeError, ValueError):
            self.listing_remaining = None
        delay = _reset_delay(reset, time.time())
        if delay is not None:
            self.listing_reset_at = max(self.listing_reset_at, time.time() + delay)

    async def listing(self, session: aiohttp.ClientSession,
                      listing_id: str) -> CSFloatListing | None:
        async with session.get(
                f"{API}/{quote(listing_id, safe='')}",
                headers={"Authorization": self.api_key},
                allow_redirects=False) as response:
            if response.status == 404:
                return None
            if response.status == 429:
                raise CSFloatRateLimitError(
                    "CSFloat listing rate limit exceeded", _retry_after(response))
            if response.status >= 400:
                raise CSFloatAPIError(
                    f"CSFloat API returned HTTP {response.status}", response.status)
            payload = await response.json()
        if not isinstance(payload, dict):
            raise ValueError("CSFloat API returned an invalid listing response")
        if payload.get("state") != "listed" or payload.get("type", "buy_now") != "buy_now":
            return None
        listing = parse_listing(payload)
        if listing.listing_id != listing_id:
            raise ValueError("CSFloat API returned a different listing")
        return listing

    async def sales(self, session: aiohttp.ClientSession, name: str,
                    paint_index: int | None = None) -> list[CSFloatSale]:
        params = {} if paint_index is None else {"paint_index": str(paint_index)}
        async with session.get(
                f"{HISTORY_API}/{quote(name, safe='')}/sales",
                params=params,
                headers={"Authorization": self.api_key},
                allow_redirects=False) as response:
            self._record_rate_limit(response)
            if response.status == 429:
                self.history_remaining = 0
                retry_after = _retry_after(response)
                if retry_after is not None:
                    self.history_reset_at = max(
                        self.history_reset_at, time.time() + retry_after)
                if not self.history_reset_at:
                    self.history_reset_at = time.time() + 3600
                raise CSFloatRateLimitError(
                    "CSFloat history rate limit exceeded", retry_after)
            if response.status >= 400:
                raise CSFloatAPIError(
                    f"CSFloat API returned HTTP {response.status}", response.status)
            payload = await response.json()
        return parse_sales(payload, name, paint_index)

    async def listings(self, session: aiohttp.ClientSession, low: float, high: float,
                       *, max_pages: int = 5, sort_by: str = "most_recent",
                       min_float: float | None = None, max_float: float | None = None):
        if max_pages < 1:
            raise ValueError("max_pages must be positive")
        params = {
            "limit": str(PAGE_SIZE),
            "sort_by": sort_by,
            "type": "buy_now",
            "min_price": str(max(0, math.floor(low * 100))),
            "max_price": str(math.ceil(high * 100)),
        }
        if min_float is not None:
            params["min_float"] = str(min_float)
        if max_float is not None:
            params["max_float"] = str(max_float)
        cursor = ""
        seen_cursors = set()
        seen_ids = set()
        for _ in range(max_pages):
            if self.listing_remaining == 0 and self.listing_reset_at > time.time():
                raise CSFloatRateLimitError(
                    "CSFloat listings rate limit exceeded",
                    self.listing_reset_at - time.time())
            if cursor:
                params["cursor"] = cursor
            async with session.get(
                    API,
                    params=params,
                    headers={"Authorization": self.api_key},
                    allow_redirects=False) as response:
                self._record_listing_rate_limit(response)
                if response.status == 429:
                    self.listing_remaining = 0
                    retry_after = _retry_after(response)
                    if retry_after is None:
                        retry_after = max(0.0, self.listing_reset_at - time.time())
                    if not retry_after:
                        retry_after = 3600
                    self.listing_reset_at = max(
                        self.listing_reset_at, time.time() + retry_after)
                    raise CSFloatRateLimitError(
                        "CSFloat listings rate limit exceeded", retry_after)
                if response.status >= 400:
                    raise CSFloatAPIError(
                        f"CSFloat API returned HTTP {response.status}", response.status)
                try:
                    payload = await response.json()
                except (aiohttp.ContentTypeError, ValueError) as error:
                    raise CSFloatAPIError(
                        "CSFloat API returned invalid listings JSON") from error
            rows = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(rows, dict):
                rows = rows.get("listings") or rows.get("items")
            if not isinstance(rows, list):
                raise CSFloatAPIError("CSFloat API returned an invalid listings response")
            if not rows:
                break
            for item in rows:
                if not isinstance(item, dict):
                    log.warning("Skipping invalid CSFloat listing row")
                    continue
                if (item.get("state", "listed") != "listed"
                        or item.get("type", "buy_now") != "buy_now"):
                    continue
                try:
                    listing = parse_listing(item)
                except ValueError as error:
                    log.warning("Skipping invalid CSFloat listing: %s", error)
                    continue
                if listing.listing_id in seen_ids:
                    continue
                seen_ids.add(listing.listing_id)
                yield listing
            cursor = _text(payload.get("cursor")) if isinstance(payload, dict) else ""
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            await asyncio.sleep(0)
