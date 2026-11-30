"""Reusable inline keyboards for bot navigation."""
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from access import Promo


def main_menu(has_access: bool, can_buy: bool, is_admin: bool) -> InlineKeyboardMarkup:
    rows = []
    if has_access:
        rows.append([
            InlineKeyboardButton(text="Статус", callback_data="menu:status"),
            InlineKeyboardButton(text="Настройки", callback_data="menu:settings"),
        ])
        rows.append([
            InlineKeyboardButton(text="Площадки и фильтры", callback_data="markets:open"),
        ])
    if can_buy:
        rows.append([InlineKeyboardButton(text="Подписка", callback_data="menu:buy")])
    if is_admin:
        rows.append([InlineKeyboardButton(text="Админ-панель", callback_data="menu:admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_menu(label: str = "В главное меню") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data="menu:home")]])


def status_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Обновить", callback_data="menu:status")],
        [InlineKeyboardButton(text="В главное меню", callback_data="menu:home")],
    ])


def settings_menu(paused: bool) -> InlineKeyboardMarkup:
    action = "resume" if paused else "pause"
    label = "Включить сигналы" if paused else "Поставить на паузу"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"settings:{action}")],
        [InlineKeyboardButton(text="Площадки и фильтры", callback_data="markets:open")],
        [InlineKeyboardButton(text="В главное меню", callback_data="menu:home")],
    ])


def marketplaces_menu(skinport_enabled: bool, bitskins_enabled: bool = False,
                      csfloat_enabled: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for name, provider, enabled in (
            ("Skinport", "skinport", skinport_enabled),
            ("BitSkins", "bitskins", bitskins_enabled),
            ("CSFloat", "csfloat", csfloat_enabled)):
        state = "● ВКЛ" if enabled else "○ ВЫКЛ"
        rows.append([InlineKeyboardButton(
            text=f"{name}   {state}", callback_data=f"markets:toggle:{provider}")])
    rows.append([InlineKeyboardButton(text="Назад к настройкам", callback_data="menu:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_menu(stars_enabled: bool) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="Участники", callback_data="admin:users"),
         InlineKeyboardButton(text="Приглашение", callback_data="admin:invite")],
        [InlineKeyboardButton(text="Выдать доступ", callback_data="admin:usage:sub"),
         InlineKeyboardButton(text="Отозвать доступ", callback_data="admin:usage:revoke")],
        [InlineKeyboardButton(text="Промокоды", callback_data="admin:promos")],
    ]
    if stars_enabled:
        rows.append([InlineKeyboardButton(text="Возврат Stars", callback_data="admin:usage:refund")])
    rows.append([InlineKeyboardButton(text="В главное меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def promo_menu(has_active: bool) -> InlineKeyboardMarkup:
    rows = []
    if has_active:
        rows.append([InlineKeyboardButton(
            text="Отключить промокод", callback_data="promo:off")])
    rows.append([InlineKeyboardButton(text="К оплате", callback_data="menu:buy")])
    rows.append([InlineKeyboardButton(text="В главное меню", callback_data="menu:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def promos_menu(promos: list[Promo]) -> InlineKeyboardMarkup:
    rows = []
    for promo in promos[:12]:
        if promo.active:
            rows.append([InlineKeyboardButton(
                text=f"Отключить {promo.code}", callback_data=f"admin:promo:disable:{promo.code}")])
    rows.append([InlineKeyboardButton(text="Создать промокод", callback_data="admin:promo:new")])
    rows.append([InlineKeyboardButton(text="Назад", callback_data="menu:admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
