"""Core Giveaway & Live Channel Voting engine."""
import asyncio
import csv
import io
import json
import random
import time
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, ChatMemberUpdated, Message

import db
from config import (
    FIXED_FORCE_CHANNEL_TITLE,
    FIXED_FORCE_CHANNEL_URL,
    FIXED_FORCE_CHANNEL_USERNAME,
)
from utils import (
    B,
    KB,
    SEP,
    chunk,
    esc,
    fmt_dt,
    parse_duration,
    parse_telegram_channel_ref,
    progress_bar,
    safe_edit,
    safe_tme_url,
    verify_membership_detailed,
)

router = Router()

# Debounce map for live channel vote button edits to avoid 429 flood waits
_edit_locks: dict[int, float] = {}
# Per-user cooldown for vote taps (stops autoclicker spam)
_VOTE_RL: dict[int, float] = {}
# Active 1-tap human verification challenges: uid -> {"ans": str, "gw_id": int, "cand_id": int, "exp": float}
_CAPTCHAS: dict[int, dict] = {}
# Cached invite links for private giveaway channels: chat_id -> (ts, url)
_INVITE_CACHE: dict[int, tuple[float, str]] = {}
# Burst detector: (gw_id, cand_id) -> list[timestamps]
_BURST_TRACK: dict[tuple[int, int], list[float]] = {}
_BURST_ALERT_RL: dict[int, float] = {}

_CAPTCHA_CHOICES = [
    ("🗳", "ballot", "🗳 Ballot Box"),
    ("🍎", "apple", "🍎 Apple"),
    ("⚽", "ball", "⚽ Football"),
    ("🚗", "car", "🚗 Car"),
]


class GWState(StatesGroup):
    connect_channel = State()
    # Create Giveaway wizard
    create_title = State()
    create_prize = State()
    create_banner = State()
    create_winners = State()
    create_duration = State()
    create_force_join = State()
    create_vote_mode = State()
    manage_force_join = State()
    # Add Candidate (by owner)
    add_cand_name = State()
    add_cand_bio = State()
    add_cand_photo = State()
    # Optional customize entry after auto-join
    edit_entry_name = State()
    edit_entry_bio = State()
    edit_entry_photo = State()
    # Self-join candidate submission
    join_name = State()
    join_bio = State()
    join_photo = State()


def _fixed_force_channel() -> dict:
    """Permanently fixed owner force-join channel included in every giveaway."""
    return {
        "chat_id": None,
        "username": FIXED_FORCE_CHANNEL_USERNAME,
        "title": FIXED_FORCE_CHANNEL_TITLE,
        "url": safe_tme_url(FIXED_FORCE_CHANNEL_URL, FIXED_FORCE_CHANNEL_USERNAME),
        "fixed": True,
    }


def _is_fixed_channel(ch: dict) -> bool:
    if ch.get("fixed"):
        return True
    fixed_un = FIXED_FORCE_CHANNEL_USERNAME.strip().lstrip("@").lower()
    if not fixed_un:
        return False
    un = str(ch.get("username") or "").strip().lstrip("@").lower()
    if un == fixed_un:
        return True
    url = str(ch.get("url") or "").strip().lower()
    return f"t.me/{fixed_un}" in url


def _bot_uname() -> str:
    from handlers.home import get_bot_username

    return get_bot_username()


def _cand_entry_no(gw_id: int, cand_id: int) -> int:
    cands = sorted(db.list_candidates(gw_id, status="approved"), key=lambda x: int(x["id"]))
    for idx, c in enumerate(cands, start=1):
        if int(c["id"]) == int(cand_id):
            return idx
    return max(1, len(cands))


def _post_link_for(chat_id: Optional[int], channel_username: str, msg_id: Optional[int]) -> str:
    if not chat_id or not msg_id:
        return ""
    uname = (channel_username or "").lstrip("@")
    if uname:
        return f"https://t.me/{uname}/{int(msg_id)}"
    s = str(int(chat_id))
    if s.startswith("-100"):
        return f"https://t.me/c/{s[4:]}/{int(msg_id)}"
    return ""


async def fetch_channel_banner_bytes(bot, chat_id: Optional[int]) -> Optional[bytes]:
    """Download the giveaway channel / group's profile photo as JPEG bytes for automatic banner use."""
    if not chat_id:
        return None
    try:
        chat = await bot.get_chat(int(chat_id))
        photo = getattr(chat, "photo", None)
        big_id = getattr(photo, "big_file_id", None) if photo else None
        if not big_id:
            return None
        f = await bot.get_file(big_id)
        if not getattr(f, "file_path", None):
            return None
        buf = io.BytesIO()
        await bot.download_file(f.file_path, destination=buf)
        raw = buf.getvalue()
        return raw if raw else None
    except Exception as e:
        print(f"[banner] auto GC photo fetch skipped for {chat_id}: {e}")
        return None


