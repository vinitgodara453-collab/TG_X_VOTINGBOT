"""Complete Membership & Subscription system with UPI QR payment and Admin Approval."""
from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message

import db
from config import ADMIN_IDS
from utils import B, KB, SEP, build_upi_url, esc, fmt_dt, fmt_inr, fmt_remaining, generate_qr_png, safe_edit

router = Router()


class MemState(StatesGroup):
    waiting_proof = State()


def _plan_features_text(key: str, p: dict) -> str:
    mgw = "Unlimited" if p["max_giveaways"] >= 9999 else str(p["max_giveaways"])
    mc = "Unlimited" if p["max_candidates"] >= 9999 else str(p["max_candidates"])
    mfc = "Unlimited" if p["max_force_channels"] >= 10 else str(p["max_force_channels"])
    csv_txt = "✅" if p.get("allow_csv") else "❌"
    ban_txt = "✅" if p.get("allow_custom_banner") else "❌"
    price_txt = "Free" if float(p["price"]) <= 0 else fmt_inr(p["price"])
    return (
        f"<b>{p['badge']} — {price_txt}</b>\n"
        f"• Active Giveaways: <b>{mgw}</b>\n"
        f"• Candidates/Giveaway: <b>{mc}</b>\n"
        f"• Force-Join Slots: <b>{mfc}</b>\n"
        f"• Custom Banner: {ban_txt} | CSV Export: {csv_txt}"
    )


