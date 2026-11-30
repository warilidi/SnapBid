import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from typing import TypeAlias
from urllib.parse import parse_qs, urlsplit

import aiohttp

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from access import Access
from csfloat import CSFloatAPIError, CSFloatClient
from journal import Journal
from pricing import Signal
from stats import Stats
from ui import escape, screen

log = logging.getLogger("notifier")
LISTING_HOSTS = {
    "csgomarket": "market.csgo.com",
    "bitskins": "bitskins.com",
    "csfloat": "csfloat.com",
}
MAX_LISTING_PAGE_BYTES = 4 * 1024 * 1024
CONFIRMATION_CACHE_TTL = 2.0
NEGATIVE_CONFIRMATION_CACHE_TTL = 0.5
CONFIRMATION_CACHE_SIZE = 256
PREVIEW_OFF = LinkPreviewOptions(is_disabled=True)
PROVIDER_NAMES = {
    "csgomarket": "CSGOMarket", "bitskins": "BitSkins",
    "csfloat": "CSFloat", "skinport": "Skinport",
}


@dataclass(frozen=True)
class MarketplaceSignal:
    provider: str
    listing_id: str
    name: str
    price: float
    currency: str
    wear: float | None = None
    url: str | None = None
    phase: str | None = None
    paint_index: int | None = None
    fair: float | None = None
    profit: float | None = None
    roi: float | None = None
    volume_7d: int | None = None
    volume_30d: int | None = None
    history_limited: bool = False


Notification: TypeAlias = Signal | MarketplaceSignal


def render(s: Signal) -> str:
    title = s.name + (f" [{s.version}]" if s.version else "")
    body = [
        f"<b>{escape(title)}</b>",
        "",
        "Цена в событии размещения: "
        f"<b>{s.price:.2f} {escape(s.currency)}</b>",
        f"Медиана продаж: {s.fair:.2f} {escape(s.currency)} "
        f"(за 7 дней продаж: {s.volume_7d})",
        f"Расчётная прибыль после комиссии: "
        f"<b>{s.profit:.2f} {escape(s.currency)} · {s.roi:.1%}</b>",
    ]
    details = []
    if s.wear is not None:
        details.append(f"Float: {s.wear:.4f}")
    if isinstance(s.lock, str):
        try:
            lock_date = date.fromisoformat(s.lock[:10]).isoformat()
        except ValueError:
            pass
        else:
            details.append(f"Trade lock до: {escape(lock_date)}")
    if details:
        body.extend(["", "  ·  ".join(details)])
    body.extend(["", "<i>Это оценка, а не гарантия: цена может измениться.</i>"])
    return screen("Сигнал · Skinport", "\n".join(body), "Подтверждённое размещение")


def render_marketplace(s: MarketplaceSignal) -> str:
    provider = PROVIDER_NAMES.get(s.provider.lower(), s.provider)
    source = "CSFloat" if s.provider.lower() == "csfloat" else "Skinport"
    body = [
        f"<b>{escape(s.name)}</b>",
        "",
        f"Цена объявления: <b>{s.price:.2f} {escape(s.currency)}</b>",
        f"Площадка: {escape(s.provider)}",
        f"ID лота: <code>{escape(s.listing_id)}</code>",
    ]
    details = []
    if s.wear is not None:
        details.append(f"Float: {s.wear:.4f}")
    if s.phase:
        details.append(f"Фаза: {escape(s.phase)}")
    if s.paint_index is not None:
        details.append(f"Paint index: {s.paint_index}")
    if details:
        body.extend(["", "  ·  ".join(details)])
    body.append("")
    if s.fair is not None and s.profit is not None and s.roi is not None:
        currency = escape(s.currency)
        body.append(f"Медиана продаж {source}: {s.fair:.2f} {currency}")
        if source == "CSFloat" and s.volume_7d is not None and s.volume_30d is not None:
            body.append(
                f"Продажи CSFloat: 7 дней — {s.volume_7d}, 30 дней — {s.volume_30d}")
        body.append(
            f"Расчётная прибыль при продаже на {source}: "
            f"<b>{s.profit:.2f} {currency} · {s.roi:.1%}</b>")
        if source == "CSFloat" and s.history_limited:
            body.extend([
                "",
                "<i>CSFloat вернул 40 последних продаж; "
                "медиана — по доступной выборке.</i>",
            ])
    else:
        body.append("<i>История продаж и комиссия не включены: данные не подтверждены.</i>")
    body.extend(["", "<i>Расчётная оценка, а не гарантия прибыли.</i>"])
    return screen(f"Сигнал · {provider}", "\n".join(body), "Лот подтверждён")