def _cand_vote_caption(gw: dict, cand: dict, ended: bool = False) -> str:
    entry_no = _cand_entry_no(gw["id"], cand["id"])
    uname = (cand.get("username") or "").lstrip("@")
    name_html = f"<a href='tg://user?id={int(cand['user_id'])}'>{esc(cand['name'])}</a>" if cand.get("user_id") else f"<b>{esc(cand['name'])}</b>"
    uname_part = f" (@{esc(uname)})" if uname else ""
    bio_line = f"\n💬 <b>Bio:</b> <i>{esc(cand['bio'])}</i>" if cand.get("bio") else ""
    ch_line = f"\n📢 <b>Channel:</b> {esc(gw['channel_title'])}" if gw.get("channel_title") else ""
    prize_line = f"\n🎁 <b>Prize:</b> <b>{esc(gw['prize'])}</b>" if gw.get("prize") else ""
    status_line = "\n🏁 <b>STATUS: VOTING ENDED</b>" if ended else "\n🟢 <b>STATUS: LIVE VOTING</b>"
    powered = esc(db.get_setting("powered_by", "RVN"))
    return (
        f"╔══════════════════════╗\n"
        f"   🗳 <b>{esc(gw['title'].upper())}</b>\n"
        f"╚══════════════════════╝\n\n"
        f"✨ <b>PARTICIPANT #{entry_no}</b>\n"
        f"👤 <b>Name:</b> {name_html}{uname_part}"
        f"{bio_line}{ch_line}{prize_line}{status_line}\n"
        f"{SEP}\n"
        f"📊 <b>TOTAL VOTES:</b> <b>{int(cand['votes'])}</b>\n"
        f"{SEP}\n"
        f"<i>⚠️ Vote karne ke liye channel join + bot start zaroori hai!</i>\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )


def _cand_vote_kb(gw: dict, cand: dict, ended: bool = False) -> object:
    votes = int(cand["votes"])
    if ended:
        return KB([B(f"🏁 ENDED · {votes} Votes", "noop", style="danger")])
    uname = _bot_uname()
    short_name = str(cand["name"] or "Candidate")[:14]
    rows = [[B(f"⚡ Vote for {short_name} ({votes})", f"vt:{gw['id']}:{cand['id']}", style="success")]]
    action_row = []
    if uname:
        from urllib.parse import quote

        share_text = quote(f"Vote for {cand['name']} in {gw['title']}!")
        target_link = quote(f"https://t.me/{uname}?start=vote_{gw['code']}_{cand['id']}", safe="")
        share_url = f"https://t.me/share/url?url={target_link}&text={share_text}"
        action_row.append(B("📤 Share Vote", url=share_url, style="primary"))
        if gw.get("allow_self_join", 1):
            action_row.append(B("🎀 Join Giveaway", url=f"https://t.me/{uname}?start=join_{gw['code']}", style="primary"))
    if action_row:
        rows.append(action_row)
    return KB(*rows)


def _gw_promo_caption(gw: dict) -> str:
    prize_line = f"\n🎁 <b>Prize:</b> <b>{esc(gw['prize'])}</b>" if gw.get("prize") else ""
    end_txt = fmt_dt(db.parse_dt(gw["auto_end_at"])) if gw.get("auto_end_at") else "Manual"
    ch_line = f"\n📢 <b>Channel:</b> {esc(gw['channel_title'])}" if gw.get("channel_title") else ""
    req_cnt = len(_collect_vote_channels(gw))
    powered = esc(db.get_setting("powered_by", "RVN"))
    return (
        f"╔══════════════════════╗\n"
        f"   🎉 <b>{esc(gw['title'].upper())}</b>\n"
        f"╚══════════════════════╝\n\n"
        f"🚀 <b>GIVEAWAY ENTRY IS LIVE!</b>"
        f"{ch_line}{prize_line}\n"
        f"🔐 <b>Required Channels:</b> {req_cnt} (Auto-Verify)\n"
        f"🏆 <b>Winners:</b> {gw['winner_count']} | ⏳ <b>Ends:</b> {end_txt}\n"
        f"{SEP}\n"
        f"1️⃣ Niche <b>✨ Participate &amp; Auto-Join</b> dabao\n"
        f"2️⃣ Required channels join karke <b>Verify</b> dabao\n"
        f"3️⃣ Aapka voting card <b>AUTOMATIC</b> live add hoga! 🔥\n"
        f"{SEP}\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )


def _gw_promo_kb(gw: dict) -> object:
    uname = _bot_uname()
    rows = []
    if uname:
        rows.append([B("✨ Participate & Auto-Join", url=f"https://t.me/{uname}?start=join_{gw['code']}", style="success")])
        rows.append([B("📊 Live Leaderboard", url=f"https://t.me/{uname}?start=gw_{gw['code']}", style="primary")])
    else:
        rows.append([B("📊 Live Leaderboard", f"gw:lb:{gw['id']}", style="primary")])
    return KB(*rows)


async def _send_with_gw_banner(bot, chat_id: int, gw: dict, caption: str, kb: object, photo_override: str = "") -> Optional[Message]:
    """Send a photo card using candidate photo > cached banner > auto-fetched GC profile photo > text fallback."""
    if photo_override:
        return await bot.send_photo(chat_id, photo_override, caption=caption, parse_mode="HTML", reply_markup=kb)

    cached_banner = str(gw.get("banner_file_id") or "").strip()
    if cached_banner:
        try:
            return await bot.send_photo(chat_id, cached_banner, caption=caption, parse_mode="HTML", reply_markup=kb)
        except Exception:
            # Cached file_id may have expired or been cleared -> re-fetch GC profile photo
            pass

    raw = await fetch_channel_banner_bytes(bot, gw.get("channel_id") or chat_id)
    if raw:
        sent = await bot.send_photo(
            chat_id,
            BufferedInputFile(raw, filename="gc_banner.jpg"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=kb,
        )
        try:
            if getattr(sent, "photo", None):
                fid = sent.photo[-1].file_id
                db.update_giveaway(gw["id"], banner_file_id=fid)
                gw["banner_file_id"] = fid
        except Exception:
            pass
        return sent

    return await bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def publish_candidate_card(bot, gw: dict, cand: dict) -> Optional[Message]:
    """Publish a LvVotingBot-style live voting card (with auto GC profile photo banner) in the connected channel."""
    chat_id = gw.get("channel_id")
    if not chat_id:
        return None
    caption = _cand_vote_caption(gw, cand, ended=(gw["status"] == "ended"))
    kb = _cand_vote_kb(gw, cand, ended=(gw["status"] == "ended"))
    try:
        sent = await _send_with_gw_banner(
            bot,
            int(chat_id),
            gw,
            caption,
            kb,
            photo_override=str(cand.get("photo_file_id") or "").strip(),
        )
        if sent:
            db.update_candidate(cand["id"], post_chat_id=chat_id, post_message_id=sent.message_id)
        return sent
    except Exception as e:
        print(f"[vote] failed to post candidate {cand['id']} to {chat_id}: {e}")
        return None


async def refresh_candidate_card(bot, gw: dict, cand: dict, force: bool = False) -> None:
    chat_id = cand.get("post_chat_id")
    msg_id = cand.get("post_message_id")
    if not chat_id or not msg_id:
        return
    now = time.time()
    if not force and (now - _edit_locks.get(cand["id"], 0.0) < 1.2):
        return
    _edit_locks[cand["id"]] = now
    ended = gw["status"] == "ended"
    caption = _cand_vote_caption(gw, cand, ended=ended)
    kb = _cand_vote_kb(gw, cand, ended=ended)
    try:
        try:
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=msg_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        except TelegramBadRequest as e:
            err = str(e).lower()
            if "message is not modified" in err:
                return
            if "no caption" not in err and "not a media" not in err and "no text" not in err:
                print(f"[vote] edit warning: {e}")
                return
        await bot.edit_message_text(
            text=caption,
            chat_id=chat_id,
            message_id=msg_id,
            parse_mode="HTML",
            reply_markup=kb,
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            print(f"[vote] edit warning: {e}")
    except Exception:
        pass


def _leaderboard_text(gw: dict, cands: list[dict], title_prefix: str = "📊 LIVE LEADERBOARD") -> str:
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for idx, c in enumerate(cands[:20], start=1):
        m = medals[idx - 1] if idx <= 3 else f"<b>{idx}.</b>"
        uname = f" (@{esc(c['username'])})" if c.get("username") else ""
        lines.append(f"{m} {esc(c['name'])}{uname} — <b>{int(c['votes'])}</b> votes")
    body = "\n".join(lines) if lines else "<i>No approved candidates yet.</i>"
    total_v = sum(int(c["votes"]) for c in cands)
    powered = esc(db.get_setting("powered_by", "RVN"))
    return (
        f"<b>{title_prefix}</b>\n"
        f"🎁 <b>{esc(gw['title'])}</b>\n{SEP}\n"
        f"{body}\n{SEP}\n"
        f"👥 <b>Candidates:</b> {len(cands)} | 🗳 <b>Total Votes:</b> {total_v}\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )


async def finalize_giveaway(bot, gw_id: int) -> tuple[bool, str]:
    gw = db.get_giveaway(gw_id)
    if not gw or gw["status"] == "ended":
        return False, "Giveaway already ended."
    db.update_giveaway(gw_id, status="ended", ended_at=db.utcnow_iso())
    gw["status"] = "ended"

    cands = db.list_candidates(gw_id, status="approved")
    for c in cands:
        await refresh_candidate_card(bot, gw, c, force=True)

    winners_n = max(1, int(gw.get("winner_count") or 1))
    winners = cands[:winners_n]
    medals = ["🥇", "🥈", "🥉"]
    win_lines = []
    for idx, w in enumerate(winners, start=1):
        m = medals[idx - 1] if idx <= 3 else f"#{idx}"
        uname = f" (@{esc(w['username'])})" if w.get("username") else ""
        win_lines.append(f"{m} <b>{esc(w['name'])}</b>{uname} — <b>{int(w['votes'])} votes</b>")
    win_body = "\n".join(win_lines) if win_lines else "<i>No candidates participated.</i>"
    prize_line = f"\n🎁 <b>Prize:</b> {esc(gw['prize'])}" if gw.get("prize") else ""
    powered = esc(db.get_setting("powered_by", "RVN"))

    summary = (
        f"🏆 <b>GIVEAWAY ENDED — WINNERS!</b>\n"
        f"🎉 <b>{esc(gw['title'])}</b>{prize_line}\n{SEP}\n"
        f"{win_body}\n{SEP}\n"
        f"📊 <b>Total Votes:</b> {sum(int(c['votes']) for c in cands)} | <b>Candidates:</b> {len(cands)}\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )

    if gw.get("channel_id"):
        try:
            await bot.send_message(gw["channel_id"], summary, parse_mode="HTML")
        except Exception:
            pass
    try:
        await bot.send_message(gw["owner_id"], summary, parse_mode="HTML")
    except Exception:
        pass
    return True, summary


# ==================== Connect Channel ====================

@router.callback_query(F.data == "gw:connect")
async def cb_connect_channel(cq: CallbackQuery, state: Optional[FSMContext] = None) -> None:
    if state is not None:
        await state.clear()
    try:
        await cq.answer()
    except Exception:
        pass
    channels = db.list_connected_channels(cq.from_user.id)
    uname = _bot_uname()
    lines = []
    rows = []
    for ch in channels:
        ref = f"@{ch['username']}" if ch.get("username") else str(ch["chat_id"])
        lines.append(f"• <b>{esc(ch['title'])}</b> (<code>{esc(ref)}</code>)")
        rows.append([B(f"🗑 Remove {ch['title'][:18]}", f"gw:chdel:{ch['chat_id']}", style="danger")])

    body = "\n".join(lines) if lines else "<i>No channels connected yet.</i>"
    if uname:
        rows.insert(
            0,
            [
                B(
                    "➕ Add Bot to Channel ↗",
                    url=f"https://t.me/{uname}?startchannel=true&admin=post_messages+edit_messages+delete_messages+invite_users",
                    style="success",
                )
            ],
        )
    rows.append([B("📩 Verify / Add by @Username or Forward", "gw:ch_prompt", style="primary")])
    rows.append([B("✦ Create Giveaway", "gw:create", style="success"), B("⬅️ Menu", "home:main", style="primary")])

    await safe_edit(
        cq,
        f"🔗 <b>CONNECTED CHANNELS</b>\n{SEP}\n{body}\n{SEP}\n"
        "<i>Make sure the bot is Admin with Post, Edit &amp; Invite Users permission so it can verify voters &amp; auto-revoke left members' votes.</i>",
        KB(*rows),
    )


@router.callback_query(F.data == "gw:ch_prompt")
async def cb_ch_prompt(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.set_state(GWState.connect_channel)
    await safe_edit(
        cq,
        f"🔗 <b>CONNECT A CHANNEL</b>\n{SEP}\n"
        "1. Add this bot as <b>Admin</b> in your channel.\n"
        "2. <b>Forward any message</b> from that channel here, OR send its <code>@username</code> / <code>-100...</code> ID.",
        KB([B("❌ Cancel", "gw:connect", style="danger")]),
    )


@router.message(StateFilter(GWState.connect_channel))
async def msg_connect_channel(msg: Message, state: FSMContext) -> None:
    chat_ref = None
    if msg.forward_from_chat and msg.forward_from_chat.type in ("channel", "supergroup"):
        chat_ref = msg.forward_from_chat.id
    elif msg.text:
        t = msg.text.strip()
        if t.startswith("https://t.me/"):
            t = "@" + t.split("t.me/", 1)[1].strip("/").split("?")[0]
        if t.startswith("@") or (t.lstrip("-").isdigit()):
            chat_ref = int(t) if t.lstrip("-").isdigit() else t
    if chat_ref is None:
        return await msg.answer("❌ Please forward a channel post or send a valid <code>@username</code> / channel ID.")

    try:
        chat = await msg.bot.get_chat(chat_ref)
        me = await msg.bot.get_me()
        cm = await msg.bot.get_chat_member(chat.id, me.id)
        if cm.status not in ("administrator", "creator"):
            return await msg.answer("❌ Bot is not an Admin in that channel. Please promote it first and try again.")
    except Exception as e:
        return await msg.answer(f"❌ Could not access channel: <code>{esc(e)}</code>\nMake sure the bot is Admin there.")

    db.add_connected_channel(msg.from_user.id, chat.id, chat.title or "Channel", chat.username or "")
    await state.clear()
    await msg.answer(
        f"✅ <b>Channel Connected!</b>\n"
        f"📢 <b>{esc(chat.title)}</b> (<code>{chat.id}</code>)\n\n"
        "You can now launch live voting giveaways in this channel!",
        parse_mode="HTML",
        reply_markup=KB(
            [B("✦ Create Giveaway", "gw:create", style="success")],
            [B("🔗 Connected Channels", "gw:connect", style="primary")],
        ),
    )


@router.callback_query(F.data.startswith("gw:chdel:"))
async def cb_ch_del(cq: CallbackQuery) -> None:
    cid = int(cq.data.split(":", 2)[2])
    db.remove_connected_channel(cq.from_user.id, cid)
    try:
        await cq.answer("Channel removed.")
    except Exception:
        pass
    try:
        await cb_connect_channel(cq, None)
    except Exception:
        pass


# ==================== Create Giveaway Wizard ====================

@router.callback_query(F.data == "gw:create")
async def cb_create_start(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    uid = cq.from_user.id
    pkey, plan, _ = db.get_user_effective_plan(uid)
    active = db.count_active_giveaways(uid)
    if active >= int(plan["max_giveaways"]):
        await cq.answer()
        return await safe_edit(
            cq,
            f"🔒 <b>LIMIT REACHED</b>\n{SEP}\n"
            f"Your <b>{plan['badge']}</b> plan allows <b>{plan['max_giveaways']}</b> active giveaway(s).\n"
            "End an existing giveaway or upgrade your Membership to create more!",
            KB(
                [B("💎 Upgrade Membership", "mem:plans", style="success")],
                [B("◇ End Giveaway", "gw:end_list", style="danger")],
                [B("⬅️ Back", "home:main", style="primary")],
            ),
        )

    await cq.answer()
    channels = db.list_connected_channels(uid)
    rows = []
    for ch in channels[:10]:
        rows.append([B(f"📢 {ch['title'][:30]}", f"gw:newch:{ch['chat_id']}", style="primary")])
    rows.append([B("🔗 Connect New Channel", "gw:ch_prompt", style="primary")])
    rows.append([B("🔗 Link-Only Mode (No Channel)", "gw:newch:0", style="success")])
    rows.append([B("❌ Cancel", "home:main", style="danger")])
    await safe_edit(
        cq,
        f"✦ <b>CREATE GIVEAWAY (Step 1/7)</b>\n{SEP}\n"
        "Select where candidate voting cards should be posted:",
        KB(*rows),
    )


@router.callback_query(F.data.startswith("gw:newch:"))
async def cb_create_pick_ch(cq: CallbackQuery, state: FSMContext) -> None:
    cid = int(cq.data.split(":", 2)[2])
    ch_title, ch_uname = "", ""
    if cid != 0:
        found = next((c for c in db.list_connected_channels(cq.from_user.id) if c["chat_id"] == cid), None)
        if not found:
            return await cq.answer("Channel not found.", show_alert=True)
        ch_title, ch_uname = found["title"], found.get("username") or ""
    await cq.answer()
    await state.set_state(GWState.create_title)
    await state.set_data({"channel_id": cid or None, "channel_title": ch_title, "channel_username": ch_uname})
    await safe_edit(
        cq,
        f"✦ <b>CREATE GIVEAWAY (Step 2/7)</b>\n{SEP}\n"
        "Send the <b>Giveaway / Contest Title</b>:\n"
        "<i>Example: <code>BEST EDITOR CONTEST</code></i>",
        KB([B("❌ Cancel", "home:main", style="danger")]),
    )


@router.message(StateFilter(GWState.create_title), F.text, ~F.text.startswith("/"))
async def msg_create_title(msg: Message, state: FSMContext) -> None:
    title = msg.text.strip()[:80]
    if len(title) < 2:
        return await msg.answer("❌ Title is too short.")
    await state.update_data(title=title)
    await state.set_state(GWState.create_prize)
    await msg.answer(
        f"✦ <b>Step 3/7 — Prize / Details</b>\n{SEP}\n"
        "Send the prize or short description (or send <code>skip</code>):",
        parse_mode="HTML",
        reply_markup=KB([B("⏭ Skip", "gw:skip_prize", style="primary")], [B("❌ Cancel", "home:main", style="danger")]),
    )


@router.callback_query(StateFilter(GWState.create_prize), F.data == "gw:skip_prize")
async def cb_skip_prize(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.update_data(prize="")
    await _ask_banner(cq, state)


@router.message(StateFilter(GWState.create_prize), F.text, ~F.text.startswith("/"))
async def msg_create_prize(msg: Message, state: FSMContext) -> None:
    txt = msg.text.strip()
    await state.update_data(prize="" if txt.lower() == "skip" else txt[:200])
    await _ask_banner(msg, state)


async def _ask_banner(target: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GWState.create_banner)
    text = (
        f"✦ <b>Step 4/7 — Giveaway Banner Photo</b>\n{SEP}\n"
        "Send a banner <b>photo</b> for candidate cards (or tap Skip):"
    )
    kb = KB([B("⏭ Skip Banner", "gw:skip_banner", style="primary")], [B("❌ Cancel", "home:main", style="danger")])
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.create_banner), F.data == "gw:skip_banner")
async def cb_skip_banner(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.update_data(banner_file_id="")
    await _ask_winners(cq, state)


@router.message(StateFilter(GWState.create_banner), F.photo)
async def msg_create_banner(msg: Message, state: FSMContext) -> None:
    _, plan, _ = db.get_user_effective_plan(msg.from_user.id)
    if not plan.get("allow_custom_banner"):
        await state.update_data(banner_file_id="")
        await msg.answer("ℹ️ Custom banner is a Silver/Pro/VIP perk. Proceeding without banner.")
    else:
        await state.update_data(banner_file_id=msg.photo[-1].file_id)
    await _ask_winners(msg, state)


async def _ask_winners(target: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GWState.create_winners)
    text = (
        f"✦ <b>Step 5/7 — Number of Winners</b>\n{SEP}\n"
        "How many winners should be selected? (Send a number or tap below):"
    )
    kb = KB(
        [B("1", "gw:win:1"), B("2", "gw:win:2"), B("3", "gw:win:3"), B("5", "gw:win:5")],
        [B("❌ Cancel", "home:main", style="danger")],
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.create_winners), F.data.startswith("gw:win:"))
async def cb_create_winners(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    n = int(cq.data.split(":", 2)[2])
    await state.update_data(winner_count=n)
    await _ask_duration(cq, state)


@router.message(StateFilter(GWState.create_winners), F.text, ~F.text.startswith("/"))
async def msg_create_winners(msg: Message, state: FSMContext) -> None:
    try:
        n = int(msg.text.strip())
        if n < 1 or n > 50:
            raise ValueError()
    except Exception:
        return await msg.answer("❌ Send a number between 1 and 50.")
    await state.update_data(winner_count=n)
    await _ask_duration(msg, state)


async def _ask_duration(target: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GWState.create_duration)
    text = (
        f"✦ <b>Step 6/7 — Auto-End Timer</b>\n{SEP}\n"
        "Choose when voting automatically ends, or send duration like <code>6h</code>, <code>2d</code>, <code>1w</code>:"
    )
    kb = KB(
        [B("6 Hours", "gw:dur:6h"), B("12 Hours", "gw:dur:12h"), B("1 Day", "gw:dur:1d")],
        [B("3 Days", "gw:dur:3d"), B("7 Days", "gw:dur:7d"), B("Manual End", "gw:dur:manual", style="primary")],
        [B("❌ Cancel", "home:main", style="danger")],
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.create_duration), F.data.startswith("gw:dur:"))
async def cb_create_dur(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    raw = cq.data.split(":", 2)[2]
    td = parse_duration(raw)
    auto_end = (db.utcnow() + td).isoformat() if td else None
    await state.update_data(auto_end_at=auto_end, extra_force_channels=[])
    await _ask_create_force_join(cq, state)


@router.message(StateFilter(GWState.create_duration), F.text, ~F.text.startswith("/"))
async def msg_create_dur(msg: Message, state: FSMContext) -> None:
    raw = msg.text.strip().lower()
    if raw in ("manual", "none", "skip"):
        await state.update_data(auto_end_at=None, extra_force_channels=[])
        return await _ask_create_force_join(msg, state)
    td = parse_duration(raw)
    if not td:
        return await msg.answer("❌ Invalid duration. Example: <code>30m</code>, <code>6h</code>, <code>2d</code>, or <code>manual</code>.")
    await state.update_data(auto_end_at=(db.utcnow() + td).isoformat(), extra_force_channels=[])
    await _ask_create_force_join(msg, state)


async def _resolve_channel_from_input(bot, msg: Optional[Message] = None, raw_ref=None) -> tuple[Optional[dict], str]:
    """Validate and resolve a Telegram channel where the bot is Admin."""
    chat_ref = raw_ref
    if chat_ref is None and msg is not None:
        if msg.forward_from_chat and msg.forward_from_chat.type in ("channel", "supergroup"):
            chat_ref = msg.forward_from_chat.id
        elif msg.text:
            chat_ref = parse_telegram_channel_ref(msg.text)
    if chat_ref is None:
        return None, "Please forward a channel post or send a valid <code>@username</code>, <code>https://t.me/...</code> link, or <code>-100...</code> ID."

    try:
        chat = await bot.get_chat(chat_ref)
        if getattr(chat, "type", "") not in ("channel", "supergroup"):
            return None, "Only channels or supergroups can be used as Force-Join channels."
        me = await bot.get_me()
        cm = await bot.get_chat_member(chat.id, me.id)
        if cm.status not in ("administrator", "creator"):
            return None, "Bot is not an Admin in that channel. Please add the bot as Admin first so it can verify joins."
    except Exception as e:
        return None, f"Could not access channel: <code>{esc(e)}</code>\nMake sure the bot is Admin there."

    uname = (getattr(chat, "username", "") or "").lstrip("@")
    url = safe_tme_url(f"https://t.me/{uname}" if uname else (getattr(chat, "invite_link", "") or ""), uname)
    if not url:
        try:
            inv = await bot.export_chat_invite_link(chat.id)
            url = safe_tme_url(inv)
        except Exception:
            url = ""
    return {
        "chat_id": int(chat.id),
        "title": str(getattr(chat, "title", None) or uname or "Channel")[:60],
        "username": uname,
        "url": url,
    }, ""


async def _ask_create_force_join(target: Message | CallbackQuery, state: FSMContext, note: str = "") -> None:
    await state.set_state(GWState.create_force_join)
    data = await state.get_data()
    extras: list[dict] = list(data.get("extra_force_channels") or [])
    main_cid = data.get("channel_id")
    main_title = data.get("channel_title") or ""
    uid = target.from_user.id

    lines = [
        f"🔒 <b>{esc(FIXED_FORCE_CHANNEL_TITLE)}</b> (<code>@{esc(FIXED_FORCE_CHANNEL_USERNAME)}</code>) — <i>Fixed</i>"
    ]
    if main_cid:
        lines.append(f"📢 <b>{esc(main_title or 'Main Channel')}</b> — <i>Giveaway Channel</i>")
    for idx, ch in enumerate(extras):
        ref = f"@{esc(ch['username'])}" if ch.get("username") else f"<code>{ch.get('chat_id')}</code>"
        lines.append(f"➕ <b>{esc(ch.get('title') or 'Channel')}</b> ({ref})")

    connected = db.list_connected_channels(uid)
    existing_ids = {int(c["chat_id"]) for c in extras if c.get("chat_id") is not None}
    if main_cid:
        existing_ids.add(int(main_cid))

    rows = []
    for idx, ch in enumerate(extras):
        rows.append([B(f"🗑 Remove {str(ch.get('title') or 'Channel')[:22]}", f"gw:fj_del:{idx}", style="danger")])
    pickable = [
        c for c in connected
        if int(c["chat_id"]) not in existing_ids and not _is_fixed_channel(c)
    ]
    for c in pickable[:6]:
        rows.append([B(f"➕ Add {c['title'][:24]}", f"gw:fj_pick:{c['chat_id']}", style="primary")])

    rows.append([B("✅ Continue → Voting Rule", "gw:fj_next", style="success")])
    rows.append([B("❌ Cancel", "home:main", style="danger")])

    note_block = f"\n{note}\n" if note else ""
    text = (
        f"╔══════════════════════╗\n"
        f"   🔐 <b>FORCE-JOIN CHANNELS</b>\n"
        f"╚══════════════════════╝\n"
        f"<i>Step 7/8 — Add 2, 3, or unlimited extra channels!</i>\n{SEP}\n"
        + "\n".join(lines)
        + f"\n{SEP}"
        + note_block
        + "\n📩 <b>Send</b> any channel <code>@username</code>, <code>https://t.me/...</code> link, or <b>forward a post</b> to add more.\n"
        "<i>(Make sure this bot is Admin in each channel.)</i>"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, KB(*rows))
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=KB(*rows), disable_web_page_preview=True)


@router.callback_query(StateFilter(GWState.create_force_join), F.data.startswith("gw:fj_del:"))
async def cb_create_fj_del(cq: CallbackQuery, state: FSMContext) -> None:
    idx_s = cq.data.split(":", 2)[2]
    data = await state.get_data()
    extras: list[dict] = list(data.get("extra_force_channels") or [])
    if idx_s.isdigit() and 0 <= int(idx_s) < len(extras):
        removed = extras.pop(int(idx_s))
        await state.update_data(extra_force_channels=extras)
        await cq.answer(f"Removed {removed.get('title', 'channel')}")
    else:
        await cq.answer()
    await _ask_create_force_join(cq, state)


@router.callback_query(StateFilter(GWState.create_force_join), F.data.startswith("gw:fj_pick:"))
async def cb_create_fj_pick(cq: CallbackQuery, state: FSMContext) -> None:
    cid = int(cq.data.split(":", 2)[2])
    found = next((c for c in db.list_connected_channels(cq.from_user.id) if int(c["chat_id"]) == cid), None)
    if not found:
        return await cq.answer("Channel not found.", show_alert=True)
    entry, err = await _resolve_channel_from_input(cq.bot, raw_ref=cid)
    if err or not entry:
        return await cq.answer("Bot must be Admin in that channel!", show_alert=True)
    if _is_fixed_channel(entry):
        return await cq.answer("This channel is already fixed in all giveaways!", show_alert=True)
    data = await state.get_data()
    extras: list[dict] = list(data.get("extra_force_channels") or [])
    if any(int(c.get("chat_id") or 0) == int(entry["chat_id"]) for c in extras):
        return await cq.answer("Already added!", show_alert=True)
    extras.append(entry)
    await state.update_data(extra_force_channels=extras)
    await cq.answer(f"✅ Added {entry['title'][:20]}")
    await _ask_create_force_join(cq, state, note=f"✅ Added <b>{esc(entry['title'])}</b>!")


@router.message(StateFilter(GWState.create_force_join), ~F.text | ~F.text.startswith("/"))
async def msg_create_fj_add(msg: Message, state: FSMContext) -> None:
    if msg.text and msg.text.strip().lower() in ("done", "skip", "next"):
        return await _ask_vote_mode(msg, state)
    entry, err = await _resolve_channel_from_input(msg.bot, msg=msg)
    if err or not entry:
        return await _ask_create_force_join(msg, state, note=f"⚠️ {err}")
    if _is_fixed_channel(entry):
        return await _ask_create_force_join(msg, state, note=f"ℹ️ <b>@{esc(FIXED_FORCE_CHANNEL_USERNAME)}</b> is already fixed automatically.")
    data = await state.get_data()
    main_cid = data.get("channel_id")
    extras: list[dict] = list(data.get("extra_force_channels") or [])
    if (main_cid and int(main_cid) == int(entry["chat_id"])) or any(
        int(c.get("chat_id") or 0) == int(entry["chat_id"]) for c in extras
    ):
        return await _ask_create_force_join(msg, state, note=f"ℹ️ <b>{esc(entry['title'])}</b> is already added.")
    extras.append(entry)
    await state.update_data(extra_force_channels=extras)
    await _ask_create_force_join(msg, state, note=f"✅ Added <b>{esc(entry['title'])}</b>! Send another or tap Continue.")


@router.callback_query(StateFilter(GWState.create_force_join), F.data == "gw:fj_next")
async def cb_create_fj_next(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await _ask_vote_mode(cq, state)


async def _ask_vote_mode(target: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GWState.create_vote_mode)
    text = (
        f"✦ <b>Step 8/8 — Voting Rule</b>\n{SEP}\n"
        "• <b>Single Vote:</b> Each user can vote only ONCE in the whole giveaway.\n"
        "• <b>Daily Vote:</b> Each user can vote once per day (UTC)."
    )
    kb = KB(
        [B("🔒 Single Vote (Strict)", "gw:vmode:single", style="success")],
        [B("📅 1 Vote Per Day", "gw:vmode:daily", style="primary")],
        [B("❌ Cancel", "home:main", style="danger")],
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.create_vote_mode), F.data.startswith("gw:vmode:"))
async def cb_create_finish(cq: CallbackQuery, state: FSMContext) -> None:
    vmode = cq.data.split(":", 2)[2]
    data = await state.get_data()
    await state.clear()
    await cq.answer("Giveaway created!")

    req_chs: list[dict] = []
    seen_ids: set[int] = set()
    if data.get("channel_id"):
        uname = (data.get("channel_username") or "").lstrip("@")
        url = safe_tme_url(f"https://t.me/{uname}" if uname else "", uname)
        req_chs.append(
            {
                "chat_id": int(data["channel_id"]),
                "title": data["channel_title"],
                "username": uname,
                "url": url,
            }
        )
        seen_ids.add(int(data["channel_id"]))

    for ch in (data.get("extra_force_channels") or []):
        cid = ch.get("chat_id")
        if _is_fixed_channel(ch):
            continue
        if cid is not None and int(cid) in seen_ids:
            continue
        if cid is not None:
            seen_ids.add(int(cid))
        req_chs.append(ch)

    gw = db.create_giveaway(
        owner_id=cq.from_user.id,
        title=data["title"],
        prize=data.get("prize", ""),
        banner_file_id=data.get("banner_file_id", ""),
        channel_id=data.get("channel_id"),
        channel_title=data.get("channel_title", ""),
        channel_username=data.get("channel_username", ""),
        required_channels=req_chs,
        winner_count=data.get("winner_count", 1),
        allow_self_join=True,
        auto_approve=True,
        vote_mode=vmode,
        auto_end_at=data.get("auto_end_at"),
    )
    await render_gw_panel(cq, gw["id"])


# ==================== My Giveaways & Management Panel ====================

@router.callback_query(F.data.startswith("gw:list:"))
async def cb_gw_list(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cq.answer()
    page = int(cq.data.split(":", 2)[2])
    gws = db.list_user_giveaways(cq.from_user.id)
    if not gws:
        return await safe_edit(
            cq,
            f"◇ <b>MY GIVEAWAYS</b>\n{SEP}\n<i>You haven't created any giveaways yet.</i>",
            KB([B("✦ Create Giveaway", "gw:create", style="success")], [B("⬅️ Menu", "home:main", style="primary")]),
        )
    per = 8
    pages = max(1, (len(gws) + per - 1) // per)
    page = max(0, min(page, pages - 1))
    shown = gws[page * per : (page + 1) * per]
    rows = []
    for g in shown:
        icon = "🟢" if g["status"] == "active" else ("⏸" if g["status"] == "paused" else "🏁")
        cnt = db.count_candidates(g["id"], status="approved")
        rows.append([B(f"{icon} {g['title'][:24]} ({cnt} cand.)", f"gw:view:{g['id']}", style="primary")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(B("⬅️ Prev", f"gw:list:{page - 1}"))
        nav.append(B(f"{page + 1}/{pages}", "noop"))
        if page < pages - 1:
            nav.append(B("Next ➡️", f"gw:list:{page + 1}"))
        rows.append(nav)
    rows.append([B("✦ Create New", "gw:create", style="success"), B("⬅️ Menu", "home:main", style="primary")])
    await safe_edit(
        cq,
        f"◇ <b>MY GIVEAWAYS ({len(gws)})</b>\n{SEP}\n<i>Tap a giveaway to manage candidates, links & winners:</i>",
        KB(*rows),
    )


async def render_gw_panel(target: CallbackQuery | Message, gw_id: int) -> None:
    gw = db.get_giveaway(gw_id)
    if not gw:
        return await safe_edit(target, "❌ Giveaway not found.", KB([B("⬅️ Back", "gw:list:0", style="primary")]))
    cands = db.list_candidates(gw_id, status="approved")
    pending = db.list_candidates(gw_id, status="pending")
    total_v = sum(int(c["votes"]) for c in cands)
    uname = _bot_uname()
    join_link = f"https://t.me/{uname}?start=join_{gw['code']}" if uname else f"/start join_{gw['code']}"
    vote_link = f"https://t.me/{uname}?start=gw_{gw['code']}" if uname else f"/start gw_{gw['code']}"
    end_txt = fmt_dt(db.parse_dt(gw["auto_end_at"])) if gw.get("auto_end_at") else "Manual"
    st_badge = {"active": "🟢 ACTIVE", "paused": "⏸ PAUSED", "ended": "🏁 ENDED"}.get(gw["status"], gw["status"])

    revoked_cnt = db.count_revoked_votes(gw_id)
    auto_ap = bool(gw.get("auto_approve", 0))
    req_chs = _collect_vote_channels(gw)
    banner_status = "Custom / GC Auto ✅" if gw.get("banner_file_id") else "Auto GC Photo on post 🖼"
    text = (
        f"🎁 <b>{esc(gw['title'])}</b> ({st_badge})\n{SEP}\n"
        f"🆔 <b>Code:</b> <code>{gw['code']}</code>\n"
        f"📢 <b>Channel:</b> {esc(gw['channel_title'] or 'Link-Only')}\n"
        f"🔐 <b>Force-Join:</b> {len(req_chs)} channels (incl. @{esc(FIXED_FORCE_CHANNEL_USERNAME)})\n"
        + (f"🎁 <b>Prize:</b> {esc(gw['prize'])}\n" if gw.get("prize") else "")
        + f"🏆 <b>Winners:</b> {gw['winner_count']} | <b>Mode:</b> {gw['vote_mode'].upper()}\n"
        f"⚡ <b>Auto-Approve Entry:</b> {'ON ✅' if auto_ap else 'OFF (Manual)'}\n"
        f"🖼 <b>Banner:</b> {banner_status}\n"
        f"⏳ <b>Auto-End:</b> {end_txt}\n"
        f"👥 <b>Candidates:</b> {len(cands)} | <b>Pending:</b> {len(pending)}\n"
        f"🗳 <b>Valid Votes:</b> <b>{total_v}</b> | <b>Revoked:</b> {revoked_cnt}\n"
        f"🛡 <b>Anti-Fake:</b> Multi Force-Join + Auto-Entry + Human Check\n{SEP}\n"
        f"🔗 <b>Auto-Join Link:</b> <code>{join_link}</code>\n"
        f"🗳 <b>Vote Link:</b> <code>{vote_link}</code>"
    )
    rows = []
    if gw["status"] != "ended":
        rows.append([B("➕ Add Candidate", f"gw:addc:{gw_id}", style="success"), B(f"⏳ Pending ({len(pending)})", f"gw:pend:{gw_id}", style="primary")])
        rows.append([B(f"🔐 Force-Join ({len(req_chs)})", f"gw:fjs:{gw_id}", style="primary"), B(f"⚡ Auto-Approve: {'ON' if auto_ap else 'OFF'}", f"gw:autoap:{gw_id}", style="success" if auto_ap else "danger")])
        pause_btn = (
            B("⏸ Pause", f"gw:pause:{gw_id}", style="primary")
            if gw["status"] == "active"
            else B("▶ Resume", f"gw:resume:{gw_id}", style="success")
        )
        rows.append([B("📊 Live Leaderboard", f"gw:lb:{gw_id}", style="primary"), pause_btn])
        rows.append([B("🏁 End & Announce Winners", f"gw:endask:{gw_id}", style="danger")])
    else:
        rows.append([B("📊 Final Leaderboard", f"gw:lb:{gw_id}", style="primary")])
    rows.append([B(f"👥 Manage Candidates ({len(cands)})", f"gw:cands:{gw_id}", style="primary"), B("📥 Export CSV", f"gw:csv:{gw_id}", style="primary")])
    if gw.get("channel_id"):
        rows.append([B("📣 Post Entry Banner", f"gw:postpromo:{gw_id}", style="success"), B("🔄 Sync GC Photo", f"gw:syncbg:{gw_id}", style="primary")])
        rows.append([B("📢 Post Leaderboard to Channel", f"gw:postlb:{gw_id}", style="primary")])
    rows.append([B("⬅️ My Giveaways", "gw:list:0", style="primary"), B("🏠 Menu", "home:main", style="primary")])
    await safe_edit(target, text, KB(*rows))


# ==================== Manage Force-Join Channels (Per Giveaway) ====================

def _extra_req_channels(gw: dict) -> list[dict]:
    """Return user-removable extra force-join channels (excludes fixed owner channel & main channel)."""
    main_cid = int(gw["channel_id"]) if gw.get("channel_id") else None
    out: list[dict] = []
    for ch in (gw.get("required_channels") or []):
        if _is_fixed_channel(ch):
            continue
        cid = ch.get("chat_id")
        if main_cid is not None and cid is not None and int(cid) == main_cid:
            continue
        out.append(ch)
    return out


async def _render_gw_force_join(target: CallbackQuery | Message, gw: dict, note: str = "") -> None:
    gw_id = int(gw["id"])
    owner_id = int(gw["owner_id"])
    main_cid = int(gw["channel_id"]) if gw.get("channel_id") else None
    extras = _extra_req_channels(gw)

    lines = [
        f"🔒 <b>{esc(FIXED_FORCE_CHANNEL_TITLE)}</b> (<code>@{esc(FIXED_FORCE_CHANNEL_USERNAME)}</code>) — <i>Fixed</i>"
    ]
    if main_cid:
        lines.append(f"📢 <b>{esc(gw.get('channel_title') or 'Giveaway Channel')}</b> — <i>Main</i>")
    for ch in extras:
        ref = f"@{esc(ch['username'])}" if ch.get("username") else f"<code>{ch.get('chat_id')}</code>"
        lines.append(f"➕ <b>{esc(ch.get('title') or 'Channel')}</b> ({ref})")

    rows = []
    for idx, ch in enumerate(extras):
        rows.append([B(f"🗑 Remove {str(ch.get('title') or 'Channel')[:22]}", f"gw:fjed:{gw_id}:{idx}", style="danger")])

    connected = db.list_connected_channels(owner_id)
    used_ids = {int(c["chat_id"]) for c in extras if c.get("chat_id") is not None}
    if main_cid:
        used_ids.add(main_cid)
    for c in [c for c in connected if int(c["chat_id"]) not in used_ids and not _is_fixed_channel(c)][:6]:
        rows.append([B(f"➕ Add {c['title'][:24]}", f"gw:fjep:{gw_id}:{c['chat_id']}", style="primary")])

    rows.append([B("📩 Add by @Username / Forward", f"gw:fjea:{gw_id}", style="success")])
    rows.append([B("⬅️ Giveaway Panel", f"gw:view:{gw_id}", style="primary")])

    note_block = f"\n{note}\n" if note else ""
    text = (
        f"╔══════════════════════╗\n"
        f"   🔐 <b>FORCE-JOIN MANAGER</b>\n"
        f"╚══════════════════════╝\n"
        f"🎁 <b>{esc(gw['title'])}</b>\n{SEP}\n"
        + "\n".join(lines)
        + f"\n{SEP}"
        + note_block
        + "\n<i>Har participant aur voter ko yeh sabhi channels join karne honge. Extra channels ki koi limit nahi hai!</i>"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, KB(*rows))
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=KB(*rows), disable_web_page_preview=True)


def _save_gw_extra_channels(gw: dict, extras: list[dict]) -> dict:
    updated_list: list[dict] = []
    if gw.get("channel_id"):
        uname = (gw.get("channel_username") or "").lstrip("@")
        updated_list.append(
            {
                "chat_id": int(gw["channel_id"]),
                "title": gw.get("channel_title") or "Giveaway Channel",
                "username": uname,
                "url": safe_tme_url(f"https://t.me/{uname}" if uname else "", uname),
            }
        )
    for ch in extras:
        if not _is_fixed_channel(ch):
            updated_list.append(ch)
    db.update_giveaway(gw["id"], required_channels_json=json.dumps(updated_list))
    gw["required_channels"] = updated_list
    return gw


@router.callback_query(F.data.startswith("gw:fjs:"))
async def cb_gw_force_joins(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    await cq.answer()
    await _render_gw_force_join(cq, gw)


@router.callback_query(F.data.startswith("gw:fjed:"))
async def cb_gw_fj_edit_del(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    gw_id, idx = int(parts[2]), int(parts[3])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    extras = _extra_req_channels(gw)
    if 0 <= idx < len(extras):
        removed = extras.pop(idx)
        _save_gw_extra_channels(gw, extras)
        await cq.answer(f"Removed {removed.get('title', 'channel')}")
    else:
        await cq.answer()
    await _render_gw_force_join(cq, gw)


@router.callback_query(F.data.startswith("gw:fjep:"))
async def cb_gw_fj_edit_pick(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    gw_id, cid = int(parts[2]), int(parts[3])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    entry, err = await _resolve_channel_from_input(cq.bot, raw_ref=cid)
    if err or not entry:
        return await cq.answer("Bot must be Admin in that channel!", show_alert=True)
    if _is_fixed_channel(entry):
        return await cq.answer("Already fixed in all giveaways!", show_alert=True)
    extras = _extra_req_channels(gw)
    if not any(int(c.get("chat_id") or 0) == int(entry["chat_id"]) for c in extras):
        extras.append(entry)
        _save_gw_extra_channels(gw, extras)
    await cq.answer(f"✅ Added {entry['title'][:20]}")
    await _render_gw_force_join(cq, gw, note=f"✅ Added <b>{esc(entry['title'])}</b>!")


@router.callback_query(F.data.startswith("gw:fjea:"))
async def cb_gw_fj_edit_ask(cq: CallbackQuery, state: FSMContext) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    await cq.answer()
    await state.set_state(GWState.manage_force_join)
    await state.set_data({"gw_id": gw_id})
    await safe_edit(
        cq,
        f"🔐 <b>ADD FORCE-JOIN CHANNEL</b>\n{SEP}\n"
        f"Gift: <b>{esc(gw['title'])}</b>\n\n"
        "1. Bot ko us channel me <b>Admin</b> banao.\n"
        "2. Channel ka <code>@username</code>, <code>https://t.me/...</code> link, <code>-100...</code> ID bhejo ya koi <b>post forward</b> karo:",
        KB([B("⬅️ Back", f"gw:fjs:{gw_id}", style="primary")]),
    )


@router.message(StateFilter(GWState.manage_force_join), ~F.text | ~F.text.startswith("/"))
async def msg_gw_fj_edit_add(msg: Message, state: FSMContext) -> None:
    data = await state.get_data()
    gw_id = int(data.get("gw_id") or 0)
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != msg.from_user.id and not db.is_admin(msg.from_user.id)):
        await state.clear()
        return
    entry, err = await _resolve_channel_from_input(msg.bot, msg=msg)
    if err or not entry:
        return await msg.answer(f"⚠️ {err}", parse_mode="HTML")
    if _is_fixed_channel(entry):
        await state.clear()
        return await _render_gw_force_join(msg, gw, note=f"ℹ️ <b>@{esc(FIXED_FORCE_CHANNEL_USERNAME)}</b> is already fixed.")
    extras = _extra_req_channels(gw)
    if (gw.get("channel_id") and int(gw["channel_id"]) == int(entry["chat_id"])) or any(
        int(c.get("chat_id") or 0) == int(entry["chat_id"]) for c in extras
    ):
        await state.clear()
        return await _render_gw_force_join(msg, gw, note=f"ℹ️ <b>{esc(entry['title'])}</b> is already in the list.")
    extras.append(entry)
    _save_gw_extra_channels(gw, extras)
    await state.clear()
    await _render_gw_force_join(msg, gw, note=f"✅ Added <b>{esc(entry['title'])}</b>! Add more anytime.")


@router.callback_query(F.data.startswith("gw:autoap:"))
async def cb_gw_auto_approve(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    new_val = 0 if gw.get("auto_approve", 0) else 1
    db.update_giveaway(gw_id, auto_approve=new_val)
    await cq.answer(f"Auto-Approve Entry: {'ON ✅ (instant channel post)' if new_val else 'OFF (manual approval)'}", show_alert=True)
    await render_gw_panel(cq, gw_id)


@router.callback_query(F.data.startswith("gw:syncbg:"))
async def cb_gw_sync_gc_photo(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    if not gw.get("channel_id"):
        return await cq.answer("No channel connected.", show_alert=True)
    db.update_giveaway(gw_id, banner_file_id="")
    await cq.answer("🔄 GC profile photo reset! Agle post par latest photo auto-banner ban jayega.", show_alert=True)
    await render_gw_panel(cq, gw_id)


@router.callback_query(F.data.startswith("gw:postpromo:"))
async def cb_gw_post_promo(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    if not gw.get("channel_id"):
        return await cq.answer("No channel connected.", show_alert=True)
    await cq.answer("⏳ Posting entry banner...")
    try:
        await _send_with_gw_banner(cq.bot, int(gw["channel_id"]), gw, _gw_promo_caption(gw), _gw_promo_kb(gw))
        await cq.message.answer("✅ Stylish giveaway entry banner channel me post ho gaya!")
    except Exception as e:
        await cq.message.answer(f"❌ Failed to post entry banner: <code>{esc(e)}</code>", parse_mode="HTML")


@router.callback_query(F.data.startswith("gw:view:"))
async def cb_gw_view(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cq.answer()
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    await render_gw_panel(cq, gw_id)


@router.callback_query(F.data.startswith("gw:lb:"))
async def cb_gw_lb(cq: CallbackQuery) -> None:
    await cq.answer()
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw:
        return
    cands = db.list_candidates(gw_id, status="approved")
    title = "🏁 FINAL LEADERBOARD" if gw["status"] == "ended" else "📊 LIVE LEADERBOARD"
    rows = [[B("🔄 Refresh", f"gw:lb:{gw_id}", style="success")]]
    if gw["owner_id"] == cq.from_user.id or db.is_admin(cq.from_user.id):
        rows.append([B("⬅️ Giveaway Panel", f"gw:view:{gw_id}", style="primary")])
    else:
        rows.append([B("🏠 Menu", "home:main", style="primary")])
    await safe_edit(cq, _leaderboard_text(gw, cands, title), KB(*rows))


@router.callback_query(F.data.startswith("gw:postlb:"))
async def cb_gw_postlb(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    if not gw.get("channel_id"):
        return await cq.answer("No channel connected.", show_alert=True)
    cands = db.list_candidates(gw_id, status="approved")
    title = "🏁 FINAL LEADERBOARD" if gw["status"] == "ended" else "📊 LIVE LEADERBOARD"
    try:
        await cq.bot.send_message(gw["channel_id"], _leaderboard_text(gw, cands, title), parse_mode="HTML")
        await cq.answer("✅ Leaderboard posted to channel!", show_alert=True)
    except Exception as e:
        await cq.answer(f"❌ Failed: {e}", show_alert=True)


@router.callback_query(F.data.startswith("gw:pause:"))
async def cb_gw_pause(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    db.update_giveaway(gw_id, status="paused")
    await cq.answer("⏸ Voting paused.")
    await render_gw_panel(cq, gw_id)


@router.callback_query(F.data.startswith("gw:resume:"))
async def cb_gw_resume(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    db.update_giveaway(gw_id, status="active")
    await cq.answer("▶ Voting resumed!")
    await render_gw_panel(cq, gw_id)


@router.callback_query(F.data.startswith("gw:csv:"))
async def cb_gw_csv(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    _, plan, _ = db.get_user_effective_plan(cq.from_user.id)
    if not plan.get("allow_csv"):
        return await cq.answer("🔒 CSV Export requires Silver / Pro / VIP Membership!", show_alert=True)
    rows = db.list_votes_for_export(gw_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["vote_id", "candidate", "voter_id", "voter_name", "voter_username", "vote_date", "created_at"])
    for r in rows:
        w.writerow([r["id"], r["candidate_name"], r["voter_id"], r["voter_name"], r["voter_username"], r["vote_date"], r["created_at"]])
    await cq.answer("📥 Sending CSV...")
    await cq.message.answer_document(
        BufferedInputFile(buf.getvalue().encode("utf-8"), filename=f"votes_{gw['code']}.csv"),
        caption=f"📥 <b>Vote Export:</b> {esc(gw['title'])} ({len(rows)} votes)",
        parse_mode="HTML",
    )


# ==================== End Giveaway ====================

@router.callback_query(F.data == "gw:end_list")
async def cb_end_list(cq: CallbackQuery) -> None:
    await cq.answer()
    gws = db.list_user_giveaways(cq.from_user.id, status="open")
    if not gws:
        return await safe_edit(
            cq,
            f"◇ <b>END GIVEAWAY</b>\n{SEP}\n<i>No active giveaways right now.</i>",
            KB([B("✦ Create Giveaway", "gw:create", style="success")], [B("⬅️ Menu", "home:main", style="primary")]),
        )
    rows = [[B(f"🏁 End: {g['title'][:28]}", f"gw:endask:{g['id']}", style="danger")] for g in gws[:15]]
    rows.append([B("⬅️ Menu", "home:main", style="primary")])
    await safe_edit(cq, f"◇ <b>END GIVEAWAY</b>\n{SEP}\n<i>Select a giveaway to end & announce winners:</i>", KB(*rows))


@router.callback_query(F.data.startswith("gw:endask:"))
async def cb_end_ask(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    await cq.answer()
    await safe_edit(
        cq,
        f"🏁 <b>END GIVEAWAY?</b>\n{SEP}\n"
        f"Are you sure you want to end <b>{esc(gw['title'])}</b>?\n"
        "Voting will close immediately and winners will be announced.",
        KB(
            [B("✅ Yes, End & Announce", f"gw:endok:{gw_id}", style="danger")],
            [B("❌ Cancel", f"gw:view:{gw_id}", style="primary")],
        ),
    )


@router.callback_query(F.data.startswith("gw:endok:"))
async def cb_end_ok(cq: CallbackQuery) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    await cq.answer("Ending giveaway...")
    ok, summary = await finalize_giveaway(cq.bot, gw_id)
    await safe_edit(cq, summary if ok else f"ℹ️ {summary}", KB([B("◇ My Giveaways", "gw:list:0", style="primary")]))


# ==================== Candidates (Add / Pending / Delete) ====================

@router.callback_query(F.data.startswith("gw:addc:"))
async def cb_add_cand(cq: CallbackQuery, state: FSMContext) -> None:
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    _, plan, _ = db.get_user_effective_plan(gw["owner_id"])
    if db.count_candidates(gw_id) >= int(plan["max_candidates"]):
        return await cq.answer(f"🔒 Candidate limit ({plan['max_candidates']}) reached! Upgrade Membership.", show_alert=True)
    await cq.answer()
    await state.set_state(GWState.add_cand_name)
    await state.set_data({"gw_id": gw_id})
    await safe_edit(
        cq,
        f"➕ <b>ADD CANDIDATE</b>\n{SEP}\nSend the candidate's <b>Name</b>:",
        KB([B("❌ Cancel", f"gw:view:{gw_id}", style="danger")]),
    )


@router.message(StateFilter(GWState.add_cand_name), F.text, ~F.text.startswith("/"))
async def msg_add_cand_name(msg: Message, state: FSMContext) -> None:
    await state.update_data(cand_name=msg.text.strip()[:60])
    await state.set_state(GWState.add_cand_bio)
    await msg.answer(
        "Send a short <b>Bio / Tagline</b> for the candidate (or tap Skip):",
        parse_mode="HTML",
        reply_markup=KB([B("⏭ Skip", "gw:addc_skipbio", style="primary")]),
    )


@router.callback_query(StateFilter(GWState.add_cand_bio), F.data == "gw:addc_skipbio")
async def cb_addc_skipbio(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.update_data(cand_bio="")
    await state.set_state(GWState.add_cand_photo)
    await safe_edit(cq, "Send a <b>Photo</b> for the candidate (or tap Skip):", KB([B("⏭ Skip & Publish", "gw:addc_skipphoto", style="success")]))


@router.message(StateFilter(GWState.add_cand_bio), F.text, ~F.text.startswith("/"))
async def msg_add_cand_bio(msg: Message, state: FSMContext) -> None:
    await state.update_data(cand_bio=msg.text.strip()[:160])
    await state.set_state(GWState.add_cand_photo)
    await msg.answer(
        "Send a <b>Photo</b> for the candidate (or tap Skip):",
        parse_mode="HTML",
        reply_markup=KB([B("⏭ Skip & Publish", "gw:addc_skipphoto", style="success")]),
    )


async def _finish_add_cand(target: Message | CallbackQuery, state: FSMContext, photo_fid: str = "") -> None:
    data = await state.get_data()
    await state.clear()
    gw_id = data["gw_id"]
    gw = db.get_giveaway(gw_id)
    if not gw:
        return
    cand = db.add_candidate(gw_id, name=data["cand_name"], bio=data.get("cand_bio", ""), photo_file_id=photo_fid, status="approved")
    posted = await publish_candidate_card(target.bot, gw, cand)
    note = "📢 Posted to your channel!" if posted else "ℹ️ Ready for link voting."
    msg_txt = f"✅ Candidate <b>{esc(cand['name'])}</b> added!\n{note}"
    kb = KB([B("➕ Add Another", f"gw:addc:{gw_id}", style="success")], [B("⬅️ Giveaway Panel", f"gw:view:{gw_id}", style="primary")])
    if isinstance(target, CallbackQuery):
        await safe_edit(target, msg_txt, kb)
    else:
        await target.answer(msg_txt, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.add_cand_photo), F.data == "gw:addc_skipphoto")
async def cb_addc_skipphoto(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await _finish_add_cand(cq, state, "")


@router.message(StateFilter(GWState.add_cand_photo), F.photo)
async def msg_addc_photo(msg: Message, state: FSMContext) -> None:
    await _finish_add_cand(msg, state, msg.photo[-1].file_id)


@router.callback_query(F.data.startswith("gw:pend:"))
async def cb_pending_cands(cq: CallbackQuery) -> None:
    try:
        await cq.answer()
    except Exception:
        pass
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return
    pending = db.list_candidates(gw_id, status="pending")
    if not pending:
        return await safe_edit(
            cq,
            f"⏳ <b>PENDING CANDIDATES</b>\n{SEP}\n<i>No pending join requests right now.</i>",
            KB([B("⬅️ Back", f"gw:view:{gw_id}", style="primary")]),
        )
    c = pending[0]
    uname = f"@{esc(c['username'])}" if c.get("username") else "N/A"
    text = (
        f"⏳ <b>PENDING REQUEST ({len(pending)} left)</b>\n{SEP}\n"
        f"👤 <b>Name:</b> {esc(c['name'])}\n"
        f"🔗 <b>Username:</b> {uname}\n"
        f"💬 <b>Bio:</b> {esc(c['bio'] or '—')}"
    )
    kb = KB(
        [B("✅ Approve & Post", f"gw:cap:{gw_id}:{c['id']}", style="success"), B("❌ Reject", f"gw:crj:{gw_id}:{c['id']}", style="danger")],
        [B("⬅️ Back", f"gw:view:{gw_id}", style="primary")],
    )
    await safe_edit(cq, text, kb)


@router.callback_query(F.data.startswith("gw:cap:"))
async def cb_cand_approve(cq: CallbackQuery) -> None:
    _, _, gw_id_s, cand_id_s = cq.data.split(":")
    gw_id, cand_id = int(gw_id_s), int(cand_id_s)
    gw = db.get_giveaway(gw_id)
    cand = db.get_candidate(cand_id)
    if not gw or not cand or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not found.", show_alert=True)
    db.update_candidate(cand_id, status="approved")
    cand["status"] = "approved"
    await publish_candidate_card(cq.bot, gw, cand)
    if cand.get("user_id"):
        try:
            await cq.bot.send_message(
                cand["user_id"],
                f"✅ Your entry in <b>{esc(gw['title'])}</b> has been <b>approved</b>! Good luck! 🎉",
                parse_mode="HTML",
            )
        except Exception:
            pass
    await cq.answer("✅ Approved & posted!")
    cq.data = f"gw:pend:{gw_id}"
    await cb_pending_cands(cq)


@router.callback_query(F.data.startswith("gw:crj:"))
async def cb_cand_reject(cq: CallbackQuery) -> None:
    _, _, gw_id_s, cand_id_s = cq.data.split(":")
    gw_id, cand_id = int(gw_id_s), int(cand_id_s)
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not found.", show_alert=True)
    db.update_candidate(cand_id, status="rejected")
    await cq.answer("❌ Rejected.")
    cq.data = f"gw:pend:{gw_id}"
    await cb_pending_cands(cq)


@router.callback_query(F.data.startswith("gw:cands:"))
async def cb_manage_cands(cq: CallbackQuery) -> None:
    try:
        await cq.answer()
    except Exception:
        pass
    gw_id = int(cq.data.split(":", 2)[2])
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return
    cands = db.list_candidates(gw_id, status="approved")
    rows = [
        [B(f"{c['name'][:22]} · {c['votes']}v", "noop"), B("🗑", f"gw:cdel:{gw_id}:{c['id']}", style="danger")]
        for c in cands[:20]
    ]
    rows.append([B("⬅️ Giveaway Panel", f"gw:view:{gw_id}", style="primary")])
    await safe_edit(cq, f"👥 <b>CANDIDATES ({len(cands)})</b>\n{SEP}\n<i>Tap 🗑 to remove a candidate:</i>", KB(*rows))


@router.callback_query(F.data.startswith("gw:cdel:"))
async def cb_cand_delete(cq: CallbackQuery) -> None:
    _, _, gw_id_s, cand_id_s = cq.data.split(":")
    gw_id, cand_id = int(gw_id_s), int(cand_id_s)
    gw = db.get_giveaway(gw_id)
    if not gw or (gw["owner_id"] != cq.from_user.id and not db.is_admin(cq.from_user.id)):
        return await cq.answer("Not authorized.", show_alert=True)
    db.delete_candidate(cand_id)
    await cq.answer("Candidate removed.")
    cq.data = f"gw:cands:{gw_id}"
    await cb_manage_cands(cq)


# ==================== Deep Links & Live Voting ====================

async def _build_force_join_checklist(
    bot,
    gw: dict,
    joined: list[dict],
    missing: list[dict],
    *,
    verify_callback: str,
    verify_label: str,
    heading: str,
    subtitle: str,
) -> tuple[str, object]:
    total = len(joined) + len(missing)
    done = len(joined)
    bar = progress_bar(done, total, width=10)
    powered = esc(db.get_setting("powered_by", "RVN"))

    lines: list[str] = []
    idx = 1
    for ch in joined:
        tag = " · Official" if _is_fixed_channel(ch) else ""
        lines.append(f"{idx}. ✅ <b>{esc(ch.get('title') or 'Channel')}</b><i>{tag}</i>")
        idx += 1
    rows: list[list] = []
    for ch in missing:
        tag = " · Official" if _is_fixed_channel(ch) else ""
        title = str(ch.get("title") or "Channel")
        lines.append(f"{idx}. 🔒 <b>{esc(title)}</b><i>{tag}</i>")
        url = await _resolve_channel_url(bot, ch)
        if url:
            rows.append([B(f"↗ Join {title[:26]}", url=url, style="primary")])
        idx += 1

    rows.append([B(verify_label, verify_callback, style="success")])
    text = (
        f"╔══════════════════════╗\n"
        f"   {heading}\n"
        f"╚══════════════════════╝\n\n"
        f"🎁 <b>{esc(gw['title'])}</b>\n"
        f"{subtitle}\n\n"
        f"📊 <b>Progress:</b> <code>{bar}</code> <b>{done}/{total}</b>\n"
        f"{SEP}\n"
        + "\n".join(lines)
        + f"\n{SEP}\n"
        f"<i>Sabhi channels join karke niche verify dabao — automatic unlock hoga!</i>\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )
    return text, KB(*rows)


async def _send_entry_join_prompt(
    target: Message | CallbackQuery,
    bot,
    gw: dict,
    joined: list[dict],
    missing: list[dict],
) -> None:
    text, kb = await _build_force_join_checklist(
        bot,
        gw,
        joined,
        missing,
        verify_callback=f"jchk:{gw['id']}",
        verify_label="✨ Verify & Auto-Join Giveaway",
        heading="🔐 <b>JOIN TO ENTER GIVEAWAY</b>",
        subtitle="Giveaway me auto-add hone ke liye sabhi required channels join karo:",
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _auto_enroll_user(target: Message | CallbackQuery, gw: dict, user, verified_count: int) -> None:
    """Automatically add verified user to giveaway via deep-link and offer optional edit."""
    existing = db.find_candidate_by_user(gw["id"], user.id)
    if existing:
        post_url = _post_link_for(existing.get("post_chat_id"), gw.get("channel_username") or "", existing.get("post_message_id"))
        kb_rows = []
        if post_url:
            kb_rows.append([B("👀 View My Vote Card", url=post_url, style="success")])
        kb_rows.append([B("✏️ Edit Name / Photo", f"gw:edite:{gw['id']}:{existing['id']}", style="primary")])
        kb_rows.append([B("🏠 Main Menu", "home:main", style="primary")])
        txt = (
            f"ℹ️ You already joined <b>{esc(gw['title'])}</b>\n"
            f"Status: <b>{existing['status'].upper()}</b>"
        )
        if isinstance(target, CallbackQuery):
            await safe_edit(target, txt, KB(*kb_rows))
        else:
            await target.answer(txt, parse_mode="HTML", reply_markup=KB(*kb_rows))
        return

    auto_ap = bool(gw.get("auto_approve", 1))
    display_name = (getattr(user, "full_name", None) or "Participant").strip()[:60]
    cand = db.add_candidate(
        gw["id"],
        name=display_name,
        user_id=user.id,
        username=getattr(user, "username", None) or "",
        bio="",
        photo_file_id="",
        status="approved" if auto_ap else "pending",
    )
    powered = esc(db.get_setting("powered_by", "RVN"))
    uname = _bot_uname()
    kb_rows = []

    if auto_ap:
        sent = await publish_candidate_card(target.bot, gw, cand)
        entry_no = _cand_entry_no(gw["id"], cand["id"])
        post_url = _post_link_for(gw.get("channel_id"), gw.get("channel_username") or "", sent.message_id if sent else None)
        if post_url:
            kb_rows.append([B("👀 View My Card Live", url=post_url, style="success")])
        if uname:
            from urllib.parse import quote

            share_text = quote(f"Vote for {cand['name']} in {gw['title']}!")
            target_link = quote(f"https://t.me/{uname}?start=vote_{gw['code']}_{cand['id']}", safe="")
            kb_rows.append([B("📤 Share Vote Link", url=f"https://t.me/share/url?url={target_link}&text={share_text}", style="primary")])
        kb_rows.append([B("✏️ Edit Name / Add Photo", f"gw:edite:{gw['id']}:{cand['id']}", style="primary")])
        kb_rows.append([B("🏠 Main Menu", "home:main", style="primary")])

        txt = (
            f"╔══════════════════════╗\n"
            f"   🎉 <b>YOU'RE IN! AUTO-ADDED</b>\n"
            f"╚══════════════════════╝\n\n"
            f"✨ <b>Entry #{entry_no}</b> · <b>{esc(cand['name'])}</b>\n"
            f"🎁 <b>Giveaway:</b> {esc(gw['title'])}\n"
            f"✅ <b>Channels Verified:</b> {verified_count}/{verified_count}\n"
            f"{SEP}\n"
            + ("📢 Aapka voting card channel me <b>LIVE</b> post ho chuka hai!\n" if sent else "✅ Aapki entry automatically approve ho gayi hai!\n")
            + "<i>Share karke votes badhao ya neeche se apna photo/name customize karo.</i>\n"
            f"⚡ <b>POWERED BY {powered}</b>"
        )
        if isinstance(target, CallbackQuery):
            await safe_edit(target, txt, KB(*kb_rows))
        else:
            await target.answer(txt, parse_mode="HTML", reply_markup=KB(*kb_rows))
        try:
            await target.bot.send_message(
                gw["owner_id"],
                f"🆕 <b>Auto-Joined Participant!</b>\n"
                f"🎁 {esc(gw['title'])}\n"
                f"👤 <b>{esc(cand['name'])}</b> ({f'@{esc(user.username)}' if getattr(user, 'username', None) else user.id})\n"
                f"✅ All {verified_count} Force-Join channels verified",
                parse_mode="HTML",
                reply_markup=KB([B("🗑 Remove Entry", f"gw:cdel:{gw['id']}:{cand['id']}", style="danger"), B("◇ Open Panel", f"gw:view:{gw['id']}", style="primary")]),
            )
        except Exception:
            pass
        return

    kb_rows.append([B("✏️ Edit Name / Add Photo", f"gw:edite:{gw['id']}:{cand['id']}", style="primary")])
    kb_rows.append([B("🏠 Main Menu", "home:main", style="primary")])
    txt = (
        f"✅ <b>VERIFIED &amp; SUBMITTED!</b>\n{SEP}\n"
        f"🎁 <b>Giveaway:</b> {esc(gw['title'])}\n"
        f"✅ <b>Channels Verified:</b> {verified_count}/{verified_count}\n"
        "<i>Owner approval ke baad aapka card channel me live hoga.</i>"
    )
    if isinstance(target, CallbackQuery):
        await safe_edit(target, txt, KB(*kb_rows))
    else:
        await target.answer(txt, parse_mode="HTML", reply_markup=KB(*kb_rows))
    try:
        await target.bot.send_message(
            gw["owner_id"],
            f"🔔 <b>New Verified Request</b> for <b>{esc(gw['title'])}</b>\n"
            f"👤 <b>{esc(cand['name'])}</b> ({f'@{esc(user.username)}' if getattr(user, 'username', None) else user.id})",
            parse_mode="HTML",
            reply_markup=KB([B("⏳ Review Pending", f"gw:pend:{gw['id']}", style="success")]),
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("gw:edite:"))
async def cb_edit_own_entry(cq: CallbackQuery, state: FSMContext) -> None:
    parts = cq.data.split(":")
    gw_id, cand_id = int(parts[2]), int(parts[3])
    cand = db.get_candidate(cand_id)
    if not cand or int(cand.get("giveaway_id") or 0) != gw_id:
        return await cq.answer("Entry not found.", show_alert=True)
    if int(cand.get("user_id") or 0) != cq.from_user.id and not db.is_admin(cq.from_user.id):
        return await cq.answer("Only you can edit your own entry.", show_alert=True)
    await cq.answer()
    await state.set_state(GWState.edit_entry_name)
    await state.set_data({"gw_id": gw_id, "cand_id": cand_id})
    await safe_edit(
        cq,
        f"✏️ <b>CUSTOMIZE YOUR ENTRY</b>\n{SEP}\n"
        f"Current Name: <b>{esc(cand['name'])}</b>\n\n"
        "Naya <b>Display Name</b> bhejo, ya <b>Keep Same</b> dabao:",
        KB([B("⏭ Keep Same Name", "gw:edite_skipn", style="primary")], [B("❌ Cancel", "home:main", style="danger")]),
    )


@router.callback_query(StateFilter(GWState.edit_entry_name), F.data == "gw:edite_skipn")
async def cb_edite_skipn(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.set_state(GWState.edit_entry_photo)
    await safe_edit(
        cq,
        "🖼 Apni <b>Photo</b> bhejo voting card par lagane ke liye (ya Skip dabao):",
        KB([B("⏭ Skip Photo", "gw:edite_done", style="success")]),
    )


@router.message(StateFilter(GWState.edit_entry_name), F.text, ~F.text.startswith("/"))
async def msg_edite_name(msg: Message, state: FSMContext) -> None:
    data = await state.get_data()
    cand_id = int(data.get("cand_id") or 0)
    cand = db.get_candidate(cand_id)
    if not cand or (int(cand.get("user_id") or 0) != msg.from_user.id and not db.is_admin(msg.from_user.id)):
        await state.clear()
        return
    new_name = msg.text.strip()[:60]
    if len(new_name) >= 2:
        db.update_candidate(cand_id, name=new_name)
    await state.set_state(GWState.edit_entry_photo)
    await msg.answer(
        "🖼 Apni <b>Photo</b> bhejo voting card par lagane ke liye (ya Done dabao):",
        parse_mode="HTML",
        reply_markup=KB([B("✅ Save & Done", "gw:edite_done", style="success")]),
    )


async def _finalize_entry_edit(target: Message | CallbackQuery, state: FSMContext, photo_fid: str = "") -> None:
    data = await state.get_data()
    await state.clear()
    gw_id, cand_id = int(data.get("gw_id") or 0), int(data.get("cand_id") or 0)
    gw = db.get_giveaway(gw_id)
    cand = db.get_candidate(cand_id)
    if not gw or not cand:
        return
    if photo_fid:
        db.update_candidate(cand_id, photo_file_id=photo_fid)
        cand = db.get_candidate(cand_id) or cand
        if gw.get("channel_id") and cand.get("post_message_id"):
            try:
                await target.bot.delete_message(int(cand["post_chat_id"]), int(cand["post_message_id"]))
            except Exception:
                pass
            await publish_candidate_card(target.bot, gw, cand)
    else:
        await refresh_candidate_card(target.bot, gw, cand, force=True)
    txt = f"✅ <b>Entry Updated!</b>\n👤 <b>{esc(cand['name'])}</b> — live card refresh ho gaya hai!"
    kb = KB([B("🏠 Main Menu", "home:main", style="primary")])
    if isinstance(target, CallbackQuery):
        await safe_edit(target, txt, kb)
    else:
        await target.answer(txt, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.edit_entry_photo), F.data == "gw:edite_done")
async def cb_edite_done(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer("Updated!")
    await _finalize_entry_edit(cq, state, "")


@router.message(StateFilter(GWState.edit_entry_photo), F.photo)
async def msg_edite_photo(msg: Message, state: FSMContext) -> None:
    data = await state.get_data()
    cand_id = int(data.get("cand_id") or 0)
    cand = db.get_candidate(cand_id)
    if not cand or (int(cand.get("user_id") or 0) != msg.from_user.id and not db.is_admin(msg.from_user.id)):
        await state.clear()
        return
    await _finalize_entry_edit(msg, state, msg.photo[-1].file_id)


async def handle_join_deeplink(msg: Message, state: FSMContext, code: str) -> None:
    gw = db.get_giveaway_by_code(code)
    if not gw or gw["status"] != "active":
        return await msg.answer("❌ This giveaway is closed or does not exist.")
    u = msg.from_user
    if not u or u.is_bot:
        return
    existing = db.find_candidate_by_user(gw["id"], u.id)
    if existing:
        post_url = _post_link_for(existing.get("post_chat_id"), gw.get("channel_username") or "", existing.get("post_message_id"))
        kb_rows = []
        if post_url:
            kb_rows.append([B("👀 View My Vote Card", url=post_url, style="success")])
        kb_rows.append([B("✏️ Edit Name / Photo", f"gw:edite:{gw['id']}:{existing['id']}", style="primary")])
        kb_rows.append([B("🏠 Main Menu", "home:main", style="primary")])
        return await msg.answer(
            f"ℹ️ You already entered <b>{esc(gw['title'])}</b> (Status: <b>{existing['status'].upper()}</b>).",
            parse_mode="HTML",
            reply_markup=KB(*kb_rows),
        )
    _, plan, _ = db.get_user_effective_plan(gw["owner_id"])
    if db.count_candidates(gw["id"]) >= int(plan["max_candidates"]):
        return await msg.answer("📭 This giveaway has reached its maximum candidate slots.")

    # Require live membership across fixed + main + all extra force-join channels
    req_chs = _collect_vote_channels(gw)
    if req_chs:
        joined, missing, errors = await verify_membership_detailed(msg.bot, u.id, req_chs, fail_closed=True)
        if errors:
            ch_names = ", ".join(esc(c.get("title") or "Channel") for c in errors[:3])
            return await msg.answer(
                f"⚠️ <b>Verification Error</b>\nBot <b>{ch_names}</b> me Admin nahi hai isliye membership verify nahi ho sakti.",
                parse_mode="HTML",
            )
        if missing:
            return await _send_entry_join_prompt(msg, msg.bot, gw, joined, missing)
        await _auto_enroll_user(msg, gw, u, len(joined))
        return

    await _auto_enroll_user(msg, gw, u, 0)


@router.callback_query(F.data.startswith("jchk:"))
async def cb_join_check_channel(cq: CallbackQuery, state: FSMContext) -> None:
    u = cq.from_user
    if not u or u.is_bot:
        return
    gw_id = int(cq.data.split(":", 2)[1])
    gw = db.get_giveaway(gw_id)
    if not gw or gw["status"] != "active":
        return await cq.answer("❌ Giveaway closed.", show_alert=True)
    req_chs = _collect_vote_channels(gw)
    joined, missing, errors = await verify_membership_detailed(cq.bot, u.id, req_chs, fail_closed=True)
    if errors:
        ch_names = ", ".join(c.get("title") or "Channel" for c in errors[:3])
        return await cq.answer(f"⚠️ Bot {ch_names} me Admin nahi hai!", show_alert=True)
    if missing:
        await cq.answer(f"🔒 {len(missing)} channel(s) abhi baki hain!", show_alert=True)
        return await _send_entry_join_prompt(cq, cq.bot, gw, joined, missing)
    existing = db.find_candidate_by_user(gw["id"], u.id)
    if existing:
        return await cq.answer(f"Already entered ({existing['status'].upper()})!", show_alert=True)
    _, plan, _ = db.get_user_effective_plan(gw["owner_id"])
    if db.count_candidates(gw["id"]) >= int(plan["max_candidates"]):
        return await cq.answer("📭 This giveaway has reached its maximum candidate slots.", show_alert=True)
    await cq.answer("🎉 All channels verified! Adding you...")
    await _auto_enroll_user(cq, gw, u, len(joined))


async def _ask_join_bio(target: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GWState.join_bio)
    text = "💬 Short <b>Bio / Tagline</b> send karo (ya Skip dabao):"
    kb = KB([B("⏭ Skip Bio", "gw:join_skipbio", style="primary")], [B("❌ Cancel", "home:main", style="danger")])
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, kb)
    else:
        await target.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(StateFilter(GWState.join_name), F.data == "gw:join_usename")
async def cb_join_use_tg_name(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.update_data(join_name=(cq.from_user.full_name or "Participant").strip()[:60])
    await _ask_join_bio(cq, state)


@router.message(StateFilter(GWState.join_name), F.text, ~F.text.startswith("/"))
async def msg_join_name(msg: Message, state: FSMContext) -> None:
    await state.update_data(join_name=msg.text.strip()[:60])
    await _ask_join_bio(msg, state)


@router.callback_query(StateFilter(GWState.join_bio), F.data == "gw:join_skipbio")
async def cb_join_skipbio(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer()
    await state.update_data(join_bio="")
    await state.set_state(GWState.join_photo)
    await safe_edit(
        cq,
        "🖼 Apni <b>Photo</b> bhejo, ya niche button dabao — <b>GC / Channel ka profile photo automatic banner ban jayega!</b>",
        KB([B("🖼 Use GC Auto-Banner & Post", "gw:join_skipphoto", style="success")]),
    )


@router.message(StateFilter(GWState.join_bio), F.text, ~F.text.startswith("/"))
async def msg_join_bio(msg: Message, state: FSMContext) -> None:
    t = msg.text.strip()
    await state.update_data(join_bio="" if t.lower() == "skip" else t[:160])
    await state.set_state(GWState.join_photo)
    await msg.answer(
        "🖼 Apni <b>Photo</b> bhejo, ya niche button dabao — <b>GC / Channel ka profile photo automatic banner ban jayega!</b>",
        parse_mode="HTML",
        reply_markup=KB([B("🖼 Use GC Auto-Banner & Post", "gw:join_skipphoto", style="success")]),
    )


async def _finish_join(target: Message | CallbackQuery, state: FSMContext, photo_fid: str = "") -> None:
    data = await state.get_data()
    await state.clear()
    gw = db.get_giveaway(data["gw_id"])
    if not gw or gw["status"] != "active":
        return
    u = target.from_user

    # Re-verify live channel membership right before saving entry
    req_chs = _collect_vote_channels(gw)
    if req_chs:
        joined, missing, errors = await verify_membership_detailed(target.bot, u.id, req_chs, fail_closed=True)
        if errors or missing:
            return await _send_entry_join_prompt(target, target.bot, gw, joined, missing or errors)

    auto_ap = bool(gw.get("auto_approve", 0))
    cand = db.add_candidate(
        gw["id"],
        name=data["join_name"],
        user_id=u.id,
        username=u.username or "",
        bio=data.get("join_bio", ""),
        photo_file_id=photo_fid,
        status="approved" if auto_ap else "pending",
    )

    if auto_ap:
        sent = await publish_candidate_card(target.bot, gw, cand)
        post_url = _post_link_for(gw.get("channel_id"), gw.get("channel_username") or "", sent.message_id if sent else None)
        uname = _bot_uname()
        kb_rows = []
        if post_url:
            kb_rows.append([B("👀 View My Card in Channel", url=post_url, style="success")])
        if uname:
            from urllib.parse import quote

            share_text = quote(f"Vote for {cand['name']} in {gw['title']}!")
            target_link = quote(f"https://t.me/{uname}?start=vote_{gw['code']}_{cand['id']}", safe="")
            kb_rows.append([B("📤 Share Vote Link", url=f"https://t.me/share/url?url={target_link}&text={share_text}", style="primary")])
        kb_rows.append([B("🏠 Main Menu", "home:main", style="primary")])
        txt = (
            f"🎉 <b>ENTRY ADDED LIVE!</b>\n{SEP}\n"
            f"👤 <b>Name:</b> <b>{esc(cand['name'])}</b>\n"
            f"🎁 <b>Giveaway:</b> {esc(gw['title'])}\n"
            + ("📢 Aapka stylish voting card channel me post ho chuka hai! Apne friends ko share karke vote lo 🔥" if sent else "✅ Aapki entry approve ho gayi hai!")
        )
        if isinstance(target, CallbackQuery):
            await safe_edit(target, txt, KB(*kb_rows))
        else:
            await target.answer(txt, parse_mode="HTML", reply_markup=KB(*kb_rows))
        try:
            await target.bot.send_message(
                gw["owner_id"],
                f"🆕 <b>New Entry Added Live!</b>\n"
                f"🎁 {esc(gw['title'])}\n"
                f"👤 <b>{esc(cand['name'])}</b> ({f'@{esc(u.username)}' if u.username else u.id})",
                parse_mode="HTML",
                reply_markup=KB([B("🗑 Remove Entry", f"gw:cdel:{gw['id']}:{cand['id']}", style="danger"), B("◇ Open Panel", f"gw:view:{gw['id']}", style="primary")]),
            )
        except Exception:
            pass
        return

    txt = f"✅ <b>Application Submitted!</b>\nYour entry for <b>{esc(gw['title'])}</b> is awaiting owner approval."
    if isinstance(target, CallbackQuery):
        await safe_edit(target, txt, KB([B("🏠 Main Menu", "home:main", style="primary")]))
    else:
        await target.answer(txt, parse_mode="HTML", reply_markup=KB([B("🏠 Main Menu", "home:main", style="primary")]))
    try:
        await target.bot.send_message(
            gw["owner_id"],
            f"🔔 <b>New Candidate Request</b> for <b>{esc(gw['title'])}</b>\n"
            f"👤 <b>{esc(cand['name'])}</b> ({f'@{esc(u.username)}' if u.username else u.id})",
            parse_mode="HTML",
            reply_markup=KB([B("⏳ Review Pending", f"gw:pend:{gw['id']}", style="success")]),
        )
    except Exception:
        pass


@router.callback_query(StateFilter(GWState.join_photo), F.data == "gw:join_skipphoto")
async def cb_join_skipphoto(cq: CallbackQuery, state: FSMContext) -> None:
    await cq.answer("⏳ Posting your card...")
    await _finish_join(cq, state, "")


@router.message(StateFilter(GWState.join_photo), F.photo)
async def msg_join_photo(msg: Message, state: FSMContext) -> None:
    await _finish_join(msg, state, msg.photo[-1].file_id)


def _collect_vote_channels(gw: dict) -> list[dict]:
    """Always require fixed @RADHEBHAIP1 + giveaway channel + extra required_channels + global force_channels."""
    out: list[dict] = []
    seen_keys: set[str] = set()

    def _add(ch: dict) -> None:
        cid = ch.get("chat_id")
        uname = str(ch.get("username") or "").strip().lstrip("@").lower()
        url_str = str(ch.get("url") or "").strip()
        if not uname and url_str:
            parsed = parse_telegram_channel_ref(url_str)
            if isinstance(parsed, str) and parsed.startswith("@"):
                uname = parsed[1:].lower()
        key = f"id:{int(cid)}" if cid is not None and str(cid).lstrip("-").isdigit() else (f"un:{uname}" if uname else "")
        if not key or key in seen_keys:
            return
        if uname and f"un:{uname}" in seen_keys:
            return
        seen_keys.add(key)
        if uname:
            seen_keys.add(f"un:{uname}")
        item = dict(ch)
        if url_str:
            item["url"] = safe_tme_url(url_str, uname)
        elif uname:
            item["url"] = safe_tme_url("", uname)
        out.append(item)

    # 1. Fixed owner channel (permanently enforced in every giveaway)
    _add(_fixed_force_channel())

    # 2. Giveaway's main channel
    if gw.get("channel_id"):
        uname = (gw.get("channel_username") or "").lstrip("@")
        _add(
            {
                "chat_id": int(gw["channel_id"]),
                "title": gw.get("channel_title") or "Giveaway Channel",
                "username": uname,
                "url": safe_tme_url(f"https://t.me/{uname}" if uname else "", uname),
            }
        )

    # 3. Unlimited extra creator-added force-join channels
    for ch in (gw.get("required_channels") or []):
        _add(ch)

    # 4. Global admin force-join channels
    for ch in (db.get_setting("force_channels", []) or []):
        _add(ch)

    return out


async def _resolve_channel_url(bot, ch: dict) -> str:
    url = str(ch.get("url") or "").strip()
    if url:
        return url
    cid = ch.get("chat_id")
    if cid is None:
        return ""
    icid = int(cid)
    now = time.time()
    cached = _INVITE_CACHE.get(icid)
    if cached and now - cached[0] < 600.0:
        return cached[1]
    resolved = ""
    try:
        chat = await bot.get_chat(icid)
        if getattr(chat, "username", None):
            resolved = f"https://t.me/{chat.username}"
        elif getattr(chat, "invite_link", None):
            resolved = str(chat.invite_link)
        else:
            resolved = await bot.export_chat_invite_link(icid)
    except Exception:
        resolved = ""
    if resolved:
        _INVITE_CACHE[icid] = (now, resolved)
    return resolved


async def _send_human_check(msg: Message, gw: dict, cand: Optional[dict], user_id: int) -> None:
    target = random.choice(_CAPTCHA_CHOICES)
    choices = list(_CAPTCHA_CHOICES)
    random.shuffle(choices)
    cid = int(cand["id"]) if cand else 0
    _CAPTCHAS[int(user_id)] = {
        "ans": target[1],
        "gw_id": int(gw["id"]),
        "cand_id": cid,
        "exp": time.time() + 300.0,
    }
    btns = [B(emoji, f"cfv:{gw['id']}:{cid}:{key}", style="primary") for emoji, key, _lbl in choices]
    await msg.answer(
        f"🛡 <b>ANTI-FAKE HUMAN VERIFICATION</b>\n{SEP}\n"
        f"Fake votes rokne ke liye 1-tap verify karo!\n"
        f"Niche buttons me se <b>{target[2]}</b> par tap karo:",
        parse_mode="HTML",
        reply_markup=KB(*chunk(btns, 2)),
    )


async def _send_join_prompt(
    msg: Message | CallbackQuery,
    bot,
    gw: dict,
    cand_id: int,
    missing: list[dict],
    joined: Optional[list[dict]] = None,
) -> None:
    text, kb = await _build_force_join_checklist(
        bot,
        gw,
        joined or [],
        missing,
        verify_callback=f"vchk:{gw['id']}:{cand_id}",
        verify_label="✨ Verify & Unlock Voting",
        heading="🔐 <b>JOIN TO UNLOCK VOTING</b>",
        subtitle="Vote karne ke liye pehle sabhi required channels join karo:",
    )
    if isinstance(msg, CallbackQuery):
        await safe_edit(msg, text, kb)
    else:
        await msg.answer(text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


async def _send_candidate_dm_card(msg: Message, gw: dict, cand: dict) -> None:
    ended = gw["status"] == "ended"
    cap = _cand_vote_caption(gw, cand, ended=ended)
    kb = _cand_vote_kb(gw, cand, ended=ended)
    if cand.get("photo_file_id"):
        await msg.answer_photo(cand["photo_file_id"], caption=cap, parse_mode="HTML", reply_markup=kb)
    else:
        await msg.answer(cap, parse_mode="HTML", reply_markup=kb)


async def _send_gw_dm_card(msg: Message, gw: dict) -> None:
    cands = db.list_candidates(gw["id"], status="approved")
    ended = gw["status"] == "ended"
    rows = [
        [B(f"{c['name'][:22]} · {c['votes']} Votes", f"vt:{gw['id']}:{c['id']}" if not ended else "noop", style="success" if not ended else "danger")]
        for c in cands[:25]
    ]
    rows.append([B("📊 Leaderboard", f"gw:lb:{gw['id']}", style="primary")])
    await msg.answer(
        _leaderboard_text(gw, cands, "🏁 ENDED GIVEAWAY" if ended else "🗳 VOTE FOR YOUR FAVE"),
        parse_mode="HTML",
        reply_markup=KB(*rows),
    )


async def _notify_burst_if_needed(bot, gw: dict, cand: dict) -> None:
    now = time.time()
    key = (int(gw["id"]), int(cand["id"]))
    hist = [t for t in _BURST_TRACK.get(key, []) if now - t <= 15.0]
    hist.append(now)
    _BURST_TRACK[key] = hist
    if len(hist) >= 10 and now - _BURST_ALERT_RL.get(int(gw["id"]), 0.0) >= 120.0:
        _BURST_ALERT_RL[int(gw["id"])] = now
        try:
            await bot.send_message(
                gw["owner_id"],
                f"⚠️ <b>Anti-Fake Alert</b>\n"
                f"Giveaway <b>{esc(gw['title'])}</b> — candidate <b>{esc(cand['name'])}</b> "
                f"ko 15 sec me <b>{len(hist)}</b> votes aaye.\n"
                "Sab votes verified + channel-checked hain; suspicious activity ho to pause ya CSV check karein.",
                parse_mode="HTML",
                reply_markup=KB([B("◇ Open Giveaway", f"gw:view:{gw['id']}", style="primary")]),
            )
        except Exception:
            pass


async def handle_view_giveaway_deeplink(msg: Message, code: str) -> None:
    gw = db.get_giveaway_by_code(code)
    if not gw:
        return await msg.answer("❌ Giveaway not found.")
    u = msg.from_user
    if not u or u.is_bot:
        return
    if gw["status"] == "active":
        if bool(db.get_setting("require_captcha", True)) and not db.is_user_verified(u.id):
            return await _send_human_check(msg, gw, None, u.id)
        req_chs = _collect_vote_channels(gw)
        if req_chs:
            joined, missing, errors = await verify_membership_detailed(msg.bot, u.id, req_chs, fail_closed=True)
            if errors:
                ch_names = ", ".join(esc(c.get("title") or "Channel") for c in errors[:3])
                return await msg.answer(
                    f"⚠️ <b>Verification Error</b>\nBot <b>{ch_names}</b> me member status check nahi kar paaya. "
                    "Please giveaway owner se bot ko Admin banane ko kahein.",
                    parse_mode="HTML",
                )
            if missing:
                return await _send_join_prompt(msg, msg.bot, gw, 0, missing, joined=joined)
    await _send_gw_dm_card(msg, gw)


async def handle_vote_deeplink(msg: Message, code: str, cand_id: int) -> None:
    gw = db.get_giveaway_by_code(code)
    cand = db.get_candidate(cand_id)
    if not gw or not cand or cand["giveaway_id"] != gw["id"]:
        return await msg.answer("❌ Candidate not found.")
    u = msg.from_user
    if not u or u.is_bot:
        return
    if gw["status"] == "active":
        if bool(db.get_setting("require_captcha", True)) and not db.is_user_verified(u.id):
            return await _send_human_check(msg, gw, cand, u.id)
        req_chs = _collect_vote_channels(gw)
        if req_chs:
            joined, missing, errors = await verify_membership_detailed(msg.bot, u.id, req_chs, fail_closed=True)
            if errors:
                ch_names = ", ".join(esc(c.get("title") or "Channel") for c in errors[:3])
                return await msg.answer(
                    f"⚠️ <b>Verification Error</b>\nBot <b>{ch_names}</b> me member status check nahi kar paaya. "
                    "Please giveaway owner se bot ko Admin banane ko kahein.",
                    parse_mode="HTML",
                )
            if missing:
                return await _send_join_prompt(msg, msg.bot, gw, cand["id"], missing, joined=joined)
    await _send_candidate_dm_card(msg, gw, cand)


@router.callback_query(F.data.startswith("cfv:"))
async def cb_captcha_verify(cq: CallbackQuery) -> None:
    u = cq.from_user
    if not u or u.is_bot:
        return
    parts = cq.data.split(":")
    if len(parts) < 4:
        return await cq.answer("Invalid check.", show_alert=True)
    gw_id, cand_id, picked = int(parts[1]), int(parts[2]), parts[3]
    ch = _CAPTCHAS.get(u.id)
    if not ch or time.time() > float(ch.get("exp") or 0):
        await cq.answer("⏳ Check expired — naya challenge bhej rahe hain.", show_alert=True)
        gw = db.get_giveaway(gw_id)
        cand = db.get_candidate(cand_id) if cand_id else None
        if gw:
            await _send_human_check(cq.message, gw, cand, u.id)
        return
    if picked != ch["ans"]:
        await cq.answer("❌ Galat button! Dubara try karo.", show_alert=True)
        gw = db.get_giveaway(gw_id)
        cand = db.get_candidate(cand_id) if cand_id else None
        if gw:
            await _send_human_check(cq.message, gw, cand, u.id)
        return

    _CAPTCHAS.pop(u.id, None)
    db.upsert_user(u.id, u.full_name, u.username, mark_started=True)
    db.mark_user_verified(u.id)
    await cq.answer("✅ Verified as real human!")
    try:
        await cq.message.delete()
    except Exception:
        pass

    gw = db.get_giveaway(gw_id)
    if not gw:
        return
    req_chs = _collect_vote_channels(gw)
    if req_chs:
        joined, missing, errors = await verify_membership_detailed(cq.bot, u.id, req_chs, fail_closed=True)
        if errors:
            ch_names = ", ".join(esc(c.get("title") or "Channel") for c in errors[:3])
            return await cq.message.answer(
                f"⚠️ <b>Verification Error</b>\nBot <b>{ch_names}</b> me Admin nahi hai isliye membership verify nahi ho sakti.",
                parse_mode="HTML",
            )
        if missing:
            return await _send_join_prompt(cq.message, cq.bot, gw, cand_id, missing, joined=joined)

    if cand_id:
        cand = db.get_candidate(cand_id)
        if cand and cand["giveaway_id"] == gw_id:
            return await _send_candidate_dm_card(cq.message, gw, cand)
    await _send_gw_dm_card(cq.message, gw)


@router.callback_query(F.data.startswith("vchk:"))
async def cb_vote_check_join(cq: CallbackQuery) -> None:
    u = cq.from_user
    if not u or u.is_bot:
        return
    parts = cq.data.split(":")
    gw_id, cand_id = int(parts[1]), int(parts[2])
    gw = db.get_giveaway(gw_id)
    if not gw:
        return await cq.answer("❌ Giveaway not found.", show_alert=True)
    db.upsert_user(u.id, u.full_name, u.username, mark_started=True)
    if bool(db.get_setting("require_captcha", True)) and not db.is_user_verified(u.id):
        await cq.answer("🛡 Pehle 1-tap human check complete karo!")
        cand = db.get_candidate(cand_id) if cand_id else None
        return await _send_human_check(cq.message, gw, cand, u.id)
    req_chs = _collect_vote_channels(gw)
    joined, missing, errors = await verify_membership_detailed(cq.bot, u.id, req_chs, fail_closed=True)
    if errors:
        ch_names = ", ".join(c.get("title") or "Channel" for c in errors[:3])
        return await cq.answer(f"⚠️ Bot {ch_names} me Admin nahi hai — verify nahi ho paaya!", show_alert=True)
    if missing:
        await cq.answer(f"🔒 {len(missing)} channel(s) abhi baki hain!", show_alert=True)
        return await _send_join_prompt(cq, cq.bot, gw, cand_id, missing, joined=joined)

    await cq.answer("✅ All channels verified!")
    try:
        await cq.message.delete()
    except Exception:
        pass
    if cand_id:
        cand = db.get_candidate(cand_id)
        if cand and cand["giveaway_id"] == gw_id:
            return await _send_candidate_dm_card(cq.message, gw, cand)
    await _send_gw_dm_card(cq.message, gw)


@router.callback_query(F.data.startswith("vt:"))
async def cb_cast_vote(cq: CallbackQuery) -> None:
    u = cq.from_user
    if not u or u.is_bot:
        return

    now = time.time()
    if now - _VOTE_RL.get(u.id, 0.0) < 2.0:
        return await cq.answer("⏳ Thoda ruk kar try karo!", show_alert=False)
    _VOTE_RL[u.id] = now

    parts = cq.data.split(":")
    if len(parts) < 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return await cq.answer("❌ Invalid vote button.", show_alert=True)
    gw_id, cand_id = int(parts[1]), int(parts[2])
    gw = db.get_giveaway(gw_id)
    if not gw:
        return await cq.answer("❌ Giveaway not found.", show_alert=True)
    if gw["status"] == "paused":
        return await cq.answer("⏸ Voting is temporarily paused.", show_alert=True)
    if gw["status"] == "ended":
        return await cq.answer("🏁 This giveaway has ended!", show_alert=True)

    is_priv_chat = bool(getattr(getattr(cq.message, "chat", None), "type", "") == "private")
    # Never mark bot_started=True from a channel button click!
    db.upsert_user(u.id, u.full_name, u.username, mark_started=False)
    uname = _bot_uname()

    # 1) Require voter to START the bot in DM first
    if bool(db.get_setting("require_bot_start", True)) and not db.has_started_bot(u.id):
        if uname:
            try:
                return await cq.answer(
                    "⚠️ Vote se pehle bot START karo & verify karo!",
                    url=f"https://t.me/{uname}?start=vote_{gw['code']}_{cand_id}",
                )
            except Exception:
                pass
        return await cq.answer(
            "⚠️ Vote karne ke liye pehle bot ko START karo (/start bhejo DM me)!",
            show_alert=True,
        )

    # 2) Require 1-tap human anti-fake verification
    if bool(db.get_setting("require_captcha", True)) and not db.is_user_verified(u.id):
        if is_priv_chat and cq.message:
            await cq.answer("🛡 Fake vote rokne ke liye pehle 1-tap verify karo!")
            cand_obj = db.get_candidate(cand_id)
            return await _send_human_check(cq.message, gw, cand_obj, u.id)
        if uname:
            try:
                return await cq.answer(
                    "🛡 Fake vote rokne ke liye bot me 1-tap verify karo!",
                    url=f"https://t.me/{uname}?start=vote_{gw['code']}_{cand_id}",
                )
            except Exception:
                pass
        return await cq.answer(
            "🛡 Fake vote rokne ke liye pehle bot DM me verify karo!",
            show_alert=True,
        )

    # 3) Strict live channel join check (fixed @RADHEBHAIP1 + giveaway channel + extra + global)
    req_chs = _collect_vote_channels(gw)
    if req_chs:
        joined, missing, errors = await verify_membership_detailed(cq.bot, u.id, req_chs, fail_closed=True)
        if errors:
            ch_names = ", ".join(m.get("title") or "channel" for m in errors[:3])
            return await cq.answer(
                f"⚠️ Verify nahi ho paaya! Bot ko {ch_names} me Admin banao.",
                show_alert=True,
            )
        if missing:
            ch_names = ", ".join(m.get("title") or "channel" for m in missing[:3])
            if is_priv_chat and cq.message:
                await cq.answer(f"🔒 {len(missing)} channel(s) join karna baki hai!", show_alert=False)
                return await _send_join_prompt(cq.message, cq.bot, gw, cand_id, missing, joined=joined)
            return await cq.answer(
                f"❌ Pehle {ch_names} join karo, fir vote karo!",
                show_alert=True,
            )

    # 4) Atomic unique vote insert (1 vote per user per giveaway/day)
    status, new_votes = db.cast_vote(
        giveaway_id=gw_id,
        candidate_id=cand_id,
        voter_id=u.id,
        voter_name=u.full_name,
        voter_username=u.username or "",
        vote_mode=gw.get("vote_mode", "single"),
    )
    cand = db.get_candidate(cand_id)
    if status == "already_voted":
        msg = (
            "ℹ️ You already voted today! Come back tomorrow."
            if gw.get("vote_mode") == "daily"
            else "ℹ️ You have already voted in this giveaway!"
        )
        return await cq.answer(msg, show_alert=True)
    if status != "ok" or not cand:
        return await cq.answer("❌ Candidate unavailable.", show_alert=True)

    await cq.answer(f"✅ Verified vote counted for {cand['name']}! Total: {new_votes}", show_alert=True)
    await refresh_candidate_card(cq.bot, gw, cand)
    await _notify_burst_if_needed(cq.bot, gw, cand)


@router.chat_member()
async def on_member_update(event: ChatMemberUpdated) -> None:
    """Automatically revoke a user's active giveaway vote if they leave or are kicked, and post channel alert."""
    if not bool(db.get_setting("auto_revoke_on_leave", True)):
        return
    new_m = event.new_chat_member
    if not new_m or not new_m.user or new_m.user.is_bot:
        return
    old_m = getattr(event, "old_chat_member", None)
    old_status = str(getattr(old_m, "status", "") or "").lower()
    status = str(getattr(new_m, "status", "") or "").lower()
    left = status in ("left", "kicked") or (status == "restricted" and not bool(getattr(new_m, "is_member", False)))
    if not left:
        return
    # Skip duplicate leave events when user was already left/kicked
    if old_status in ("left", "kicked"):
        return

    left_ch_uname = str(getattr(event.chat, "username", "") or "").lstrip("@")
    left_ch_title = str(getattr(event.chat, "title", "") or (f"@{left_ch_uname}" if left_ch_uname else "Channel"))
    left_ch_disp = f"{esc(left_ch_title)} (@{esc(left_ch_uname)})" if left_ch_uname else esc(left_ch_title)

    revoked = db.revoke_votes_for_channel_leave(
        event.chat.id,
        new_m.user.id,
        channel_username=left_ch_uname,
    )
    if not revoked:
        return

    u = new_m.user
    u_name = esc(getattr(u, "full_name", "") or "User")
    u_uname = str(getattr(u, "username", "") or "").lstrip("@")
    u_tag = f"@{esc(u_uname)} | " if u_uname else ""
    user_line = f"<a href='tg://user?id={int(u.id)}'>{u_name}</a> ({u_tag}<code>{int(u.id)}</code>)"
    log_in_channel = bool(db.get_setting("leave_alert_in_channel", True))
    notified_owners: set[tuple[int, int]] = set()

    for r in revoked:
        gw = db.get_giveaway(r["gw_id"])
        cand = db.get_candidate(r["candidate_id"])
        if gw and cand:
            await refresh_candidate_card(event.bot, gw, cand, force=True)

        cand_name = esc(r.get("candidate_name") or f"#{r['candidate_id']}")
        cand_uname = str(r.get("candidate_username") or "").lstrip("@")
        cand_disp = f"<b>{cand_name}</b> (@{esc(cand_uname)})" if cand_uname else f"<b>{cand_name}</b>"
        old_v = int(r.get("old_votes") or 0)
        new_v = int(r.get("new_votes") or 0)

        alert_text = (
            f"🚨 <b>Vote Auto-Removed (Member Left)</b>\n{SEP}\n"
            f"👤 <b>Left User:</b> {user_line}\n"
            f"📢 <b>Left Channel:</b> {left_ch_disp}\n"
            f"🎁 <b>Giveaway:</b> <b>{esc(r['gw_title'])}</b>\n"
            f"🏅 <b>Participant:</b> {cand_disp}\n"
            f"📉 <b>Votes Updated:</b> <code>{old_v}</code> → <code>{new_v}</code> (<b>-1</b>)\n"
            f"{SEP}\n"
            f"<i>Channel dubara join karke vote wapas diya ja sakta hai.</i>"
        )

        # Jump button to participant post when public channel username + post_message_id exist
        ch_uname = str(r.get("channel_username") or "").lstrip("@")
        post_mid = r.get("post_message_id")
        kb = None
        if ch_uname and post_mid and ch_uname.replace("_", "").isalnum():
            try:
                url = f"https://t.me/{ch_uname}/{int(post_mid)}"
                kb = KB([B("📊 View Participant Post", url=url, style="primary")])
            except Exception:
                kb = None

        # 1. Post directly in the giveaway channel so everyone sees who left & which participant lost 1 vote
        target_ch = r.get("channel_id")
        if log_in_channel and target_ch:
            try:
                await event.bot.send_message(
                    int(target_ch),
                    alert_text,
                    parse_mode="HTML",
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass

        # 2. Also notify the giveaway owner directly (deduplicated per giveaway+candidate)
        owner_id = int(r.get("owner_id") or 0)
        key = (owner_id, int(r["candidate_id"]))
        if owner_id and owner_id != int(u.id) and key not in notified_owners:
            notified_owners.add(key)
            try:
                await event.bot.send_message(
                    owner_id,
                    alert_text,
                    parse_mode="HTML",
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
            except Exception:
                pass

    # 3. Notify the voter who left
    try:
        titles = ", ".join(esc(r["gw_title"]) for r in revoked[:3])
        cands = ", ".join(esc(r.get("candidate_name") or "") for r in revoked[:3] if r.get("candidate_name"))
        cand_line = f" (<b>{cands}</b>)" if cands else ""
        await event.bot.send_message(
            int(u.id),
            f"⚠️ <b>Vote Removed</b>\n"
            f"Aapne <b>{left_ch_disp}</b> leave kar diya hai, isliye <b>{titles}</b>{cand_line} me aapka vote automatically remove kar diya gaya.\n"
            "Channel dubara join karke aap phir se vote kar sakte hain.",
            parse_mode="HTML",
        )
    except Exception:
        pass


# ==================== Background Auto-End & Expiry Loops ====================

async def auto_end_loop(bot) -> None:
    while True:
        try:
            for gw in db.get_due_giveaways():
                await finalize_giveaway(bot, gw["id"])
        except Exception as e:
            print(f"[auto_end] error: {e}")
        await asyncio.sleep(30)


async def membership_expiry_loop(bot) -> None:
    while True:
        try:
            for u in db.get_expiring_soon_users():
                db.mark_expiry_notified(u["user_id"])
                try:
                    await bot.send_message(
                        u["user_id"],
                        "⏳ <b>Membership Expiring Soon!</b>\n"
                        "Your paid Voting Bot plan expires within 24 hours. Renew anytime from <b>💎 MEMBERSHIP</b>.",
                        parse_mode="HTML",
                        reply_markup=KB([B("💎 Renew Now", "mem:plans", style="success")]),
                    )
                except Exception:
                    pass
            for u in db.get_expired_users():
                db.activate_user_plan(u["user_id"], "free")
                try:
                    await bot.send_message(
                        u["user_id"],
                        "ℹ️ Your paid membership has expired and your account returned to the <b>FREE</b> plan.\n"
                        "All your existing giveaways remain saved.",
                        parse_mode="HTML",
                        reply_markup=KB([B("💎 Upgrade Again", "mem:plans", style="success")]),
                    )
                except Exception:
                    pass
        except Exception as e:
            print(f"[expiry] error: {e}")
        await asyncio.sleep(300)
