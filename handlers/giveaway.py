"""Core Giveaway & Live Channel Voting engine."""
import asyncio
import csv
import io
import time
from typing import Optional

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

import db
from utils import (
    B,
    KB,
    SEP,
    check_force_join,
    chunk,
    esc,
    fmt_dt,
    parse_duration,
    safe_edit,
)

router = Router()

# Debounce map for live channel vote button edits to avoid 429 flood waits
_edit_locks: dict[int, float] = {}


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
    # Add Candidate (by owner)
    add_cand_name = State()
    add_cand_bio = State()
    add_cand_photo = State()
    # Self-join candidate submission
    join_name = State()
    join_bio = State()
    join_photo = State()


def _bot_uname() -> str:
    from handlers.home import get_bot_username

    return get_bot_username()


def _cand_vote_caption(gw: dict, cand: dict, ended: bool = False) -> str:
    uname_part = f" (@{esc(cand['username'])})" if cand.get("username") else ""
    bio_line = f"\n💬 <i>{esc(cand['bio'])}</i>" if cand.get("bio") else ""
    status_line = f"\n🏁 <b>VOTING ENDED</b>" if ended else ""
    prize_line = f"\n🎁 <b>Prize:</b> {esc(gw['prize'])}" if gw.get("prize") else ""
    powered = esc(db.get_setting("powered_by", "RVN"))
    return (
        f"🗳 <b>{esc(gw['title'])}</b>\n{SEP}\n"
        f"👤 <b>Candidate:</b> <b>{esc(cand['name'])}</b>{uname_part}"
        f"{bio_line}{prize_line}{status_line}\n"
        f"📊 <b>Votes:</b> <b>{int(cand['votes'])}</b>\n{SEP}\n"
        f"<i>Tap the button below to cast your vote!</i>\n"
        f"⚡ <b>POWERED BY {powered}</b>"
    )


def _cand_vote_kb(gw: dict, cand: dict, ended: bool = False) -> object:
    votes = int(cand["votes"])
    if ended:
        return KB([B(f"🏁 ENDED · {votes} Votes", "noop", style="danger")])
    uname = _bot_uname()
    if uname:
        from urllib.parse import quote

        share_text = quote(f"Vote for {cand['name']} in {gw['title']}!")
        target_link = quote(f"https://t.me/{uname}?start=vote_{gw['code']}_{cand['id']}", safe="")
        share_url = f"https://t.me/share/url?url={target_link}&text={share_text}"
    else:
        share_url = None
    rows = [[B(f"🗳 Vote ({votes})", f"vt:{gw['id']}:{cand['id']}", style="success")]]
    if share_url:
        rows.append([B("🔗 Share Vote Link", url=share_url, style="primary")])
    return KB(*rows)