class ListingPage(HTMLParser):
    def __init__(self, signal: MarketplaceSignal) -> None:
        super().__init__()
        self.signal = signal
        self.matched = False
        self.read_product = False

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        if self.signal.provider.lower() == "csgomarket":
            if (tag == "span" and data.get("data-id") == self.signal.listing_id
                    and data.get("data-hash") == self.signal.name):
                self.matched = True
        elif tag == "script":
            self.read_product = data.get("type") == "application/ld+json"

    def handle_endtag(self, tag):
        if tag == "script":
            self.read_product = False

    def handle_data(self, data):
        if not self.read_product:
            return
        try:
            product = json.loads(data)
        except ValueError:
            return
        if (isinstance(product, dict) and product.get("@type") == "Product"
                and str(product.get("sku")) == self.signal.listing_id
                and product.get("name") == self.signal.name):
            self.matched = True


def _same_price(left: float, right: float) -> bool:
    return round(left * 100) == round(right * 100)


async def confirms_listing(
    signal: MarketplaceSignal, api_key: str = "", *,
    session: aiohttp.ClientSession | None = None,
    client: CSFloatClient | None = None,
) -> bool:
    provider = signal.provider.lower()
    if not signal.url:
        return False
    url = urlsplit(signal.url)
    if (url.scheme != "https" or url.netloc != LISTING_HOSTS.get(provider)
            or parse_qs(url.query).get("id") != [signal.listing_id]):
        return False
    owns_session = session is None
    if session is None:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6))
    try:
        if provider == "csfloat" and api_key:
            listing = await (client or CSFloatClient(api_key)).listing(
                session, signal.listing_id)
            return bool(
                listing is not None
                and listing.listing_id == signal.listing_id
                and listing.name == signal.name
                and _same_price(listing.price, signal.price)
                and (signal.wear is None or listing.wear is None
                     or listing.wear == signal.wear)
                and (signal.paint_index is None
                     or listing.paint_index == signal.paint_index))
        async with session.get(signal.url, allow_redirects=False) as response:
            if response.status != 200:
                return False
            payload = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                payload.extend(chunk)
                if len(payload) > MAX_LISTING_PAGE_BYTES:
                    return False
        page = ListingPage(signal)
        page.feed(payload.decode("utf-8", errors="replace"))
        page.close()
        return page.matched
    finally:
        if owns_session:
            await session.close()


