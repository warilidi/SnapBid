"""Единый визуальный стиль экранов SnapBid в Telegram."""
import html

BRAND = "✦ <b>SNAP</b>BID ✦"
TAGLINE = "<i>CS2 MARKET INTELLIGENCE</i>"
RULE = "━━━━━━━━━━━━━━━━━━"
FOOTER = "<i>SnapBid · решения на основе данных</i>"


def escape(value: object) -> str:
    return html.escape(str(value), quote=False)


def screen(title: str, body: str, subtitle: str = "") -> str:
    lines = [BRAND, TAGLINE, RULE, f"<b>{escape(title)}</b>"]
    if subtitle:
        lines.append(f"<i>{escape(subtitle)}</i>")
    lines.extend(["", body.strip(), "", RULE, FOOTER])
    return "\n".join(lines)


def field(label: str, value: object) -> str:
    return f"<b>{escape(label)}:</b> {escape(value)}"


def status(active: bool, active_text: str = "активен", inactive_text: str = "выключен") -> str:
    if active:
        return f"● <b>{escape(active_text)}</b>"
    return f"○ <b>{escape(inactive_text)}</b>"