@router.callback_query(F.data == "mem:plans")
async def cb_mem_plans(cq: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await cq.answer()
    uid = cq.from_user.id
    cur_key, cur_plan, exp = db.get_user_effective_plan(uid)
    plans = db.get_plans()

    blocks = [_plan_features_text(k, plans[k]) for k in ("free", "silver", "pro", "vip") if k in plans]
    status_line = (
        f"Your Current Plan: <b>{cur_plan['badge']}</b>"
        + (f" ({fmt_remaining(exp)})" if cur_key != "free" else "")
    )
    text = (
        f"💎 <b>MEMBERSHIP PLANS</b>\n{SEP}\n"
        f"{status_line}\n{SEP}\n\n"
        + "\n\n".join(blocks)
        + f"\n{SEP}\n<i>Tap a plan below to pay via UPI & unlock instantly after approval:</i>"
    )
    rows = [
        [B(f"🥈 Silver (7d) · {fmt_inr(plans['silver']['price'])}", "mem:buy:silver", style="primary")],
        [B(f"💎 Pro (30d) · {fmt_inr(plans['pro']['price'])}", "mem:buy:pro", style="success")],
        [B(f"👑 VIP Lifetime · {fmt_inr(plans['vip']['price'])}", "mem:buy:vip", style="success")],
        [B("⬅️ Back to Menu", "home:main", style="primary")],
    ]
    await safe_edit(cq, text, KB(*rows))


@router.callback_query(F.data.startswith("mem:buy:"))
async def cb_mem_buy(cq: CallbackQuery, state: FSMContext) -> None:
    plan_key = cq.data.split(":", 2)[2].lower()
    plans = db.get_plans()
    if plan_key not in plans or plan_key == "free":
        return await cq.answer("Invalid plan.", show_alert=True)
    p = plans[plan_key]
    amount = float(p["price"])
    upi_id = str(db.get_setting("upi_id", "") or "").strip()
    upi_name = str(db.get_setting("upi_name", "VOTING VOTE") or "VOTING VOTE").strip()
    qr_fid = str(db.get_setting("qr_file_id", "") or "").strip()
    support_url = str(db.get_setting("support_url", "https://t.me/telegram") or "https://t.me/telegram")

    await cq.answer()
    if not upi_id and not qr_fid:
        return await safe_edit(
            cq,
            f"💎 <b>{p['badge']} — {fmt_inr(amount)}</b>\n{SEP}\n"
            "UPI payment details are not configured yet.\n"
            "Please contact the bot owner to activate your membership.",
            KB([B("💬 Contact Owner", url=support_url, style="success")], [B("⬅️ Back", "mem:plans", style="primary")]),
        )

    await state.set_state(MemState.waiting_proof)
    await state.set_data({"plan_key": plan_key, "amount": amount, "duration_days": int(p["duration_days"])})

    note = f"RVN {plan_key.upper()} {cq.from_user.id}"
    caption = (
        f"💳 <b>PAY FOR {p['badge']}</b>\n{SEP}\n"
        f"• <b>Plan:</b> {esc(p['name'])}\n"
        f"• <b>Amount:</b> <b>{fmt_inr(amount)}</b>\n"
        + (f"• <b>UPI ID:</b> <code>{esc(upi_id)}</code>\n" if upi_id else "")
        + f"• <b>Note:</b> <code>{esc(note)}</code>\n{SEP}\n"
        "1️⃣ Scan the QR code (or pay to the UPI ID above).\n"
        "2️⃣ Send your <b>12-digit UTR number</b> OR <b>payment screenshot</b> here.\n\n"
        "<i>Admin will verify & activate your plan shortly!</i>"
    )
    kb = KB([B("❌ Cancel", "mem:plans", style="danger")])

    if qr_fid:
        await cq.message.answer_photo(photo=qr_fid, caption=caption, parse_mode="HTML", reply_markup=kb)
        return

    upi_url = build_upi_url(upi_id, upi_name, amount, note)
    qr_png = generate_qr_png(upi_url)
    if qr_png:
        await cq.message.answer_photo(
            photo=BufferedInputFile(qr_png, filename=f"upi_{plan_key}.png"),
            caption=caption,
            parse_mode="HTML",
            reply_markup=kb,
        )
    else:
        await cq.message.answer(caption, parse_mode="HTML", reply_markup=kb)


@router.message(StateFilter(MemState.waiting_proof), F.photo | (F.text & ~F.text.startswith("/")))
async def msg_mem_proof(msg: Message, state: FSMContext) -> None:
    data = await state.get_data()
    plan_key = data.get("plan_key")
    if not plan_key:
        await state.clear()
        return
    amount = float(data.get("amount") or 0)
    duration_days = int(data.get("duration_days") or 30)
    utr = (msg.caption or msg.text or "").strip()[:80]
    screenshot_fid = msg.photo[-1].file_id if msg.photo else ""

    if not utr and not screenshot_fid:
        return await msg.answer("❌ Please send a valid UTR number or a payment screenshot.")

    order = db.create_membership_order(
        user_id=msg.from_user.id,
        plan_key=plan_key,
        duration_days=duration_days,
        amount=amount,
        utr=utr,
        screenshot_file_id=screenshot_fid,
    )
    await state.clear()

    plans = db.get_plans()
    badge = plans.get(plan_key, {}).get("badge", plan_key.upper())
    await msg.answer(
        f"✅ <b>Payment Submitted! (Order #{order['id']})</b>\n{SEP}\n"
        f"• <b>Plan:</b> {badge}\n"
        f"• <b>Amount:</b> {fmt_inr(amount)}\n"
        + (f"• <b>UTR / Ref:</b> <code>{esc(utr)}</code>\n" if utr else "")
        + "\n<i>Our admin has been notified and will activate your membership soon.</i>",
        parse_mode="HTML",
        reply_markup=KB([B("◇ Profile", "home:profile", style="primary"), B("⬅️ Menu", "home:main", style="primary")]),
    )

    # Notify all admins for 1-tap approval
    uname = f"@{esc(msg.from_user.username)}" if msg.from_user.username else "N/A"
    adm_text = (
        f"💎 <b>NEW MEMBERSHIP PAYMENT (#{order['id']})</b>\n{SEP}\n"
        f"• <b>User:</b> <a href='tg://user?id={msg.from_user.id}'>{esc(msg.from_user.full_name)}</a> ({uname})\n"
        f"• <b>User ID:</b> <code>{msg.from_user.id}</code>\n"
        f"• <b>Plan:</b> {badge} ({duration_days}d)\n"
        f"• <b>Amount:</b> <b>{fmt_inr(amount)}</b>\n"
        + (f"• <b>UTR / Note:</b> <code>{esc(utr)}</code>" if utr else "")
    )
    adm_kb = KB(
        [
            B("✅ Approve & Activate", f"adm:ord_ok:{order['id']}", style="success"),
            B("❌ Reject", f"adm:ord_no:{order['id']}", style="danger"),
        ]
    )
    for aid in ADMIN_IDS:
        try:
            if screenshot_fid:
                await msg.bot.send_photo(aid, screenshot_fid, caption=adm_text, parse_mode="HTML", reply_markup=adm_kb)
            else:
                await msg.bot.send_message(aid, adm_text, parse_mode="HTML", reply_markup=adm_kb)
        except Exception:
            pass