async def publish_candidate_card(bot, gw: dict, cand: dict) -> bool:
    """Publish a live voting card for an approved candidate in the connected channel."""
    chat_id = gw.get("channel_id")
    if not chat_id:
        return False
    caption = _cand_vote_caption(gw, cand, ended=(gw["status"] == "ended"))
    kb = _cand_vote_kb(gw, cand, ended=(gw["status"] == "ended"))
    try:
        if cand.get("photo_file_id"):
            sent = await bot.send_photo(chat_id, cand["photo_file_id"], caption=caption, parse_mode="HTML", reply_markup=kb)
        elif gw.get("banner_file_id"):
            sent = await bot.send_photo(chat_id, gw["banner_file_id"], caption=caption, parse_mode="HTML", reply_markup=kb)
        else:
            sent = await bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=kb)
        db.update_candidate(cand["id"], post_chat_id=chat_id, post_message_id=sent.message_id)
        return True
    except Exception as e:
        print(f"[vote] failed to post candidate {cand['id']} to {chat_id}: {e}")
        return False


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
        if cand.get("photo_file_id") or gw.get("banner_file_id"):
            await bot.edit_message_caption(
                chat_id=chat_id,
                message_id=msg_id,
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
        else:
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
                    url=f"https://t.me/{uname}?startchannel=true&admin=post_messages+edit_messages+delete_messages",
                    style="success",
                )
            ],
        )
    rows.append([B("📩 Verify / Add by @Username or Forward", "gw:ch_prompt", style="primary")])
    rows.append([B("✦ Create Giveaway", "gw:create", style="success"), B("⬅️ Menu", "home:main", style="primary")])

    await safe_edit(
        cq,
        f"🔗 <b>CONNECTED CHANNELS</b>\n{SEP}\n{body}\n{SEP}\n"
        "<i>Make sure the bot is Admin in your channel with Post & Edit Messages permission.</i>",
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
    await state.update_data(auto_end_at=auto_end)
    await _ask_vote_mode(cq, state)


@router.message(StateFilter(GWState.create_duration), F.text, ~F.text.startswith("/"))
async def msg_create_dur(msg: Message, state: FSMContext) -> None:
    raw = msg.text.strip().lower()
    if raw in ("manual", "none", "skip"):
        await state.update_data(auto_end_at=None)
        return await _ask_vote_mode(msg, state)
    td = parse_duration(raw)
    if not td:
        return await msg.answer("❌ Invalid duration. Example: <code>30m</code>, <code>6h</code>, <code>2d</code>, or <code>manual</code>.")
    await state.update_data(auto_end_at=(db.utcnow() + td).isoformat())
    await _ask_vote_mode(msg, state)


async def _ask_vote_mode(target: Message | CallbackQuery, state: FSMContext) -> None:
    await state.set_state(GWState.create_vote_mode)
    text = (
        f"✦ <b>Step 7/7 — Voting Rule</b>\n{SEP}\n"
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

    req_chs = []
    if data.get("channel_id"):
        url = f"https://t.me/{data['channel_username']}" if data.get("channel_username") else ""
        if url:
            req_chs.append({"chat_id": data["channel_id"], "title": data["channel_title"], "url": url})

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
        auto_approve=False,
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

    text = (
        f"🎁 <b>{esc(gw['title'])}</b> ({st_badge})\n{SEP}\n"
        f"🆔 <b>Code:</b> <code>{gw['code']}</code>\n"
        f"📢 <b>Channel:</b> {esc(gw['channel_title'] or 'Link-Only')}\n"
        + (f"🎁 <b>Prize:</b> {esc(gw['prize'])}\n" if gw.get("prize") else "")
        + f"🏆 <b>Winners:</b> {gw['winner_count']} | <b>Mode:</b> {gw['vote_mode'].upper()}\n"
        f"⏳ <b>Auto-End:</b> {end_txt}\n"
        f"👥 <b>Candidates:</b> {len(cands)} | <b>Pending:</b> {len(pending)}\n"
        f"🗳 <b>Total Votes:</b> <b>{total_v}</b>\n{SEP}\n"
        f"🔗 <b>Join Link:</b> <code>{join_link}</code>\n"
        f"🗳 <b>Vote Link:</b> <code>{vote_link}</code>"
    )
    rows = []
    if gw["status"] != "ended":
        rows.append([B("➕ Add Candidate", f"gw:addc:{gw_id}", style="success"), B(f"⏳ Pending ({len(pending)})", f"gw:pend:{gw_id}", style="primary")])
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
        rows.append([B("📢 Post Leaderboard to Channel", f"gw:postlb:{gw_id}", style="success")])
    rows.append([B("⬅️ My Giveaways", "gw:list:0", style="primary"), B("🏠 Menu", "home:main", style="primary")])
    await safe_edit(target, text, KB(*rows))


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

async def handle_join_deeplink(msg: Message, state: FSMContext, code: str) -> None:
    gw = db.get_giveaway_by_code(code)
    if not gw or gw["status"] != "active":
        return await msg.answer("❌ This giveaway is closed or does not exist.")
    existing = db.find_candidate_by_user(gw["id"], msg.from_user.id)
    if existing:
        return await msg.answer(f"ℹ️ You already applied to <b>{esc(gw['title'])}</b> (Status: <b>{existing['status'].upper()}</b>).", parse_mode="HTML")
    _, plan, _ = db.get_user_effective_plan(gw["owner_id"])
    if db.count_candidates(gw["id"]) >= int(plan["max_candidates"]):
        return await msg.answer("📭 This giveaway has reached its maximum candidate slots.")
    await state.set_state(GWState.join_name)
    await state.set_data({"gw_id": gw["id"]})
    await msg.answer(
        f"🎀 <b>JOIN GIVEAWAY: {esc(gw['title'])}</b>\n{SEP}\n"
        "Send your <b>Display Name</b> to participate:",
        parse_mode="HTML",
        reply_markup=KB([B("❌ Cancel", "home:main", style="danger")]),
    )


@router.message(StateFilter(GWState.join_name), F.text, ~F.text.startswith("/"))
async def msg_join_name(msg: Message, state: FSMContext) -> None:
    await state.update_data(join_name=msg.text.strip()[:60])
    await state.set_state(GWState.join_bio)
    await msg.answer("Send a short <b>Bio / Tagline</b> (or send <code>skip</code>):", parse_mode="HTML")


@router.message(StateFilter(GWState.join_bio), F.text, ~F.text.startswith("/"))
async def msg_join_bio(msg: Message, state: FSMContext) -> None:
    t = msg.text.strip()
    await state.update_data(join_bio="" if t.lower() == "skip" else t[:160])
    await state.set_state(GWState.join_photo)
    await msg.answer(
        "Send your <b>Photo</b> for the voting card (or tap Skip):",
        parse_mode="HTML",
        reply_markup=KB([B("⏭ Skip & Submit", "gw:join_skipphoto", style="success")]),
    )


async def _finish_join(target: Message | CallbackQuery, state: FSMContext, photo_fid: str = "") -> None:
    data = await state.get_data()
    await state.clear()
    gw = db.get_giveaway(data["gw_id"])
    if not gw or gw["status"] != "active":
        return
    u = target.from_user
    cand = db.add_candidate(
        gw["id"],
        name=data["join_name"],
        user_id=u.id,
        username=u.username or "",
        bio=data.get("join_bio", ""),
        photo_file_id=photo_fid,
        status="pending",
    )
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
    await cq.answer()
    await _finish_join(cq, state, "")


@router.message(StateFilter(GWState.join_photo), F.photo)
async def msg_join_photo(msg: Message, state: FSMContext) -> None:
    await _finish_join(msg, state, msg.photo[-1].file_id)


async def handle_view_giveaway_deeplink(msg: Message, code: str) -> None:
    gw = db.get_giveaway_by_code(code)
    if not gw:
        return await msg.answer("❌ Giveaway not found.")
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


async def handle_vote_deeplink(msg: Message, code: str, cand_id: int) -> None:
    gw = db.get_giveaway_by_code(code)
    cand = db.get_candidate(cand_id)
    if not gw or not cand or cand["giveaway_id"] != gw["id"]:
        return await msg.answer("❌ Candidate not found.")
    ended = gw["status"] == "ended"
    cap = _cand_vote_caption(gw, cand, ended=ended)
    kb = _cand_vote_kb(gw, cand, ended=ended)
    if cand.get("photo_file_id"):
        await msg.answer_photo(cand["photo_file_id"], caption=cap, parse_mode="HTML", reply_markup=kb)
    else:
        await msg.answer(cap, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("vt:"))
async def cb_cast_vote(cq: CallbackQuery) -> None:
    parts = cq.data.split(":")
    gw_id, cand_id = int(parts[1]), int(parts[2])
    gw = db.get_giveaway(gw_id)
    if not gw:
        return await cq.answer("❌ Giveaway not found.", show_alert=True)
    if gw["status"] == "paused":
        return await cq.answer("⏸ Voting is temporarily paused.", show_alert=True)
    if gw["status"] == "ended":
        return await cq.answer("🏁 This giveaway has ended!", show_alert=True)

    # Ensure voter exists in DB for stats
    db.upsert_user(cq.from_user.id, cq.from_user.full_name, cq.from_user.username)

    # Anti-fake force-join check on required channels
    req_chs = gw.get("required_channels") or []
    if req_chs:
        missing = await check_force_join(cq.bot, cq.from_user.id, req_chs)
        if missing:
            ch_names = ", ".join(m.get("title") or "channel" for m in missing[:3])
            return await cq.answer(
                f"❌ Please join {ch_names} first to vote!",
                show_alert=True,
            )

    status, new_votes = db.cast_vote(
        giveaway_id=gw_id,
        candidate_id=cand_id,
        voter_id=cq.from_user.id,
        voter_name=cq.from_user.full_name,
        voter_username=cq.from_user.username or "",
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

    await cq.answer(f"✅ Vote counted for {cand['name']}! Total: {new_votes}", show_alert=True)
    await refresh_candidate_card(cq.bot, gw, cand)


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
