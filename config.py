import os
from dotenv import load_dotenv

load_dotenv()


def _env(*names: str, default: str = "") -> str:
    for name in names:
        val = os.getenv(name, "").strip().strip("\"'")
        if val:
            return val
    return default


def _parse_int_list(raw: str) -> list[int]:
    out: list[int] = []
    for part in str(raw or "").replace(" ", "").split(","):
        if not part:
            continue
        try:
            n = int(part)
            if n not in out:
                out.append(n)
        except ValueError:
            pass
    return out


# Required Telegram Bot Token from @BotFather
BOT_TOKEN = _env("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Missing required environment variable: BOT_TOKEN")

# Admin Telegram User IDs (comma-separated)
ADMIN_IDS = _parse_int_list(_env("ADMIN_IDS", "ADMIN_ID", default=""))
if not ADMIN_IDS:
    raise RuntimeError("Missing required environment variable: ADMIN_IDS (or ADMIN_ID)")

# Branding (matches VOTING VOTE / @RVNVOTEBOT style)
BOT_TITLE = _env("BOT_TITLE", default="VOTING VOTE")
POWERED_BY = _env("POWERED_BY", default="RVN")
UPDATES_URL = _env("UPDATES_URL", default="https://t.me/telegram")
SUPPORT_URL = _env("SUPPORT_URL", default="https://t.me/telegram")
BANNER_PATH = _env("BANNER_PATH", default="assets/banner.jpg")

# Fixed owner Force-Join channel (permanently required in every giveaway)
FIXED_FORCE_CHANNEL_URL = _env("FIXED_FORCE_CHANNEL_URL", default="https://t.me/RADHEBHAIP1")
FIXED_FORCE_CHANNEL_USERNAME = _env("FIXED_FORCE_CHANNEL_USERNAME", default="RADHEBHAIP1").lstrip("@")
FIXED_FORCE_CHANNEL_TITLE = _env("FIXED_FORCE_CHANNEL_TITLE", default="RADHE BHAI OFFICIAL")

# Storage
SQLITE_PATH = _env(
    "SQLITE_PATH",
    default="/data/voting_bot.db" if os.path.isdir("/data") else "voting_bot.db",
)

# Payment / Membership defaults (can be updated live from /admin)
UPI_ID = _env("UPI_ID", default="")
UPI_NAME = _env("UPI_NAME", default=BOT_TITLE)

DEFAULT_PLANS = {
    "free": {
        "name": "FREE",
        "badge": "🆓 FREE",
        "price": 0.0,
        "duration_days": 0,
        "max_giveaways": 1,
        "max_candidates": 10,
        "max_force_channels": 9999,
        "allow_csv": False,
        "allow_custom_banner": False,
        "allow_auto_end": True,
    },
    "silver": {
        "name": "SILVER (7 Days)",
        "badge": "🥈 SILVER",
        "price": float(_env("PLAN_SILVER_PRICE", default="99") or 99),
        "duration_days": 7,
        "max_giveaways": 5,
        "max_candidates": 50,
        "max_force_channels": 9999,
        "allow_csv": True,
        "allow_custom_banner": True,
        "allow_auto_end": True,
    },
    "pro": {
        "name": "PRO (30 Days)",
        "badge": "💎 PRO",
        "price": float(_env("PLAN_PRO_PRICE", default="249") or 249),
        "duration_days": 30,
        "max_giveaways": 20,
        "max_candidates": 200,
        "max_force_channels": 9999,
        "allow_csv": True,
        "allow_custom_banner": True,
        "allow_auto_end": True,
    },
    "vip": {
        "name": "VIP (Lifetime)",
        "badge": "👑 VIP",
        "price": float(_env("PLAN_VIP_PRICE", default="599") or 599),
        "duration_days": 36500,  # ~100 years (lifetime)
        "max_giveaways": 9999,
        "max_candidates": 9999,
        "max_force_channels": 9999,
        "allow_csv": True,
        "allow_custom_banner": True,
        "allow_auto_end": True,
    },
}

# Health check server port (Railway / Render Web Services)
_default_port = "8080" if os.getenv("RAILWAY_ENVIRONMENT") else "0"
PORT = int(_env("PORT", default=_default_port) or 0)
