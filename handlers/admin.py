"""Admin Panel: stats, membership payment approvals, manual plan grant, prices, UPI/QR, banner, broadcast."""
import asyncio

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

import db
from utils import B, KB, SEP, esc, fmt_dt, fmt_inr, safe_edit

router = Router()


class AdmState(StatesGroup):
    search_user = State()
    plan_price = State()
    upi_id = State()
    qr_photo = State()
    banner_photo = State()
    broadcast = State()
    add_fjoin = State()
    updates_url = State()
    support_url = State()


def _is_adm(event) -> bool:
    u = getattr(event, "from_user", None)
    return bool(u and db.is_admin(u.id))


async def render_admin_home(target: CallbackQuery | Message) -> None:
    st = db.get_global_stats()
    maint = "🔴 ON" if db.get_setting("maintenance", False) else "🟢 OFF"
    text = (
        f"⚙️ <b>ADMIN PANEL</b>\n{SEP}\n"
        f"• <b>Total Users:</b> {st['total_users']:,} (Verified: <b>{st.get('verified_users', 0):,}</b> | Paid: <b>{st['paid_users']:,}</b>)\n"
        f"• <b>Giveaways:</b> {st['active_gw']} active | {st['ended_gw']} ended\n"
        f"• <b>Valid Votes:</b> {st['total_votes']:,} | <b>Revoked:</b> {st.get('revoked_votes', 0):,}\n"
        f"• <b>Pending Payments:</b> <b>{st['pending_orders']}</b>\n"
        f"• <b>Maintenance Mode:</b> {maint}"
    )
    kb = KB(
        [B(f"💎 Pending Payments ({st['pending_orders']})", "adm:orders", style="success")],
        [B("🛡 Anti-Fake Security", "adm:antifake", style="success"), B("🔐 Global Force Join", "adm:fjoin", style="primary")],
        [B("👥 Manage Members", "adm:users", style="primary"), B("💰 Plan Prices", "adm:prices", style="primary")],
        [B("💳 UPI & QR", "adm:pay", style="primary"), B("🖼 Welcome Banner", "adm:banner", style="primary")],
        [B("🔗 Updates/Support Links", "adm:links", style="primary"), B("📢 Broadcast", "adm:bc", style="primary")],
        [B(f"🔧 Maint: {maint}", "adm:maint", style="danger"), B("⬅️ Main Menu", "home:main", style="primary")],
    )
    await safe_edit(target, text, kb)