class Notifier:
    """У каждого участника своя очередь: медленный получатель не тормозит других."""

    def __init__(
        self, bot: Bot, access: Access, pause: float = 1.1, *,
        journal: Journal | None = None, stats: Stats | None = None,
    ) -> None:
        self.bot, self.access, self.pause = bot, access, pause
        self.journal, self.stats = journal, stats
        self.queues: dict[int, asyncio.Queue[tuple[float, Notification]]] = {}
        self.workers: dict[int, asyncio.Task] = {}
        self._session: aiohttp.ClientSession | None = None
        self._csfloat_client: CSFloatClient | None = None
        self._confirmation_tasks: dict[tuple, asyncio.Task[bool]] = {}
        self._confirmation_cache: dict[tuple, tuple[float, bool]] = {}

    def _count(self, result: str) -> None:
        if self.stats:
            self.stats.count(result)

    def _confirmation_key(self, signal: MarketplaceSignal) -> tuple:
        return (signal.provider.lower(), signal.listing_id,
                round(signal.price * 100), signal.name)

    async def _confirm_uncached(
        self, signal: MarketplaceSignal, api_key: str,
    ) -> bool:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=6))
        if (signal.provider.lower() == "csfloat" and api_key
                and (self._csfloat_client is None
                     or self._csfloat_client.api_key != api_key)):
            self._csfloat_client = CSFloatClient(api_key)
        result = await confirms_listing(
            signal, api_key, session=self._session, client=self._csfloat_client)
        ttl = (CONFIRMATION_CACHE_TTL if result
               else NEGATIVE_CONFIRMATION_CACHE_TTL)
        self._confirmation_cache[self._confirmation_key(signal)] = (
            asyncio.get_running_loop().time() + ttl, result)
        return result

    async def _confirm(self, signal: MarketplaceSignal, api_key: str) -> bool:
        key = self._confirmation_key(signal)
        now = asyncio.get_running_loop().time()
        cached = self._confirmation_cache.get(key)
        if cached is not None:
            if cached[0] > now:
                return cached[1]
            self._confirmation_cache.pop(key, None)
        while len(self._confirmation_cache) >= CONFIRMATION_CACHE_SIZE:
            self._confirmation_cache.pop(next(iter(self._confirmation_cache)))
        task = self._confirmation_tasks.get(key)
        if task is None:
            task = asyncio.create_task(self._confirm_uncached(signal, api_key))
            self._confirmation_tasks[key] = task
            task.add_done_callback(
                lambda finished: self._confirmation_tasks.pop(key, None)
                if self._confirmation_tasks.get(key) is finished else None)
        return await task

    def push(self, user_id: int, signal: Notification) -> bool:
        queue = self.queues.setdefault(user_id, asyncio.Queue(maxsize=20))
        if queue.full():
            # Keep Skinport profit alerts from being displaced by the larger raw feeds.
            pending = []
            while not queue.empty():
                pending.append(queue.get_nowait())
                queue.task_done()
            discard = next((i for i, (_, item) in enumerate(pending)
                            if isinstance(item, MarketplaceSignal)), None)
            if discard is None and isinstance(signal, Signal):
                discard = 0
            evicted = None
            if discard is not None:
                evicted = pending.pop(discard)[1]
            for item in pending:
                queue.put_nowait(item)
            if discard is None:
                self._count("Telegram: очередь переполнена")
                return False
            if evicted is not None:
                self._settle(user_id, evicted, False)
        queue.put_nowait((asyncio.get_running_loop().time(), signal))
        worker = self.workers.get(user_id)
        if worker is None or worker.done():
            self.workers[user_id] = asyncio.create_task(self._run(user_id, queue))
        return True

    async def send(self, user_id: int, s: Notification) -> None:
        if isinstance(s, Signal):
            text, url = render(s), s.url
        else:
            text, url = render_marketplace(s), s.url
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Открыть лот", url=url)]
        ]) if url else None
        await self.bot.send_message(
            user_id, text, parse_mode="HTML", reply_markup=keyboard,
            link_preview_options=PREVIEW_OFF)

    def _deliverable(self, user_id: int, signal: Notification) -> bool:
        user = self.access.get(user_id)
        provider = "skinport" if isinstance(signal, Signal) else signal.provider.lower()
        settings = self.access.market_settings(user_id, provider)
        return bool(user and not user.paused and settings and settings.enabled)

    def _settle(self, user_id: int, signal: Notification, delivered: bool) -> None:
        if not self.journal:
            return
        try:
            if isinstance(signal, Signal):
                self.journal.settle_deliveries([(user_id, signal)], delivered)
            else:
                self.journal.settle_market_deliveries(
                    signal.provider.lower(), signal.listing_id, signal.price,
                    [user_id], delivered)
        except Exception:
            log.exception("Не удалось обновить статус доставки %s", user_id)

    async def _send_current(
        self, user_id: int, signal: Notification, created: float,
    ) -> bool:
        loop = asyncio.get_running_loop()
        if not self._deliverable(user_id, signal):
            return False
        if loop.time() - created > 60:
            self._count("Telegram: сигнал устарел")
            return False
        if isinstance(signal, MarketplaceSignal) and signal.provider.lower() in LISTING_HOSTS:
            api_key = (self.access.cfg.csfloat_api_key
                       if signal.provider.lower() == "csfloat" else "")
            try:
                confirmed = await self._confirm(signal, api_key)
            except (aiohttp.ClientError, asyncio.TimeoutError, CSFloatAPIError):
                if loop.time() - created > 30:
                    raise
                await asyncio.sleep(0.25)
                confirmed = await self._confirm(signal, api_key)
            if not confirmed:
                self._count("Telegram: лот не подтверждён")
                log.info("%s: лот не подтверждён %s", signal.provider, signal.listing_id)
                return False
            if not self._deliverable(user_id, signal):
                return False
            if loop.time() - created > 60:
                self._count("Telegram: сигнал устарел")
                return False
        await self.send(user_id, signal)
        self._count("Telegram: сигнал отправлен")
        return True

    async def _run(self, user_id: int, queue: asyncio.Queue) -> None:
        while True:
            created, signal = await queue.get()
            delivered = False
            try:
                try:
                    delivered = await self._send_current(user_id, signal, created)
                except TelegramRetryAfter as e:
                    self._count("Telegram: повтор после лимита")
                    await asyncio.sleep(e.retry_after)
                    delivered = await self._send_current(user_id, signal, created)
            except Exception as e:
                self._count("Telegram: ошибка отправки")
                log.warning("Не удалось отправить сигнал %s: %s", user_id, e)
            finally:
                self._settle(user_id, signal, delivered)
                queue.task_done()
                await asyncio.sleep(self.pause)

    async def close(self) -> None:
        for task in self.workers.values():
            task.cancel()
        await asyncio.gather(*self.workers.values(), return_exceptions=True)
        if self._session is not None:
            await self._session.close()
        self._confirmation_cache.clear()
        self._confirmation_tasks.clear()
