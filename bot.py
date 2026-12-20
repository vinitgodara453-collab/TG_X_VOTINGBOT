import asyncio
import logging

from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Message

import db
from config import ADMIN_IDS, BOT_TOKEN, BOT_TITLE, PORT
from handlers import admin, giveaway, home, membership
from utils import B, KB, check_force_join

logging.basicConfig(level=logging.INFO)


class GuardMiddleware(BaseMiddleware):
    """Auto-registers users, enforces ban, maintenance mode, and optional global Force-Join."""

    async def __call__(self, handler, event, data):
        u = getattr(event, "from_user", None)
        if not u or u.is_bot:
            return await handler(event, data)

        rec = db.upsert_user(u.id, u.full_name, u.username)
        is_adm = db.is_admin(u.id)

        if rec.get("is_banned") and not is_adm:
            if isinstance(event, CallbackQuery):
                await event.answer("🚫 You are banned from this bot.", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("🚫 You are banned from this bot.")
            return

        if db.get_setting("maintenance", False) and not is_adm:
            if isinstance(event, CallbackQuery):
                await event.answer("🔧 Bot is under maintenance. Try again soon!", show_alert=True)
            elif isinstance(event, Message):
                await event.answer("🔧 Bot is under maintenance. Please check back soon.")
            return

        # Allow voting callbacks and verification button directly
        if isinstance(event, CallbackQuery) and event.data in ("verify_global_join",):
            return await handler(event, data)
        if isinstance(event, CallbackQuery) and (event.data or "").startswith("vt:"):
            return await handler(event, data)

        force_chs = db.get_setting("force_channels", []) or []
        if force_chs and not is_adm:
            missing = await check_force_join(data["bot"], u.id, force_chs)
            if missing:
                rows = [
                    [B(f"📢 Join {ch.get('title', 'Channel')[:24]}", url=ch["url"], style="primary")]
                    for ch in missing
                    if ch.get("url")
                ]
                rows.append([B("✅ Verify Joined", "verify_global_join", style="success")])
                text = "🔐 <b>Join Required Channels</b>\nPlease join our official channels below to continue using the bot:"
                if isinstance(event, CallbackQuery):
                    await event.answer("❌ Join required channels first!", show_alert=True)
                    await event.message.answer(text, parse_mode="HTML", reply_markup=KB(*rows))
                elif isinstance(event, Message):
                    await event.answer(text, parse_mode="HTML", reply_markup=KB(*rows))
                return

        return await handler(event, data)


async def start_health_server():
    if not PORT:
        return None
    app = web.Application()

    async def health(_req):
        return web.json_response({"ok": True, "bot": BOT_TITLE})

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[voting_bot] Health server listening on port {PORT}")
    return runner


async def main() -> None:
    db.init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    dp.message.outer_middleware(GuardMiddleware())
    dp.callback_query.outer_middleware(GuardMiddleware())

    for r in (admin.router, membership.router, giveaway.router, home.router):
        dp.include_router(r)

    health_runner = await start_health_server()
    bg_tasks = [
        asyncio.create_task(giveaway.auto_end_loop(bot)),
        asyncio.create_task(giveaway.membership_expiry_loop(bot)),
    ]

    try:
        await bot.delete_webhook(drop_pending_updates=False)
        me = await bot.get_me()
        home.set_bot_username(me.username or "")
        print(f"[voting_bot] @{me.username} is LIVE! Admins: {ADMIN_IDS}")
        await dp.start_polling(bot)
    finally:
        for t in bg_tasks:
            t.cancel()
        if health_runner:
            await health_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
