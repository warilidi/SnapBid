"""Платный доступ: счета Crypto Bot (Crypto Pay API)."""
import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import aiohttp
from aiogram import Bot
from aiogram.types import (InlineKeyboardButton, InlineKeyboardMarkup,
                           LinkPreviewOptions)

from access import Access, Promo
from config import Config
from ui import field, screen

log = logging.getLogger("billing")
INVOICE_TTL = 3600
CHECK_EVERY = 10
PREVIEW_OFF = LinkPreviewOptions(is_disabled=True)


def date(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m.%Y %H:%M UTC")


@dataclass(frozen=True)
class BillingQuote:
    base_amount: str
    amount: str
    promo: Promo | None


class CryptoPay:
    def __init__(self, token: str, url: str) -> None:
        self.token, self.url = token, url.rstrip("/")

    async def call(self, method: str, params: dict):
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                    f"{self.url}/api/{method}", json=params,
                    headers={"Crypto-Pay-API-Token": self.token}) as resp:
                data = await resp.json(content_type=None)
        if not data.get("ok"):
            raise RuntimeError(f"Crypto Pay {method}: {data.get('error')}")
        return data["result"]

    async def create_invoice(self, **params) -> dict:
        return await self.call("createInvoice", params)

    async def get_invoices(self, ids: list[int]) -> list[dict]:
        result = await self.call("getInvoices", {
            "invoice_ids": ",".join(map(str, ids)), "count": len(ids)})
        # Принимаем оба вида ответа: список или объект с полем items
        return result["items"] if isinstance(result, dict) else result


class Billing:
    def __init__(self, access: Access, api: CryptoPay, cfg: Config) -> None:
        self.access, self.api, self.cfg = access, api, cfg
        self.db = access.db
        self.lock = asyncio.Lock()
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS invoices (
                invoice_id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT,
                days INTEGER, url TEXT, status TEXT, created REAL)""")
            columns = {r[1] for r in self.db.execute("PRAGMA table_info(invoices)")}
            if "promo_code" not in columns:
                self.db.execute("ALTER TABLE invoices ADD COLUMN promo_code TEXT")
            if "amount" not in columns:
                self.db.execute("ALTER TABLE invoices ADD COLUMN amount TEXT")

    @property
    def offer(self) -> str:
        c = self.cfg
        return f"SnapBid · доступ на {c.sub_days} дней"

    def quote(self, user_id: int) -> BillingQuote:
        promo = self.access.active_promo(user_id)
        base = Decimal(self.cfg.sub_price)
        amount = base
        if promo:
            amount = (base * (100 - promo.percent) / 100).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
            amount = max(amount, Decimal("0.01"))
        return BillingQuote(format(base, "f"), format(amount, "f"), promo)

    async def invoice_url(self, user_id: int, name: str) -> str:
        if self.access.is_banned(user_id):
            raise PermissionError("Доступ заблокирован")
        quote = self.quote(user_id)
        promo_code = quote.promo.code if quote.promo else None
        async with self.lock:  # двойное нажатие не создаёт два счёта
            row = self.db.execute(
                "SELECT url FROM invoices WHERE user_id = ? AND status = 'pending' "
                "AND created > ? AND promo_code IS ?",
                (user_id, time.time() - INVOICE_TTL + 300, promo_code)).fetchone()
            if row:
                return row[0]
            description = self.offer
            if quote.promo:
                description += f" · {quote.promo.code} (−{quote.promo.percent}%)"
            invoice = await self.api.create_invoice(
                currency_type="crypto", asset=self.cfg.sub_asset,
                amount=quote.amount, description=description,
                payload=str(user_id), expires_in=INVOICE_TTL,
                allow_anonymous=False)
            url = invoice["bot_invoice_url"]
            with self.db:
                self.db.execute(
                    "INSERT INTO invoices "
                    "(invoice_id, user_id, name, days, url, status, created, promo_code, amount) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                    (invoice["invoice_id"], user_id, name, self.cfg.sub_days,
                     url, time.time(), promo_code, quote.amount))
            return url

    def settle(self, invoice_id: int) -> tuple[int, float | None] | None:
        """Засчитывает оплату ровно один раз."""
        with self.db:  # статус и доступ меняются одной транзакцией
            cur = self.db.execute(
                "UPDATE invoices SET status = 'paid' "
                "WHERE invoice_id = ? AND status = 'pending'", (invoice_id,))
            if cur.rowcount != 1:
                return None
            user_id, name, days, promo_code = self.db.execute(
                "SELECT user_id, name, days, promo_code FROM invoices WHERE invoice_id = ?",
                (invoice_id,)).fetchone()
            if self.access.is_banned(user_id):
                return user_id, None
            expires = self.access.grant(user_id, name, days)
            if expires != float("inf"):
                self.access.consume_promo(user_id, promo_code)
            return user_id, expires

    async def check(self, bot: Bot) -> None:
        ids = [r[0] for r in self.db.execute(
            "SELECT invoice_id FROM invoices WHERE status = 'pending' ORDER BY created")]
        for i in range(0, len(ids), 100):
            for invoice in await self.api.get_invoices(ids[i:i + 100]):
                if invoice["status"] == "expired":
                    with self.db:
                        self.db.execute(
                            "UPDATE invoices SET status = 'expired' WHERE invoice_id = ? "
                            "AND status = 'pending'", (invoice["invoice_id"],))
                elif invoice["status"] == "paid":
                    result = self.settle(invoice["invoice_id"])
                    if result:
                        await self.notify(bot, invoice["invoice_id"], *result)

    async def notify(self, bot: Bot, invoice_id: int, user_id: int,
                     expires: float | None) -> None:
        if expires is None:
            user_text = screen(
                "Оплата получена",
                "Оплата получена, доступ заблокирован. Напишите <code>/paysupport</code>.",
                "Требуется проверка администратором")
            admin_text = screen(
                "Платёж заблокированного пользователя",
                f"{field('ID', user_id)}<br/>{field('Счёт', invoice_id)}<br/><br/>"
                "<i>Проверьте возврат и свяжитесь с пользователем.</i>")
        elif expires == float("inf"):
            user_text = screen(
                "Оплата не требуется",
                "У вас уже бессрочный доступ. Напишите <code>/paysupport</code>.",
                "Администратор проверит возврат")
            admin_text = screen(
                "Лишняя оплата",
                f"{field('ID', user_id)}<br/>{field('Счёт', invoice_id)}")
        else:
            user_text = screen(
                "Оплата получена",
                f"{field('Доступ до', date(expires))}<br/><br/>"
                "<i>Откройте /start, чтобы настроить сигналы.</i>",
                "Подписка активна")
            admin_text = screen(
                "Новый платёж Crypto Bot",
                f"{field('ID', user_id)}<br/>{field('Счёт', invoice_id)}")
        for chat, text in ((user_id, user_text), (self.cfg.admin_id, admin_text)):
            try:
                await bot.send_message(
                    chat, text, parse_mode="HTML",
                    link_preview_options=PREVIEW_OFF)
            except Exception as e:
                log.warning("Не удалось уведомить %s: %s", chat, e)

    async def run(self, bot: Bot) -> None:
        while True:
            try:
                await self.check(bot)
            except Exception as e:
                log.warning("Не удалось проверить оплаты: %s", e)
            await asyncio.sleep(CHECK_EVERY)


def pay_keyboard(url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Оплатить в Crypto Bot", url=url)],
        [InlineKeyboardButton(text="В главное меню", callback_data="menu:home")],
    ])
