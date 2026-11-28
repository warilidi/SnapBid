"""Waxpeer's public CS2 listing feed."""
import asyncio
import inspect
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from typing import Awaitable, Callable

import aiohttp
import socketio

log = logging.getLogger("waxpeer")
SITE = "https://waxpeer.com"
API = "https://api.waxpeer.com/v1"
RECONNECT_DELAY = 15
MAX_RECONNECT_DELAY = 120
STABLE_CONNECTION_SECONDS = 300
MIN_PRICE_CACHE_SECONDS = 15
MIN_PRICE_ERROR_COOLDOWN = 60


@dataclass(frozen=True)
class WaxpeerListing:
    item_id: str
    name: str
    price: float  # USD
    wear: float | None = None
    phase: str | None = None

    @property
    def url(self) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", self.name.lower()).strip("-")
        return f"{SITE}/{slug or 'cs2'}/item?id={self.item_id}"


def parse_listing(data: object) -> WaxpeerListing:
    if not isinstance(data, dict) or data.get("game") != "csgo":
        raise ValueError("Invalid Waxpeer game event")
    item_id, name, price = data.get("item_id"), data.get("name"), data.get("price")
    if not isinstance(item_id, str) or not item_id.isascii() or not item_id.isdigit():
        raise ValueError("Invalid Waxpeer item ID")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Invalid Waxpeer item name")
    if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
        raise ValueError("Invalid Waxpeer price")
    try:
        usd = price / 1000
    except OverflowError as exc:
        raise ValueError("Invalid Waxpeer price") from exc
    if not math.isfinite(usd):
        raise ValueError("Invalid Waxpeer price")
    wear = data.get("float")
    if isinstance(wear, bool) or not isinstance(wear, (float, int)):
        wear = None
    elif not 0 <= wear <= 1:
        wear = None
    phase = data.get("phase")
    return WaxpeerListing(item_id, name.strip(), usd, wear,
                          phase if isinstance(phase, str) and phase else None)


def _wear(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (float, int)):
        return None
    result = float(value)
    return result if math.isfinite(result) and 0 <= result <= 1 else None


class WaxpeerMarketData:
    def __init__(self, api_key: str = "") -> None:
        self.api_key = api_key
        self._minimum_prices: dict[str, float] = {}
        self._minimum_prices_expires_at = 0.0
        self._minimum_prices_error_until = 0.0

    async def minimum_price(
        self, session: aiohttp.ClientSession, name: str,
    ) -> float | None:
        now = time.monotonic()
        if now < self._minimum_prices_error_until:
            return None
        if now >= self._minimum_prices_expires_at:
            try:
                async with session.get(
                        f"{API}/prices",
                        params={"game": "csgo"},
                        allow_redirects=False) as response:
                    if response.status >= 400:
                        raise RuntimeError(
                            f"Waxpeer prices API returned HTTP {response.status}")
                    payload = await response.json()
                items = payload.get("items") if isinstance(payload, dict) else None
                if (not isinstance(payload, dict)
                        or payload.get("success") is not True
                        or not isinstance(items, list)):
                    raise ValueError("Waxpeer prices API returned an invalid response")
                prices = {}
                for item in items:
                    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                        continue
                    value = item.get("min")
                    if (isinstance(value, bool) or not isinstance(value, (int, float))
                            or not math.isfinite(value) or value <= 0):
                        continue
                    prices[item["name"]] = float(value) / 1000
                if not prices:
                    raise ValueError("Waxpeer prices API returned no valid prices")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._minimum_prices_error_until = (
                    time.monotonic() + MIN_PRICE_ERROR_COOLDOWN)
                log.warning("Waxpeer min-price refresh failed (%s)", type(exc).__name__)
                return None
            self._minimum_prices = prices
            self._minimum_prices_expires_at = (
                time.monotonic() + MIN_PRICE_CACHE_SECONDS)

        return self._minimum_prices.get(name)

    async def enrich_float(
        self, session: aiohttp.ClientSession, listing: WaxpeerListing,
    ) -> WaxpeerListing | None:
        if listing.wear is not None:
            return listing
        if not self.api_key:
            return None
        async with session.post(
                f"{API}/check-availability",
                params={"api": self.api_key},
                json={"item_ids": [listing.item_id]},
                allow_redirects=False) as response:
            if response.status >= 400:
                raise RuntimeError(
                    f"Waxpeer availability API returned HTTP {response.status}")
            payload = await response.json()
        items = payload.get("items") if isinstance(payload, dict) else None
        if (not isinstance(payload, dict) or payload.get("success") is not True
                or not isinstance(items, list)):
            raise ValueError("Waxpeer availability API returned an invalid response")
        item = next(
            (row for row in items
             if isinstance(row, dict)
             and str(row.get("item_id")) == listing.item_id),
            None)
        if not item or item.get("name") != listing.name:
            return None
        wear = _wear(item.get("float"))
        price = item.get("price")
        if (wear is None or isinstance(price, bool)
                or not isinstance(price, (int, float))
                or not math.isfinite(price) or price <= 0):
            return None
        return replace(listing, price=float(price) / 1000, wear=wear)


async def listen(
    on_listing: Callable[[WaxpeerListing], Awaitable[None] | None],
) -> None:
    """Subscribe to new listings; reconnect after a dropped feed."""
    retry_delay = RECONNECT_DELAY
    while True:
        async with aiohttp.ClientSession() as session:
            client = socketio.AsyncClient(reconnection=False, http_session=session)
            connected_at = None

            @client.event
            async def connect():
                nonlocal connected_at
                connected_at = time.monotonic()
                await client.emit("sub", {"name": "csgo"})
                log.info("Waxpeer feed connected")

            @client.on("new")
            async def on_new(data):
                try:
                    listing = parse_listing(data)
                except ValueError:
                    log.warning("Invalid Waxpeer listing event")
                    return
                try:
                    result = on_listing(listing)
                    if inspect.isawaitable(result):
                        await result
                except Exception:
                    log.exception("Could not process Waxpeer listing")

            wait_task = None
            try:
                await client.connect(SITE, transports=["websocket"])
                # Do not propagate cancellation into Socket.IO's internal read loop.
                wait_task = asyncio.create_task(client.wait())
                await asyncio.shield(wait_task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                log.warning("Waxpeer feed wait task was cancelled")
            except Exception as exc:
                log.warning("Waxpeer feed unavailable: %s", exc)
            finally:
                await client.disconnect()
                if wait_task:
                    await asyncio.gather(wait_task, return_exceptions=True)
        if (connected_at is not None
                and time.monotonic() - connected_at >= STABLE_CONNECTION_SECONDS):
            retry_delay = RECONNECT_DELAY
        await asyncio.sleep(retry_delay)
        retry_delay = min(retry_delay * 2, MAX_RECONNECT_DELAY)