@router.message(Command("admin"))
async def cmd_admin(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    await state.clear()
    await render_admin_home(msg)


@router.callback_query(F.data == "adm:home")
async def cb_admin_home(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return await cq.answer("Admins only.", show_alert=True)
    await state.clear()
    await cq.answer()
    await render_admin_home(cq)


@router.callback_query(F.data == "adm:maint")
async def cb_maint(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    cur = bool(db.get_setting("maintenance", False))
    db.set_setting("maintenance", not cur)
    await cq.answer(f"Maintenance {'ENABLED' if not cur else 'DISABLED'}")
    await render_admin_home(cq)


@router.callback_query(F.data == "adm:antifake")
async def cb_adm_antifake(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    try:
        await cq.answer()
    except Exception:
        pass
    req_start = bool(db.get_setting("require_bot_start", True))
    req_cap = bool(db.get_setting("require_captcha", True))
    auto_rev = bool(db.get_setting("auto_revoke_on_leave", True))
    st = db.get_global_stats()
    text = (
        f"🛡 <b>ANTI-FAKE VOTE PROTECTION</b>\n{SEP}\n"
        f"• <b>Channel Join Check:</b> <b>ALWAYS ON (Strict)</b>\n"
        f"• <b>Require Bot /start:</b> {'ON ✅' if req_start else 'OFF'}\n"
        f"• <b>1-Tap Human Check:</b> {'ON ✅' if req_cap else 'OFF'}\n"
        f"• <b>Auto-Revoke on Leave:</b> {'ON ✅' if auto_rev else 'OFF'}\n"
        f"• <b>Verified Voters:</b> {st.get('verified_users', 0):,} | <b>Revoked Votes:</b> {st.get('revoked_votes', 0):,}\n\n"
        "<i>Tip: Bot must be Admin in every giveaway channel so live membership checks &amp; auto-revoke work properly.</i>"
    )
    kb = KB(
        [B(f"🤖 Require Bot /start: {'ON' if req_start else 'OFF'}", "adm:af:require_bot_start", style="success" if req_start else "danger")],
        [B(f"🧩 1-Tap Human Check: {'ON' if req_cap else 'OFF'}", "adm:af:require_captcha", style="success" if req_cap else "danger")],
        [B(f"🚪 Auto-Revoke Leave: {'ON' if auto_rev else 'OFF'}", "adm:af:auto_revoke_on_leave", style="success" if auto_rev else "danger")],
        [B("⬅️ Admin Home", "adm:home", style="primary")],
    )
    await safe_edit(cq, text, kb)


@router.callback_query(F.data.startswith("adm:af:"))
async def cb_adm_af_toggle(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    key = cq.data.split(":", 2)[2]
    if key not in ("require_bot_start", "require_captcha", "auto_revoke_on_leave"):
        return await cq.answer("Invalid option.", show_alert=True)
    cur = bool(db.get_setting(key, True))
    db.set_setting(key, not cur)
    await cq.answer(f"Updated: {'ON' if not cur else 'OFF'}", show_alert=True)
    await cb_adm_antifake(cq)


# ==================== Pending Membership Approvals ====================

@router.callback_query(F.data == "adm:orders")
async def cb_pending_orders(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    try:
        await cq.answer()
    except Exception:
        pass
    orders = db.list_pending_orders()
    if not orders:
        return await safe_edit(
            cq,
            f"💎 <b>PENDING PAYMENTS</b>\n{SEP}\n<i>No pending membership requests.</i>",
            KB([B("⬅️ Admin Home", "adm:home", style="primary")]),
        )
    o = orders[0]
    u = db.get_user(o["user_id"]) or {}
    plans = db.get_plans()
    badge = plans.get(o["plan_key"], {}).get("badge", o["plan_key"].upper())
    text = (
        f"💎 <b>PAYMENT #{o['id']} ({len(orders)} pending)</b>\n{SEP}\n"
        f"• <b>User:</b> {esc(u.get('name') or 'User')} (<code>{o['user_id']}</code>)\n"
        f"• <b>Plan:</b> {badge} ({o['duration_days']}d)\n"
        f"• <b>Amount:</b> <b>{fmt_inr(o['amount'])}</b>\n"
        f"• <b>UTR / Ref:</b> <code>{esc(o['utr'] or 'Screenshot sent')}</code>"
    )
    kb = KB(
        [B("✅ Approve & Activate", f"adm:ord_ok:{o['id']}", style="success"), B("❌ Reject", f"adm:ord_no:{o['id']}", style="danger")],
        [B("⬅️ Admin Home", "adm:home", style="primary")],
    )
    await safe_edit(cq, text, kb)


@router.callback_query(F.data.startswith("adm:ord_ok:"))
async def cb_ord_ok(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    oid = int(cq.data.split(":", 2)[2])
    o = db.review_membership_order(oid, approved=True, admin_id=cq.from_user.id)
    if not o:
        return await cq.answer("Order already processed.", show_alert=True)
    pkey, exp = db.activate_user_plan(o["user_id"], o["plan_key"], o["duration_days"])
    plans = db.get_plans()
    badge = plans.get(pkey, {}).get("badge", pkey.upper())
    await cq.answer("✅ Membership Activated!", show_alert=True)
    try:
        await cq.bot.send_message(
            o["user_id"],
            f"🎉 <b>MEMBERSHIP ACTIVATED!</b>\n{SEP}\n"
            f"• <b>Plan:</b> {badge}\n"
            f"• <b>Valid Until:</b> {'Lifetime ♾' if pkey == 'vip' else fmt_dt(exp)}\n\n"
            "<i>Enjoy all premium voting & giveaway features!</i>",
            parse_mode="HTML",
            reply_markup=KB([B("◇ View Profile", "home:profile", style="success")]),
        )
    except Exception:
        pass
    await cb_pending_orders(cq)


@router.callback_query(F.data.startswith("adm:ord_no:"))
async def cb_ord_no(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    oid = int(cq.data.split(":", 2)[2])
    o = db.review_membership_order(oid, approved=False, admin_id=cq.from_user.id)
    if not o:
        return await cq.answer("Order already processed.", show_alert=True)
    await cq.answer("❌ Order rejected.")
    try:
        await cq.bot.send_message(
            o["user_id"],
            f"❌ Your membership payment request <b>#{oid}</b> could not be verified.\nPlease contact support if you believe this is a mistake.",
            parse_mode="HTML",
        )
    except Exception:
        pass
    await cb_pending_orders(cq)


# ==================== Manage Members ====================

@router.callback_query(F.data == "adm:users")
async def cb_adm_users(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.search_user)
    await safe_edit(
        cq,
        f"👥 <b>MANAGE MEMBERS</b>\n{SEP}\nSend a <b>User ID</b>, <code>@username</code>, or Name to search:",
        KB([B("⬅️ Admin Home", "adm:home", style="primary")]),
    )


@router.message(StateFilter(AdmState.search_user), F.text, ~F.text.startswith("/"))
async def msg_adm_search_user(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    await state.clear()
    found = db.search_users(msg.text.strip())
    if not found:
        return await msg.answer("❌ No users found.", reply_markup=KB([B("⬅️ Admin Home", "adm:home", style="primary")]))
    rows = [[B(f"{u['name'][:18]} · {u['plan'].upper()} ({u['user_id']})", f"adm:u:{u['user_id']}", style="primary")] for u in found[:10]]
    rows.append([B("⬅️ Admin Home", "adm:home", style="primary")])
    await msg.answer(f"Found <b>{len(found)}</b> user(s):", parse_mode="HTML", reply_markup=KB(*rows))


async def _render_user_adm(target: CallbackQuery | Message, uid: int) -> None:
    u = db.get_user(uid)
    if not u:
        return await safe_edit(target, "❌ User not found.")
    pkey, plan, exp = db.get_user_effective_plan(uid)
    ban_txt = "🚫 BANNED" if u.get("is_banned") else "✅ Active"
    text = (
        f"👤 <b>USER #{uid}</b>\n{SEP}\n"
        f"• <b>Name:</b> {esc(u['name'])}\n"
        f"• <b>Username:</b> @{esc(u['username'] or 'N/A')}\n"
        f"• <b>Plan:</b> {plan['badge']}\n"
        f"• <b>Expires:</b> {fmt_dt(exp) if pkey != 'free' else '—'}\n"
        f"• <b>Status:</b> {ban_txt}"
    )
    ban_btn = B("🔓 Unban", f"adm:uban:{uid}:0", style="success") if u.get("is_banned") else B("🚫 Ban", f"adm:uban:{uid}:1", style="danger")
    kb = KB(
        [B("🥈 Set Silver (7d)", f"adm:setp:{uid}:silver"), B("💎 Set Pro (30d)", f"adm:setp:{uid}:pro")],
        [B("👑 Set VIP Lifetime", f"adm:setp:{uid}:vip", style="success"), B("🆓 Reset Free", f"adm:setp:{uid}:free")],
        [ban_btn, B("⬅️ Admin Home", "adm:home", style="primary")],
    )
    await safe_edit(target, text, kb)


@router.callback_query(F.data.startswith("adm:u:"))
async def cb_adm_u(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await _render_user_adm(cq, int(cq.data.split(":", 2)[2]))


@router.callback_query(F.data.startswith("adm:setp:"))
async def cb_adm_setp(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    _, _, uid_s, pkey = cq.data.split(":")
    uid = int(uid_s)
    db.activate_user_plan(uid, pkey)
    await cq.answer(f"✅ Updated to {pkey.upper()}!")
    await _render_user_adm(cq, uid)


@router.callback_query(F.data.startswith("adm:uban:"))
async def cb_adm_uban(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    _, _, uid_s, flag_s = cq.data.split(":")
    uid = int(uid_s)
    db.set_user_banned(uid, flag_s == "1")
    await cq.answer("Status updated.")
    await _render_user_adm(cq, uid)


# ==================== Plan Prices ====================

@router.callback_query(F.data == "adm:prices")
async def cb_adm_prices(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await state.clear()
    await cq.answer()
    plans = db.get_plans()
    rows = [
        [B(f"✏️ {plans[k]['badge']} — {fmt_inr(plans[k]['price'])}", f"adm:pedit:{k}", style="primary")]
        for k in ("silver", "pro", "vip")
    ]
    rows.append([B("⬅️ Admin Home", "adm:home", style="primary")])
    await safe_edit(cq, f"💰 <b>MEMBERSHIP PLAN PRICES</b>\n{SEP}\n<i>Tap a plan to change its ₹ price:</i>", KB(*rows))


@router.callback_query(F.data.startswith("adm:pedit:"))
async def cb_adm_pedit(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    k = cq.data.split(":", 2)[2]
    await cq.answer()
    await state.set_state(AdmState.plan_price)
    await state.set_data({"plan_key": k})
    await safe_edit(cq, f"Send new ₹ price for <b>{k.upper()}</b> plan:", KB([B("❌ Cancel", "adm:prices", style="danger")]))


@router.message(StateFilter(AdmState.plan_price), F.text, ~F.text.startswith("/"))
async def msg_adm_price_save(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    data = await state.get_data()
    k = data.get("plan_key")
    try:
        val = round(float(msg.text.replace("₹", "").strip()), 2)
        if val < 0:
            raise ValueError()
    except Exception:
        return await msg.answer("❌ Send a valid positive number.")
    plans = db.get_plans()
    plans[k]["price"] = val
    db.set_setting("plans", plans)
    await state.clear()
    await msg.answer(f"✅ <b>{k.upper()}</b> price updated to <b>{fmt_inr(val)}</b>.", parse_mode="HTML", reply_markup=KB([B("💰 Plan Prices", "adm:prices", style="primary")]))


# ==================== UPI & QR ====================

@router.callback_query(F.data == "adm:pay")
async def cb_adm_pay(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await state.clear()
    try:
        await cq.answer()
    except Exception:
        pass
    upi = str(db.get_setting("upi_id", "") or "")
    qr = "✅ Uploaded" if db.get_setting("qr_file_id", "") else "Auto-generated from UPI ID"
    text = (
        f"💳 <b>UPI & QR SETTINGS</b>\n{SEP}\n"
        f"• <b>UPI ID:</b> <code>{esc(upi or 'NOT SET')}</code>\n"
        f"• <b>QR Code:</b> {qr}"
    )
    kb = KB(
        [B("✏️ Set UPI ID", "adm:set_upi", style="primary"), B("🖼 Upload Custom QR", "adm:set_qr", style="primary")],
        [B("⬅️ Admin Home", "adm:home", style="primary")],
    )
    await safe_edit(cq, text, kb)


@router.callback_query(F.data == "adm:set_upi")
async def cb_set_upi(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.upi_id)
    await safe_edit(cq, "Send your <b>UPI ID</b> (example: <code>name@fam</code>):", KB([B("❌ Cancel", "adm:pay", style="danger")]))


@router.message(StateFilter(AdmState.upi_id), F.text, ~F.text.startswith("/"))
async def msg_set_upi(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    upi = msg.text.strip()
    if "@" not in upi:
        return await msg.answer("❌ Invalid UPI ID format.")
    db.set_setting("upi_id", upi)
    await state.clear()
    await msg.answer(f"✅ UPI ID saved: <code>{esc(upi)}</code>", parse_mode="HTML", reply_markup=KB([B("💳 UPI Settings", "adm:pay", style="primary")]))


@router.callback_query(F.data == "adm:set_qr")
async def cb_set_qr(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.qr_photo)
    await safe_edit(cq, "Send your payment <b>QR code image</b> (or tap Clear to use auto-generated QR):", KB([B("🗑 Clear Custom QR", "adm:clr_qr", style="danger")], [B("❌ Cancel", "adm:pay", style="primary")]))


@router.callback_query(F.data == "adm:clr_qr")
async def cb_clr_qr(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    db.set_setting("qr_file_id", "")
    await state.clear()
    await cq.answer("Custom QR cleared.")
    await cb_adm_pay(cq, state)


@router.message(StateFilter(AdmState.qr_photo), F.photo)
async def msg_set_qr(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    db.set_setting("qr_file_id", msg.photo[-1].file_id)
    await state.clear()
    await msg.answer("✅ Custom QR code saved!", reply_markup=KB([B("💳 UPI Settings", "adm:pay", style="primary")]))


# ==================== Welcome Banner ====================

@router.callback_query(F.data == "adm:banner")
async def cb_adm_banner(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.banner_photo)
    await safe_edit(
        cq,
        f"🖼 <b>WELCOME BANNER</b>\n{SEP}\nSend a <b>photo</b> to display on top of the /start welcome menu:",
        KB([B("🗑 Clear Banner", "adm:clr_banner", style="danger")], [B("❌ Cancel", "adm:home", style="primary")]),
    )


@router.callback_query(F.data == "adm:clr_banner")
async def cb_clr_banner(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    db.set_setting("banner_file_id", "")
    await state.clear()
    await cq.answer("Banner cleared.")
    await render_admin_home(cq)


@router.message(StateFilter(AdmState.banner_photo), F.photo)
async def msg_banner_save(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    db.set_setting("banner_file_id", msg.photo[-1].file_id)
    await state.clear()
    await msg.answer("✅ Welcome banner updated!", reply_markup=KB([B("⚙️ Admin Home", "adm:home", style="primary")]))


# ==================== Global Force Join ====================

@router.callback_query(F.data == "adm:fjoin")
async def cb_adm_fjoin(cq: CallbackQuery, state: FSMContext | None = None) -> None:
    if not _is_adm(cq):
        return
    if state is not None:
        await state.clear()
    try:
        await cq.answer()
    except Exception:
        pass
    chs = db.get_setting("force_channels", []) or []
    lines = [f"• <b>{esc(c.get('title'))}</b> (<code>{c.get('chat_id')}</code>)" for c in chs]
    rows = [[B(f"🗑 {c.get('title', 'Ch')[:20]}", f"adm:fjdel:{idx}", style="danger")] for idx, c in enumerate(chs)]
    rows.append([B("➕ Add Force-Join Channel", "adm:fjadd", style="success")])
    rows.append([B("⬅️ Admin Home", "adm:home", style="primary")])
    await safe_edit(cq, f"🔐 <b>GLOBAL FORCE JOIN</b>\n{SEP}\n" + ("\n".join(lines) or "<i>None set.</i>"), KB(*rows))


@router.callback_query(F.data == "adm:fjadd")
async def cb_fj_add(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.add_fjoin)
    await safe_edit(cq, "Forward a post from the channel (or send <code>@username</code>). Bot must be Admin there.", KB([B("❌ Cancel", "adm:fjoin", style="danger")]))


@router.message(StateFilter(AdmState.add_fjoin))
async def msg_fj_add(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    ref = msg.forward_from_chat.id if msg.forward_from_chat else (msg.text.strip() if msg.text else None)
    if not ref:
        return await msg.answer("❌ Forward a channel post or send @username.")
    try:
        chat = await msg.bot.get_chat(ref)
    except Exception as e:
        return await msg.answer(f"❌ Error: <code>{esc(e)}</code>")
    url = f"https://t.me/{chat.username}" if chat.username else ""
    chs = db.get_setting("force_channels", []) or []
    chs.append({"chat_id": chat.id, "title": chat.title or "Channel", "url": url})
    db.set_setting("force_channels", chs)
    await state.clear()
    await msg.answer(f"✅ Added <b>{esc(chat.title)}</b> to global Force Join!", parse_mode="HTML", reply_markup=KB([B("🔐 Force Join", "adm:fjoin", style="primary")]))


@router.callback_query(F.data.startswith("adm:fjdel:"))
async def cb_fj_del(cq: CallbackQuery) -> None:
    if not _is_adm(cq):
        return
    idx = int(cq.data.split(":", 2)[2])
    chs = db.get_setting("force_channels", []) or []
    if 0 <= idx < len(chs):
        chs.pop(idx)
        db.set_setting("force_channels", chs)
    await cq.answer("Removed.")
    await cb_adm_fjoin(cq, None)


# ==================== Broadcast ====================

@router.callback_query(F.data == "adm:bc")
async def cb_adm_bc(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.broadcast)
    await safe_edit(cq, f"📢 <b>BROADCAST</b>\n{SEP}\nSend the text or photo message to broadcast to all users:", KB([B("❌ Cancel", "adm:home", style="danger")]))


@router.message(StateFilter(AdmState.broadcast))
async def msg_adm_bc(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    await state.clear()
    uids = db.get_all_user_ids()
    sent, fail = 0, 0
    status_msg = await msg.answer(f"📤 Broadcasting to {len(uids)} users...")
    for uid in uids:
        try:
            await msg.copy_to(uid)
            sent += 1
        except Exception:
            fail += 1
        await asyncio.sleep(0.04)
    await status_msg.edit_text(f"✅ Broadcast complete!\n• Sent: <b>{sent}</b>\n• Failed: <b>{fail}</b>", parse_mode="HTML")


# ==================== Links ====================

@router.callback_query(F.data == "adm:links")
async def cb_adm_links(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await state.clear()
    await cq.answer()
    u_url = esc(db.get_setting("updates_url", ""))
    s_url = esc(db.get_setting("support_url", ""))
    await safe_edit(
        cq,
        f"🔗 <b>BOT LINKS</b>\n{SEP}\n• <b>Updates URL:</b> <code>{u_url}</code>\n• <b>Support URL:</b> <code>{s_url}</code>",
        KB(
            [B("✏️ Updates URL", "adm:set_upd", style="primary"), B("✏️ Support URL", "adm:set_sup", style="primary")],
            [B("⬅️ Admin Home", "adm:home", style="primary")],
        ),
    )


@router.callback_query(F.data == "adm:set_upd")
async def cb_set_upd(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.updates_url)
    await safe_edit(cq, "Send full Updates Channel URL (<code>https://t.me/...</code>):", KB([B("❌ Cancel", "adm:links", style="danger")]))


@router.message(StateFilter(AdmState.updates_url), F.text)
async def msg_set_upd(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    url = msg.text.strip()
    if not url.startswith("https://"):
        return await msg.answer("❌ URL must start with https://")
    db.set_setting("updates_url", url)
    await state.clear()
    await msg.answer("✅ Updates URL updated!", reply_markup=KB([B("🔗 Links", "adm:links", style="primary")]))


@router.callback_query(F.data == "adm:set_sup")
async def cb_set_sup(cq: CallbackQuery, state: FSMContext) -> None:
    if not _is_adm(cq):
        return
    await cq.answer()
    await state.set_state(AdmState.support_url)
    await safe_edit(cq, "Send full Support URL (<code>https://t.me/...</code>):", KB([B("❌ Cancel", "adm:links", style="danger")]))


@router.message(StateFilter(AdmState.support_url), F.text)
async def msg_set_sup(msg: Message, state: FSMContext) -> None:
    if not _is_adm(msg):
        return
    url = msg.text.strip()
    if not url.startswith("https://"):
        return await msg.answer("❌ URL must start with https://")
    db.set_setting("support_url", url)
    await state.clear()
    await msg.answer("✅ Support URL updated!", reply_markup=KB([B("🔗 Links", "adm:links", style="primary")]))
