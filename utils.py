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


_CHANNEL_ID_CACHE: dict[str, int] = {}


def progress_bar(done: int, total: int, width: int = 8) -> str:
    """Return a clean Unicode progress bar like '▓▓▓▓░░░░'."""
    if total <= 0:
        return "▓" * width
    filled = max(0, min(width, round((done / total) * width)))
    return "▓" * filled + "░" * (width - filled)


def parse_telegram_channel_ref(raw: str) -> Optional[Union[int, str]]:
    """Safely parse @username, https://t.me/<username>, or numeric -100... chat ID."""
    s = str(raw or "").strip()
    if not s:
        return None
    m_url = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{3,31})/?(?:\?.*)?", s, flags=re.IGNORECASE)
    if m_url:
        uname = m_url.group(1)
        if uname.lower() in ("joinchat", "addlist", "share", "c", "s", "proxy"):
            return None
        return f"@{uname}"
    m_user = re.fullmatch(r"@([A-Za-z][A-Za-z0-9_]{3,31})", s)
    if m_user:
        return f"@{m_user.group(1)}"
    if re.fullmatch(r"-100\d{5,20}", s) or re.fullmatch(r"-\d{5,20}", s):
        return int(s)
    return None


def safe_tme_url(url: str, username: str = "") -> str:
    """Validate that a channel URL is strictly an https://t.me link."""
    u = str(url or "").strip()
    if u and re.fullmatch(r"https://t\.me/[A-Za-z0-9_+\-/=?&]+", u):
        return u
    un = str(username or "").strip().lstrip("@")
    if un and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", un):
        return f"https://t.me/{un}"
    return ""


def _channel_dedupe_key(ch: dict[str, Any]) -> Optional[str]:
    cid = ch.get("chat_id")
    if cid is not None and str(cid).lstrip("-").isdigit():
        return f"id:{int(cid)}"
    uname = str(ch.get("username") or "").strip().lstrip("@").lower()
    if not uname:
        m = re.fullmatch(r"https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?(?:\?.*)?", str(ch.get("url") or "").strip(), flags=re.IGNORECASE)
        if m:
            uname = m.group(1).lower()
    if uname:
        return f"un:{uname}"
    return None


def _channel_ref(ch: dict[str, Any]) -> Optional[Union[int, str]]:
    cid = ch.get("chat_id")
    if cid is not None and str(cid).lstrip("-").isdigit():
        return int(cid)
    uname = str(ch.get("username") or "").strip().lstrip("@")
    if not uname:
        parsed = parse_telegram_channel_ref(str(ch.get("url") or ""))
        if isinstance(parsed, str) and parsed.startswith("@"):
            uname = parsed[1:]
    if uname:
        cached = _CHANNEL_ID_CACHE.get(uname.lower())
        return cached if cached is not None else f"@{uname}"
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
    _joined, missing, _errors = await verify_membership_detailed(bot, user_id, channels, fail_closed=False)
    return missing


async def verify_membership_detailed(
    bot,
    user_id: int,
    channels: list[dict[str, Any]],
    *,
    fail_closed: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Verify live membership across numeric chat_ids and @username channels.
    Returns (joined_channels, missing_channels, error_channels).
    """
    joined: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_ids: set[int] = set()
    for ch in channels:
        dkey = _channel_dedupe_key(ch)
        if not dkey or dkey in seen_keys:
            continue
        ref = _channel_ref(ch)
        if ref is None:
            continue
        seen_keys.add(dkey)
        ch_copy = dict(ch)
        try:
            member = await bot.get_chat_member(ref, user_id)
            if isinstance(ref, str) and ref.startswith("@"):
                uname_low = ref[1:].lower()
                if uname_low not in _CHANNEL_ID_CACHE:
                    try:
                        chat_obj = await bot.get_chat(ref)
                        _CHANNEL_ID_CACHE[uname_low] = int(chat_obj.id)
                        ch_copy["chat_id"] = int(chat_obj.id)
                        if getattr(chat_obj, "title", None) and ch_copy.get("title") in ("", None):
                            ch_copy["title"] = str(chat_obj.title)
                    except Exception:
                        pass
            else:
                ch_copy["chat_id"] = int(ref)
            if ch_copy.get("chat_id") is not None:
                cid_int = int(ch_copy["chat_id"])
                if cid_int in seen_ids:
                    continue
                seen_ids.add(cid_int)
            if _is_active_member(member):
                joined.append(ch_copy)
            else:
                missing.append(ch_copy)
        except Exception:
            if fail_closed:
                errors.append(ch_copy)
    return joined, missing, errors


async def verify_membership_strict(
    bot,
    user_id: int,
    channels: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Strictly verify live membership for voting/entry. Never fails open on API errors.
    Returns (missing_channels, error_channels).
    """
    _joined, missing, errors = await verify_membership_detailed(bot, user_id, channels, fail_closed=True)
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
