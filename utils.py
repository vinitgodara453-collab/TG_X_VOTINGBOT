import html
import io
import re
from datetime import datetime, timedelta
from typing import Any, Optional, Union
from urllib.parse import quote

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import db

SEP = "━━━━━━━━━━━━━━━━━━━"


def esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""), quote=True)


def fmt_inr(amount: float) -> str:
    a = float(amount or 0)
    return f"₹{int(a)}" if a == int(a) else f"₹{a:.2f}"


def fmt_dt(dt: Optional[datetime]) -> str:
    if not dt:
        return "Lifetime"
    return dt.strftime("%d %b %Y · %I:%M %p UTC")


def fmt_remaining(exp: Optional[datetime]) -> str:
    if exp is None:
        return "Unlimited"
    diff = exp - db.utcnow()
    secs = int(diff.total_seconds())
    if secs <= 0:
        return "Expired"
    if secs >= 3650 * 86400:
        return "Lifetime ♾"
    days = secs // 86400
    hours = (secs % 86400) // 3600
    if days > 0:
        return f"{days}d {hours}h left"
    mins = (secs % 3600) // 60
    return f"{hours}h {mins}m left"


def parse_duration(raw: str) -> Optional[timedelta]:
    """Parse durations like '30m', '6h', '2d', '1w' into a timedelta."""
    s = str(raw or "").strip().lower()
    if s in ("manual", "none", "skip", "0", "no"):
        return None
    m = re.fullmatch(r"(\d+)\s*([mhdw])", s)
    if not m:
        return None
    val = int(m.group(1))
    unit = m.group(2)
    if val <= 0:
        return None
    if unit == "m":
        return timedelta(minutes=min(val, 60 * 24 * 60))
    if unit == "h":
        return timedelta(hours=min(val, 24 * 60))
    if unit == "d":
        return timedelta(days=min(val, 90))
    if unit == "w":
        return timedelta(weeks=min(val, 12))
    return None


_SMALLCAPS_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ",
)


def sc(text: str) -> str:
    """Convert ASCII letters to clean Unicode Small Caps for styled buttons."""
    return str(text or "").translate(_SMALLCAPS_MAP)


def B(
    text: str,
    callback_data: Optional[str] = None,
    *,
    url: Optional[str] = None,
    style: Optional[str] = None,
) -> InlineKeyboardButton:
    """Create InlineKeyboardButton with optional Bot API 9.4 color style ('success' | 'primary' | 'danger')."""
    kwargs: dict[str, Any] = {"text": str(text)[:64]}
    if url:
        kwargs["url"] = url
    elif callback_data is not None:
        kwargs["callback_data"] = str(callback_data)[:64]
    if style in ("success", "primary", "danger"):
        try:
            return InlineKeyboardButton(**kwargs, style=style)
        except TypeError:
            pass
    return InlineKeyboardButton(**kwargs)


def KB(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def chunk(items: list[Any], n: int) -> list[list[Any]]:
    return [items[i : i + n] for i in range(0, len(items), n)]


async def safe_edit(
    target: Union[CallbackQuery, Message],
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    *,
    disable_preview: bool = True,
) -> None:
    """Safely edit a caption or text message, falling back to sending a new message if needed."""
    if isinstance(target, CallbackQuery):
        msg = target.message
        if msg is None:
            return
        try:
            if msg.photo or msg.video or msg.document:
                await msg.edit_caption(
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
            else:
                await msg.edit_text(
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=disable_preview,
                )
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                return
        except Exception:
            pass
        try:
            await msg.answer(
                text=text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                disable_web_page_preview=disable_preview,
            )
        except Exception:
            pass
    else:
        await target.answer(
            text=text,
            parse_mode="HTML",
            reply_markup=reply_markup,
            disable_web_page_preview=disable_preview,
        )


def build_upi_url(upi_id: str, name: str, amount: float, note: str) -> str:
    return (
        f"upi://pay?pa={quote(upi_id.strip())}"
        f"&pn={quote(name.strip()[:40])}"
        f"&am={float(amount):.2f}"
        f"&cu=INR"
        f"&tn={quote(note.strip()[:50])}"
    )


def generate_qr_png(data: str) -> Optional[bytes]:
    """Generate QR PNG bytes if qrcode library is installed."""
    try:
        import qrcode

        img = qrcode.make(data)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        return buf.getvalue()
    except Exception:
        return None


def _is_active_member(member: Any) -> bool:
    status = str(getattr(member, "status", "") or "").lower()
    if status in ("member", "administrator", "creator"):
        return True
    if status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


async def check_force_join(bot, user_id: int, channels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return list of channels the user has NOT joined yet (global guard)."""
    if db.is_admin(user_id):
        return []
    missing: list[dict[str, Any]] = []
    for ch in channels:
        chat_id = ch.get("chat_id")
        if chat_id is None:
            continue
        try:
            member = await bot.get_chat_member(chat_id, user_id)
            if not _is_active_member(member):
                missing.append(ch)
        except Exception:
            # Global menu guard skips lost-access channels; voting uses verify_membership_strict instead.
            continue
    return missing


async def verify_membership_strict(
    bot,
    user_id: int,
    channels: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Strictly verify live membership for voting. Never fails open on API errors.
    Returns (missing_channels, error_channels).
    """
    missing: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[int] = set()
    for ch in channels:
        chat_id = ch.get("chat_id")
        if chat_id is None:
            continue
        cid = int(chat_id)
        if cid in seen:
            continue
        seen.add(cid)
        try:
            member = await bot.get_chat_member(cid, user_id)
            if not _is_active_member(member):
                missing.append(ch)
        except Exception:
            errors.append(ch)
    return missing, errors


def welcome_caption(user_id: int, full_name: str) -> str:
    title = esc(db.get_setting("bot_title", "VOTING VOTE"))
    powered = esc(db.get_setting("powered_by", "RVN"))
    mention = f"<a href='tg://user?id={int(user_id)}'>{esc(full_name or 'User')}</a>"
    return (
        f"{{ 🗳 }} <b>WELCOME TO</b>\n"
        f"     <b>{title} !</b>\n\n"
        f"<b>HEY,</b> {mention} ♡\n\n"
        f"✦ <b>THiS Is WHERE YOUR VOTE</b>\n"
        f"   <b>ACTUALLY MATTERs.</b> ✨\n\n"
        f"🎀 CREATE YOUR GIVEAWAY\n"
        f"👀 BRING YOUR CANDIDATEs\n"
        f"🗳 VOTE FOR YOUR FAVE\n"
        f"🏆 WATCH THE WINNERs\n"
        f"{SEP}\n"
        f"💅 <b>CREATE. VOTE. CONQUER.</b>\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )
