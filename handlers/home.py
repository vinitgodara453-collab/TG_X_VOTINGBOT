import os
from typing import Optional

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

import db
from config import BANNER_PATH
from utils import B, KB, SEP, esc, fmt_dt, fmt_remaining, safe_edit, sc, welcome_caption

router = Router()
_BOT_USERNAME: str = ""


def set_bot_username(username: str) -> None:
    global _BOT_USERNAME
    _BOT_USERNAME = (username or "").lstrip("@")


def get_bot_username() -> str:
    return _BOT_USERNAME


def main_menu_kb(user_id: int) -> object:
    updates_url = str(db.get_setting("updates_url", "https://t.me/telegram") or "https://t.me/telegram")
    uname = get_bot_username()
    connect_btn = (
        B(f"+ {sc('CONNECT')}", "gw:connect", style="primary")
        if not uname
        else B(f"+ {sc('CONNECT')}", url=f"https://t.me/{uname}?startchannel=true&admin=post_messages+edit_messages+delete_messages", style="primary")
    )
    rows = [
        [B(f"✦ {sc('CREATE GIVEAWAY')}", "gw:create", style="success"), connect_btn],
        [B(f"◇ {sc('MY GIVEAWAYS')}", "gw:list:0", style="primary")],
        [B(f"◈ {sc('PROFILE')}", "home:profile", style="primary"), B(f"ⓘ {sc('HELP')}", "home:help", style="primary")],
        [B(f"◇ {sc('END GIVEAWAY')}", "gw:end_list", style="danger"), B(f"✦ {sc('UPDATES')}", url=updates_url, style="primary")],
        [B(f"💎 {sc('MEMBERSHIP')}", "mem:plans", style="success")],
    ]
    if db.is_admin(user_id):
        rows.append([B(f"⚙️ {sc('ADMIN PANEL')}", "adm:home", style="primary")])
    return KB(*rows)


async def send_home(target: Message | CallbackQuery, user_id: int, full_name: str) -> None:
    caption = welcome_caption(user_id, full_name)
    kb = main_menu_kb(user_id)
    banner_fid = str(db.get_setting("banner_file_id", "") or "").strip()

    msg = target.message if isinstance(target, CallbackQuery) else target
    if isinstance(target, CallbackQuery):
        try:
            await target.message.delete()
        except Exception:
            pass

    if banner_fid:
        try:
            await msg.answer_photo(photo=banner_fid, caption=caption, parse_mode="HTML", reply_markup=kb)
            return
        except Exception:
            pass

    if os.path.isfile(BANNER_PATH):
        try:
            await msg.answer_photo(
                photo=FSInputFile(BANNER_PATH),
                caption=caption,
                parse_mode="HTML",
                reply_markup=kb,
            )
            return
        except Exception:
            pass

    await msg.answer(caption, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)


@router.message(Command("start"))
async def cmd_start(msg: Message, command: CommandObject, state: FSMContext) -> None:
    await state.clear()
    u = msg.from_user
    if not u:
        return
    is_priv = bool(getattr(getattr(msg, "chat", None), "type", "") == "private")
    db.upsert_user(u.id, u.full_name, u.username, mark_started=is_priv)
    arg = (command.args or "").strip()

    # Handle deep links for giveaway join / voting
    if arg.startswith("join_"):
        code = arg[5:].strip()
        from handlers.giveaway import handle_join_deeplink

        await handle_join_deeplink(msg, state, code)
        return

    if arg.startswith("gw_"):
        code = arg[3:].strip()
        from handlers.giveaway import handle_view_giveaway_deeplink

        await handle_view_giveaway_deeplink(msg, code)
        return

    if arg.startswith("vote_"):
        parts = arg.split("_")
        if len(parts) >= 3 and parts[2].isdigit():
            from handlers.giveaway import handle_vote_deeplink

            await handle_vote_deeplink(msg, parts[1], int(parts[2]))
            return

    await send_home(msg, u.id, u.full_name)


@router.callback_query(F.data == "home:main")
async def cb_home(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cq.answer()
    u = cq.from_user
    await send_home(cq, u.id, u.full_name)


@router.callback_query(F.data == "verify_global_join")
async def cb_verify_global(cq: CallbackQuery, state: FSMContext) -> None:
    from utils import check_force_join

    channels = db.get_setting("force_channels", []) or []
    missing = await check_force_join(cq.bot, cq.from_user.id, channels)
    if missing:
        return await cq.answer("❌ Please join all required channels first!", show_alert=True)
    await cq.answer("✅ Verified! Welcome!")
    await state.clear()
    await send_home(cq, cq.from_user.id, cq.from_user.full_name)


@router.callback_query(F.data == "home:profile")
async def cb_profile(cq: CallbackQuery) -> None:
    await cq.answer()
    uid = cq.from_user.id
    u = db.get_user(uid) or {}
    pkey, plan, exp = db.get_user_effective_plan(uid)
    active_gw = db.count_active_giveaways(uid)
    all_gw = len(db.list_user_giveaways(uid))
    votes_cast = int(u.get("total_votes_cast") or 0)
    uname = f"@{esc(u['username'])}" if u.get("username") else "N/A"

    exp_line = "♾ Lifetime Access" if pkey == "vip" else (f"{fmt_dt(exp)} ({fmt_remaining(exp)})" if pkey != "free" else "—")
    max_gw = "∞" if plan["max_giveaways"] >= 9999 else str(plan["max_giveaways"])
    max_c = "∞" if plan["max_candidates"] >= 9999 else str(plan["max_candidates"])

    text = (
        f"◇ <b>YOUR PROFILE</b>\n{SEP}\n"
        f"👤 <b>Name:</b> {esc(u.get('name') or cq.from_user.full_name)}\n"
        f"🔗 <b>Username:</b> {uname}\n"
        f"🆔 <b>User ID:</b> <code>{uid}</code>\n"
        f"{SEP}\n"
        f"💎 <b>Plan:</b> <b>{plan['badge']}</b>\n"
        f"⏳ <b>Validity:</b> {exp_line}\n"
        f"📊 <b>Active Giveaways:</b> {active_gw} / {max_gw}\n"
        f"👥 <b>Max Candidates/GW:</b> {max_c}\n"
        f"📥 <b>CSV Export:</b> {'✅ Enabled' if plan.get('allow_csv') else '🔒 Pro/VIP'}\n"
        f"{SEP}\n"
        f"🏆 <b>Total Giveaways Created:</b> {all_gw}\n"
        f"🗳 <b>Total Votes Cast:</b> {votes_cast}"
    )
    kb = KB(
        [B("💎 Upgrade / Renew Membership", "mem:plans", style="success")],
        [B("◇ My Giveaways", "gw:list:0", style="primary"), B("🔗 Connected Channels", "gw:connect", style="primary")],
        [B("⬅️ Back to Menu", "home:main", style="primary")],
    )
    await safe_edit(cq, text, kb)


@router.callback_query(F.data == "home:help")
async def cb_help(cq: CallbackQuery) -> None:
    await cq.answer()
    title = esc(db.get_setting("bot_title", "VOTING VOTE"))
    support_url = str(db.get_setting("support_url", "https://t.me/telegram") or "https://t.me/telegram")
    text = (
        f"ⓘ <b>HOW TO USE {title}</b>\n{SEP}\n"
        "1️⃣ <b>Connect Your Channel</b>\n"
        "Tap <b>+ CONNECT</b> and add the bot as an Admin in your channel (with Post & Edit messages permission).\n\n"
        "2️⃣ <b>Create a Giveaway</b>\n"
        "Tap <b>✦ CREATE GIVEAWAY</b>, enter Title, Prize, Winners count, Auto-End timer, and add <b>unlimited Force-Join channels</b> (2, 3, or more!).\n\n"
        "3️⃣ <b>Bring Candidates (Auto-Join Link)</b>\n"
        "Share your giveaway's <b>Join Link</b> — participants join all required channels, tap <b>Verify &amp; Auto-Join</b>, and get added live automatically!\n\n"
        "4️⃣ <b>Strict Anti-Fake Voting</b>\n"
        "Every voter must:\n"
        "• <b>Join</b> the giveaway channel &amp; all required Force-Join channels\n"
        "• <b>Start</b> this bot in DM &amp; pass a 1-tap human check\n"
        "• <b>Stay joined</b> — leaving any required channel auto-removes their vote!\n\n"
        "5️⃣ <b>End & Announce Winners</b>\n"
        "Tap <b>◇ END GIVEAWAY</b> anytime (or let the auto-timer finish it) to post final winners &amp; leaderboard.\n\n"
        "6️⃣ <b>Membership Plans</b>\n"
        "Upgrade via <b>💎 MEMBERSHIP</b> for more active giveaways, more candidates, custom banners, and CSV voter exports."
    )
    kb = KB(
        [B("💎 View Membership Plans", "mem:plans", style="success")],
        [B("🔗 Connect Channel", "gw:connect", style="primary"), B("💬 Support", url=support_url, style="primary")],
        [B("⬅️ Back to Menu", "home:main", style="primary")],
    )
    await safe_edit(cq, text, kb)


@router.callback_query(F.data == "noop")
async def cb_noop(cq: CallbackQuery) -> None:
    await cq.answer()
