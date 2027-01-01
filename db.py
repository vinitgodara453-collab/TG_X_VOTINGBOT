import asyncio
import copy
import json
import os
import secrets
import sqlite3
import string
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from config import (
    ADMIN_IDS,
    BOT_TITLE,
    DEFAULT_PLANS,
    FIXED_FORCE_CHANNEL_USERNAME,
    POWERED_BY,
    SQLITE_PATH,
    SUPPORT_URL,
    UPDATES_URL,
    UPI_ID,
    UPI_NAME,
)

_LOCK = threading.RLock()
_CONN: Optional[sqlite3.Connection] = None


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcnow_iso() -> str:
    return utcnow().isoformat()


def parse_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", ""))
        return dt.replace(tzinfo=None)
    except Exception:
        return None


def _gen_code(length: int = 7) -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "RVN" + "".join(secrets.choice(alphabet) for _ in range(max(4, length - 3)))


def _conn() -> sqlite3.Connection:
    global _CONN
    if _CONN is None:
        parent = os.path.dirname(os.path.abspath(SQLITE_PATH))
        if parent:
            os.makedirs(parent, exist_ok=True)
        _CONN = sqlite3.connect(SQLITE_PATH, check_same_thread=False)
        _CONN.row_factory = sqlite3.Row
        _CONN.execute("PRAGMA journal_mode=WAL")
        _CONN.execute("PRAGMA foreign_keys=ON")
    return _CONN


def init_db() -> None:
    with _LOCK:
        c = _conn()
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                name TEXT DEFAULT '',
                username TEXT DEFAULT '',
                plan TEXT DEFAULT 'free',
                plan_expires_at TEXT DEFAULT NULL,
                expiry_notified INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0,
                total_votes_cast INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS connected_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                title TEXT DEFAULT '',
                username TEXT DEFAULT '',
                added_at TEXT NOT NULL,
                UNIQUE(owner_id, chat_id)
            );

            CREATE TABLE IF NOT EXISTS giveaways (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                owner_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                prize TEXT DEFAULT '',
                banner_file_id TEXT DEFAULT '',
                channel_id INTEGER DEFAULT NULL,
                channel_title TEXT DEFAULT '',
                channel_username TEXT DEFAULT '',
                required_channels_json TEXT DEFAULT '[]',
                winner_count INTEGER DEFAULT 1,
                allow_self_join INTEGER DEFAULT 1,
                auto_approve INTEGER DEFAULT 0,
                vote_mode TEXT DEFAULT 'single',
                auto_end_at TEXT DEFAULT NULL,
                status TEXT DEFAULT 'active',
                leaderboard_msg_id INTEGER DEFAULT NULL,
                created_at TEXT NOT NULL,
                ended_at TEXT DEFAULT NULL
            );

            CREATE TABLE IF NOT EXISTS candidates (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                giveaway_id INTEGER NOT NULL,
                user_id INTEGER DEFAULT NULL,
                name TEXT NOT NULL,
                username TEXT DEFAULT '',
                bio TEXT DEFAULT '',
                photo_file_id TEXT DEFAULT '',
                post_chat_id INTEGER DEFAULT NULL,
                post_message_id INTEGER DEFAULT NULL,
                votes INTEGER DEFAULT 0,
                status TEXT DEFAULT 'approved',
                created_at TEXT NOT NULL,
                FOREIGN KEY (giveaway_id) REFERENCES giveaways(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS votes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                giveaway_id INTEGER NOT NULL,
                candidate_id INTEGER NOT NULL,
                voter_id INTEGER NOT NULL,
                voter_name TEXT DEFAULT '',
                voter_username TEXT DEFAULT '',
                vote_date TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (giveaway_id) REFERENCES giveaways(id) ON DELETE CASCADE,
                FOREIGN KEY (candidate_id) REFERENCES candidates(id) ON DELETE CASCADE,
                UNIQUE(giveaway_id, voter_id, vote_date)
            );

            CREATE TABLE IF NOT EXISTS membership_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                plan_key TEXT NOT NULL,
                duration_days INTEGER NOT NULL,
                amount REAL NOT NULL,
                utr TEXT DEFAULT '',
                screenshot_file_id TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL,
                reviewed_at TEXT DEFAULT NULL,
                reviewed_by INTEGER DEFAULT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_gw_owner ON giveaways(owner_id);
            CREATE INDEX IF NOT EXISTS idx_gw_status ON giveaways(status);
            CREATE INDEX IF NOT EXISTS idx_cand_gw ON candidates(giveaway_id, status);
            CREATE INDEX IF NOT EXISTS idx_votes_gw ON votes(giveaway_id);
            CREATE INDEX IF NOT EXISTS idx_orders_status ON membership_orders(status);
            """
        )
        c.commit()

        # Safe migrations for existing deployments
        u_cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        if "bot_started" not in u_cols:
            c.execute("ALTER TABLE users ADD COLUMN bot_started INTEGER DEFAULT 0")
        if "bot_verified" not in u_cols:
            c.execute("ALTER TABLE users ADD COLUMN bot_verified INTEGER DEFAULT 0")
        if "bot_started_at" not in u_cols:
            c.execute("ALTER TABLE users ADD COLUMN bot_started_at TEXT DEFAULT NULL")
        if "verified_at" not in u_cols:
            c.execute("ALTER TABLE users ADD COLUMN verified_at TEXT DEFAULT NULL")

        v_cols = {r[1] for r in c.execute("PRAGMA table_info(votes)").fetchall()}
        if "status" not in v_cols:
            c.execute("ALTER TABLE votes ADD COLUMN status TEXT DEFAULT 'valid'")
        if "revoked_at" not in v_cols:
            c.execute("ALTER TABLE votes ADD COLUMN revoked_at TEXT DEFAULT NULL")
        if "revoke_reason" not in v_cols:
            c.execute("ALTER TABLE votes ADD COLUMN revoke_reason TEXT DEFAULT ''")
        c.commit()

        defaults = {
            "bot_title": BOT_TITLE,
            "powered_by": POWERED_BY,
            "updates_url": UPDATES_URL,
            "support_url": SUPPORT_URL,
            "upi_id": UPI_ID,
            "upi_name": UPI_NAME,
            "qr_file_id": "",
            "banner_file_id": "",
            "force_channels": [],
            "maintenance": False,
            "require_bot_start": True,
            "require_captcha": True,
            "auto_revoke_on_leave": True,
            "plans": DEFAULT_PLANS,
        }
        for k, v in defaults.items():
            cur = c.execute("SELECT value FROM settings WHERE key = ?", (k,)).fetchone()
            if cur is None:
                c.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?)",
                    (k, json.dumps(v)),
                )
        c.commit()


def _row_dict(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    return dict(row) if row is not None else None


# ==================== Settings ====================

_settings_cache: dict[str, Any] = {"t": 0.0, "data": {}}


def get_setting(key: str, default: Any = None) -> Any:
    now = time.time()
    if now - _settings_cache["t"] > 5 or not _settings_cache["data"]:
        with _LOCK:
            rows = _conn().execute("SELECT key, value FROM settings").fetchall()
            parsed = {}
            for r in rows:
                try:
                    parsed[r["key"]] = json.loads(r["value"])
                except Exception:
                    parsed[r["key"]] = r["value"]
            _settings_cache["data"] = parsed
            _settings_cache["t"] = now
    return copy.deepcopy(_settings_cache["data"].get(key, default))


def set_setting(key: str, value: Any) -> None:
    with _LOCK:
        c = _conn()
        c.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )
        c.commit()
    _settings_cache["t"] = 0.0


def get_plans() -> dict[str, dict[str, Any]]:
    plans = get_setting("plans", DEFAULT_PLANS)
    if not isinstance(plans, dict):
        return copy.deepcopy(DEFAULT_PLANS)
    out = copy.deepcopy(DEFAULT_PLANS)
    for k, v in plans.items():
        if k in out and isinstance(v, dict):
            out[k].update(v)
    return out


def is_admin(user_id: int) -> bool:
    return int(user_id) in ADMIN_IDS


# ==================== Users & Membership ====================

def upsert_user(
    user_id: int,
    name: str,
    username: Optional[str],
    *,
    mark_started: bool = False,
) -> dict[str, Any]:
    with _LOCK:
        c = _conn()
        row = c.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
        now_iso = utcnow_iso()
        if row is None:
            c.execute(
                "INSERT INTO users (user_id, name, username, plan, bot_started, bot_started_at, created_at) "
                "VALUES (?, ?, ?, 'free', ?, ?, ?)",
                (
                    int(user_id),
                    name or "User",
                    username or "",
                    1 if mark_started else 0,
                    now_iso if mark_started else None,
                    now_iso,
                ),
            )
            c.commit()
            row = c.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
        else:
            updates = []
            params: list[Any] = []
            if row["name"] != (name or "User"):
                updates.append("name = ?")
                params.append(name or "User")
            if row["username"] != (username or ""):
                updates.append("username = ?")
                params.append(username or "")
            if mark_started and not row["bot_started"]:
                updates.append("bot_started = 1")
                updates.append("bot_started_at = ?")
                params.append(now_iso)
            if updates:
                params.append(int(user_id))
                c.execute(f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?", params)
                c.commit()
                row = c.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
        return dict(row)


def has_started_bot(user_id: int) -> bool:
    u = get_user(user_id)
    return bool(u and int(u.get("bot_started") or 0) == 1)


def is_user_verified(user_id: int) -> bool:
    u = get_user(user_id)
    return bool(u and int(u.get("bot_verified") or 0) == 1)


def mark_user_verified(user_id: int) -> None:
    with _LOCK:
        c = _conn()
        now_iso = utcnow_iso()
        c.execute(
            "UPDATE users SET bot_started = 1, bot_verified = 1, "
            "bot_started_at = COALESCE(bot_started_at, ?), verified_at = ? WHERE user_id = ?",
            (now_iso, now_iso, int(user_id)),
        )
        c.commit()


def get_user(user_id: int) -> Optional[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
        return _row_dict(row)


def search_users(query: str, limit: int = 20) -> list[dict[str, Any]]:
    q = f"%{query.strip().lstrip('@').lower()}%"
    with _LOCK:
        rows = _conn().execute(
            "SELECT * FROM users WHERE CAST(user_id AS TEXT) LIKE ? "
            "OR LOWER(username) LIKE ? OR LOWER(name) LIKE ? "
            "ORDER BY created_at DESC LIMIT ?",
            (q, q, q, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]


def get_all_user_ids(paid_only: bool = False) -> list[int]:
    with _LOCK:
        if paid_only:
            rows = _conn().execute(
                "SELECT user_id FROM users WHERE plan != 'free' AND is_banned = 0"
            ).fetchall()
        else:
            rows = _conn().execute("SELECT user_id FROM users WHERE is_banned = 0").fetchall()
        return [int(r["user_id"]) for r in rows]


def set_user_banned(user_id: int, banned: bool) -> None:
    with _LOCK:
        c = _conn()
        c.execute("UPDATE users SET is_banned = ? WHERE user_id = ?", (1 if banned else 0, int(user_id)))
        c.commit()


def get_user_effective_plan(user_id: int) -> tuple[str, dict[str, Any], Optional[datetime]]:
    plans = get_plans()
    if is_admin(user_id):
        return "vip", plans["vip"], None
    u = get_user(user_id)
    if not u:
        return "free", plans["free"], None
    pkey = str(u.get("plan") or "free").lower()
    if pkey not in plans or pkey == "free":
        return "free", plans["free"], None
    exp = parse_dt(u.get("plan_expires_at"))
    if exp is not None and exp <= utcnow():
        with _LOCK:
            c = _conn()
            c.execute(
                "UPDATE users SET plan = 'free', plan_expires_at = NULL, expiry_notified = 0 WHERE user_id = ?",
                (int(user_id),),
            )
            c.commit()
        return "free", plans["free"], None
    return pkey, plans[pkey], exp


def activate_user_plan(user_id: int, plan_key: str, duration_days: Optional[int] = None) -> tuple[str, Optional[datetime]]:
    plans = get_plans()
    pkey = plan_key.lower().strip()
    if pkey not in plans:
        raise ValueError(f"Unknown plan: {plan_key}")
    p = plans[pkey]
    with _LOCK:
        c = _conn()
        row = c.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO users (user_id, name, username, plan, created_at) VALUES (?, 'User', '', 'free', ?)",
                (int(user_id), utcnow_iso()),
            )
            row = c.execute("SELECT * FROM users WHERE user_id = ?", (int(user_id),)).fetchone()

        if pkey == "free":
            c.execute(
                "UPDATE users SET plan = 'free', plan_expires_at = NULL, expiry_notified = 0 WHERE user_id = ?",
                (int(user_id),),
            )
            c.commit()
            return "free", None

        days = int(duration_days if duration_days is not None else p["duration_days"])
        now = utcnow()
        if pkey == "vip" and days >= 3650:
            new_exp = now + timedelta(days=36500)
        else:
            cur_exp = parse_dt(row["plan_expires_at"])
            base = cur_exp if (row["plan"] == pkey and cur_exp and cur_exp > now) else now
            new_exp = base + timedelta(days=days)

        c.execute(
            "UPDATE users SET plan = ?, plan_expires_at = ?, expiry_notified = 0 WHERE user_id = ?",
            (pkey, new_exp.isoformat(), int(user_id)),
        )
        c.commit()
        return pkey, new_exp


def get_expiring_soon_users() -> list[dict[str, Any]]:
    now = utcnow()
    soon = now + timedelta(hours=24)
    with _LOCK:
        rows = _conn().execute(
            "SELECT * FROM users WHERE plan != 'free' AND plan != 'vip' "
            "AND plan_expires_at IS NOT NULL AND expiry_notified = 0"
        ).fetchall()
    out = []
    for r in rows:
        exp = parse_dt(r["plan_expires_at"])
        if exp and now < exp <= soon:
            out.append(dict(r))
    return out


def mark_expiry_notified(user_id: int) -> None:
    with _LOCK:
        c = _conn()
        c.execute("UPDATE users SET expiry_notified = 1 WHERE user_id = ?", (int(user_id),))
        c.commit()


def get_expired_users() -> list[dict[str, Any]]:
    now = utcnow()
    with _LOCK:
        rows = _conn().execute(
            "SELECT * FROM users WHERE plan != 'free' AND plan_expires_at IS NOT NULL"
        ).fetchall()
    out = []
    for r in rows:
        exp = parse_dt(r["plan_expires_at"])
        if exp and exp <= now:
            out.append(dict(r))
    return out


# ==================== Membership Orders ====================

def create_membership_order(
    user_id: int,
    plan_key: str,
    duration_days: int,
    amount: float,
    utr: str = "",
    screenshot_file_id: str = "",
) -> dict[str, Any]:
    with _LOCK:
        c = _conn()
        cur = c.execute(
            "INSERT INTO membership_orders "
            "(user_id, plan_key, duration_days, amount, utr, screenshot_file_id, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (int(user_id), plan_key, int(duration_days), float(amount), utr, screenshot_file_id, utcnow_iso()),
        )
        c.commit()
        row = c.execute("SELECT * FROM membership_orders WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def get_membership_order(order_id: int) -> Optional[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute("SELECT * FROM membership_orders WHERE id = ?", (int(order_id),)).fetchone()
        return _row_dict(row)


def list_pending_orders() -> list[dict[str, Any]]:
    with _LOCK:
        rows = _conn().execute(
            "SELECT * FROM membership_orders WHERE status = 'pending' ORDER BY id ASC LIMIT 25"
        ).fetchall()
        return [dict(r) for r in rows]


def review_membership_order(order_id: int, approved: bool, admin_id: int) -> Optional[dict[str, Any]]:
    new_status = "approved" if approved else "rejected"
    with _LOCK:
        c = _conn()
        row = c.execute("SELECT * FROM membership_orders WHERE id = ?", (int(order_id),)).fetchone()
        if not row or row["status"] != "pending":
            return None
        c.execute(
            "UPDATE membership_orders SET status = ?, reviewed_at = ?, reviewed_by = ? WHERE id = ?",
            (new_status, utcnow_iso(), int(admin_id), int(order_id)),
        )
        c.commit()
        updated = c.execute("SELECT * FROM membership_orders WHERE id = ?", (int(order_id),)).fetchone()
        return dict(updated)


# ==================== Connected Channels ====================

def add_connected_channel(owner_id: int, chat_id: int, title: str, username: str = "") -> dict[str, Any]:
    with _LOCK:
        c = _conn()
        c.execute(
            "INSERT INTO connected_channels (owner_id, chat_id, title, username, added_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(owner_id, chat_id) DO UPDATE SET title = excluded.title, username = excluded.username",
            (int(owner_id), int(chat_id), title or "", username or "", utcnow_iso()),
        )
        c.commit()
        row = c.execute(
            "SELECT * FROM connected_channels WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)),
        ).fetchone()
        return dict(row)


def list_connected_channels(owner_id: int) -> list[dict[str, Any]]:
    with _LOCK:
        rows = _conn().execute(
            "SELECT * FROM connected_channels WHERE owner_id = ? ORDER BY id DESC",
            (int(owner_id),),
        ).fetchall()
        return [dict(r) for r in rows]


def remove_connected_channel(owner_id: int, chat_id: int) -> None:
    with _LOCK:
        c = _conn()
        c.execute(
            "DELETE FROM connected_channels WHERE owner_id = ? AND chat_id = ?",
            (int(owner_id), int(chat_id)),
        )
        c.commit()


# ==================== Giveaways ====================

def create_giveaway(
    owner_id: int,
    title: str,
    description: str = "",
    prize: str = "",
    banner_file_id: str = "",
    channel_id: Optional[int] = None,
    channel_title: str = "",
    channel_username: str = "",
    required_channels: Optional[list[dict[str, Any]]] = None,
    winner_count: int = 1,
    allow_self_join: bool = True,
    auto_approve: bool = False,
    vote_mode: str = "single",
    auto_end_at: Optional[str] = None,
) -> dict[str, Any]:
    with _LOCK:
        c = _conn()
        code = _gen_code()
        while c.execute("SELECT 1 FROM giveaways WHERE code = ?", (code,)).fetchone():
            code = _gen_code()
        cur = c.execute(
            "INSERT INTO giveaways ("
            "code, owner_id, title, description, prize, banner_file_id, "
            "channel_id, channel_title, channel_username, required_channels_json, "
            "winner_count, allow_self_join, auto_approve, vote_mode, auto_end_at, status, created_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
            (
                code,
                int(owner_id),
                title.strip(),
                description.strip(),
                prize.strip(),
                banner_file_id or "",
                int(channel_id) if channel_id else None,
                channel_title or "",
                channel_username or "",
                json.dumps(required_channels or []),
                max(1, int(winner_count)),
                1 if allow_self_join else 0,
                1 if auto_approve else 0,
                vote_mode if vote_mode in ("single", "daily") else "single",
                auto_end_at,
                utcnow_iso(),
            ),
        )
        c.commit()
        row = c.execute("SELECT * FROM giveaways WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _hydrate_gw(row)


def _hydrate_gw(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    d = dict(row)
    try:
        d["required_channels"] = json.loads(d.get("required_channels_json") or "[]")
    except Exception:
        d["required_channels"] = []
    return d


def get_giveaway(gw_id: int) -> Optional[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute("SELECT * FROM giveaways WHERE id = ?", (int(gw_id),)).fetchone()
        return _hydrate_gw(row)


def get_giveaway_by_code(code: str) -> Optional[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute(
            "SELECT * FROM giveaways WHERE UPPER(code) = UPPER(?)", (str(code).strip(),)
        ).fetchone()
        return _hydrate_gw(row)


def list_user_giveaways(owner_id: int, status: Optional[str] = None) -> list[dict[str, Any]]:
    with _LOCK:
        if status == "open":
            rows = _conn().execute(
                "SELECT * FROM giveaways WHERE owner_id = ? AND status IN ('active', 'paused') ORDER BY id DESC",
                (int(owner_id),),
            ).fetchall()
        elif status:
            rows = _conn().execute(
                "SELECT * FROM giveaways WHERE owner_id = ? AND status = ? ORDER BY id DESC",
                (int(owner_id), status),
            ).fetchall()
        else:
            rows = _conn().execute(
                "SELECT * FROM giveaways WHERE owner_id = ? ORDER BY id DESC",
                (int(owner_id),),
            ).fetchall()
        return [_hydrate_gw(r) for r in rows]


def count_active_giveaways(owner_id: int) -> int:
    with _LOCK:
        row = _conn().execute(
            "SELECT COUNT(*) AS cnt FROM giveaways WHERE owner_id = ? AND status IN ('active', 'paused')",
            (int(owner_id),),
        ).fetchone()
        return int(row["cnt"])


def update_giveaway(gw_id: int, **fields: Any) -> None:
    allowed = {
        "status",
        "title",
        "description",
        "prize",
        "banner_file_id",
        "required_channels_json",
        "winner_count",
        "allow_self_join",
        "auto_approve",
        "vote_mode",
        "auto_end_at",
        "leaderboard_msg_id",
        "ended_at",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    cols = ", ".join(f"{k} = ?" for k in updates.keys())
    vals = list(updates.values()) + [int(gw_id)]
    with _LOCK:
        c = _conn()
        c.execute(f"UPDATE giveaways SET {cols} WHERE id = ?", vals)
        c.commit()


def get_due_giveaways() -> list[dict[str, Any]]:
    now = utcnow()
    with _LOCK:
        rows = _conn().execute(
            "SELECT * FROM giveaways WHERE status = 'active' AND auto_end_at IS NOT NULL"
        ).fetchall()
    due = []
    for r in rows:
        dt = parse_dt(r["auto_end_at"])
        if dt and dt <= now:
            due.append(_hydrate_gw(r))
    return due


# ==================== Candidates & Voting ====================

def add_candidate(
    giveaway_id: int,
    name: str,
    user_id: Optional[int] = None,
    username: str = "",
    bio: str = "",
    photo_file_id: str = "",
    status: str = "approved",
) -> dict[str, Any]:
    with _LOCK:
        c = _conn()
        cur = c.execute(
            "INSERT INTO candidates "
            "(giveaway_id, user_id, name, username, bio, photo_file_id, votes, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                int(giveaway_id),
                int(user_id) if user_id else None,
                name.strip(),
                (username or "").lstrip("@"),
                bio.strip(),
                photo_file_id or "",
                status,
                utcnow_iso(),
            ),
        )
        c.commit()
        row = c.execute("SELECT * FROM candidates WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def get_candidate(cand_id: int) -> Optional[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute("SELECT * FROM candidates WHERE id = ?", (int(cand_id),)).fetchone()
        return _row_dict(row)


def find_candidate_by_user(giveaway_id: int, user_id: int) -> Optional[dict[str, Any]]:
    with _LOCK:
        row = _conn().execute(
            "SELECT * FROM candidates WHERE giveaway_id = ? AND user_id = ? LIMIT 1",
            (int(giveaway_id), int(user_id)),
        ).fetchone()
        return _row_dict(row)


def list_candidates(giveaway_id: int, status: Optional[str] = "approved") -> list[dict[str, Any]]:
    with _LOCK:
        if status:
            rows = _conn().execute(
                "SELECT * FROM candidates WHERE giveaway_id = ? AND status = ? "
                "ORDER BY votes DESC, id ASC",
                (int(giveaway_id), status),
            ).fetchall()
        else:
            rows = _conn().execute(
                "SELECT * FROM candidates WHERE giveaway_id = ? ORDER BY votes DESC, id ASC",
                (int(giveaway_id),),
            ).fetchall()
        return [dict(r) for r in rows]


def count_candidates(giveaway_id: int, status: Optional[str] = None) -> int:
    with _LOCK:
        if status:
            row = _conn().execute(
                "SELECT COUNT(*) AS cnt FROM candidates WHERE giveaway_id = ? AND status = ?",
                (int(giveaway_id), status),
            ).fetchone()
        else:
            row = _conn().execute(
                "SELECT COUNT(*) AS cnt FROM candidates WHERE giveaway_id = ? AND status != 'rejected'",
                (int(giveaway_id),),
            ).fetchone()
        return int(row["cnt"])


def update_candidate(cand_id: int, **fields: Any) -> None:
    allowed = {"name", "bio", "photo_file_id", "post_chat_id", "post_message_id", "status", "votes"}
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    cols = ", ".join(f"{k} = ?" for k in updates.keys())
    vals = list(updates.values()) + [int(cand_id)]
    with _LOCK:
        c = _conn()
        c.execute(f"UPDATE candidates SET {cols} WHERE id = ?", vals)
        c.commit()


def delete_candidate(cand_id: int) -> None:
    with _LOCK:
        c = _conn()
        c.execute("DELETE FROM candidates WHERE id = ?", (int(cand_id),))
        c.commit()


def cast_vote(
    giveaway_id: int,
    candidate_id: int,
    voter_id: int,
    voter_name: str,
    voter_username: str = "",
    vote_mode: str = "single",
) -> tuple[str, int]:
    """Atomically cast a verified vote. Re-activates revoked row if voter rejoined.
    Returns (status, new_vote_count) where status: 'ok' | 'already_voted' | 'invalid'.
    """
    vote_date = "ALL" if vote_mode == "single" else utcnow().strftime("%Y-%m-%d")
    with _LOCK:
        c = _conn()
        cand = c.execute(
            "SELECT * FROM candidates WHERE id = ? AND giveaway_id = ? AND status = 'approved'",
            (int(candidate_id), int(giveaway_id)),
        ).fetchone()
        if not cand:
            return "invalid", 0
        existing = c.execute(
            "SELECT * FROM votes WHERE giveaway_id = ? AND voter_id = ? AND vote_date = ?",
            (int(giveaway_id), int(voter_id), vote_date),
        ).fetchone()
        if existing is not None:
            if str(existing["status"] or "valid") == "valid":
                return "already_voted", int(cand["votes"])
            # Previously revoked (e.g., left channel earlier) -> restore once they rejoined & re-verified
            c.execute(
                "UPDATE votes SET candidate_id = ?, voter_name = ?, voter_username = ?, "
                "status = 'valid', revoked_at = NULL, revoke_reason = '', created_at = ? "
                "WHERE id = ?",
                (
                    int(candidate_id),
                    voter_name or "User",
                    (voter_username or "").lstrip("@"),
                    utcnow_iso(),
                    int(existing["id"]),
                ),
            )
            c.execute("UPDATE candidates SET votes = votes + 1 WHERE id = ?", (int(candidate_id),))
            c.execute(
                "UPDATE users SET total_votes_cast = total_votes_cast + 1 WHERE user_id = ?",
                (int(voter_id),),
            )
            c.commit()
            new_cnt = int(
                c.execute("SELECT votes FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()["votes"]
            )
            return "ok", new_cnt
        try:
            c.execute(
                "INSERT INTO votes (giveaway_id, candidate_id, voter_id, voter_name, voter_username, vote_date, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'valid', ?)",
                (
                    int(giveaway_id),
                    int(candidate_id),
                    int(voter_id),
                    voter_name or "User",
                    (voter_username or "").lstrip("@"),
                    vote_date,
                    utcnow_iso(),
                ),
            )
            c.execute("UPDATE candidates SET votes = votes + 1 WHERE id = ?", (int(candidate_id),))
            c.execute(
                "UPDATE users SET total_votes_cast = total_votes_cast + 1 WHERE user_id = ?",
                (int(voter_id),),
            )
            c.commit()
            new_cnt = int(
                c.execute("SELECT votes FROM candidates WHERE id = ?", (int(candidate_id),)).fetchone()["votes"]
            )
            return "ok", new_cnt
        except sqlite3.IntegrityError:
            c.rollback()
            return "already_voted", int(cand["votes"])


def revoke_votes_for_channel_leave(
    channel_id: int,
    user_id: int,
    channel_username: str = "",
) -> list[dict[str, Any]]:
    """Revoke valid votes by user_id in active giveaways that require channel_id or username."""
    cid = int(channel_id)
    uid = int(user_id)
    left_uname = str(channel_username or "").strip().lstrip("@").lower()
    fixed_uname = str(FIXED_FORCE_CHANNEL_USERNAME or "").strip().lstrip("@").lower()
    revoked: list[dict[str, Any]] = []
    with _LOCK:
        c = _conn()
        gws = c.execute(
            "SELECT id, title, owner_id, channel_id, channel_title, channel_username, required_channels_json "
            "FROM giveaways WHERE status IN ('active', 'paused')"
        ).fetchall()
        global_req = get_setting("force_channels", []) or []
        global_ids = {int(x["chat_id"]) for x in global_req if x.get("chat_id") is not None}
        global_unames = {
            str(x.get("username") or "").strip().lstrip("@").lower()
            for x in global_req
            if x.get("username")
        }
        if fixed_uname:
            global_unames.add(fixed_uname)

        affected_gws: dict[int, dict[str, Any]] = {}
        for g in gws:
            gid = int(g["id"])
            needed_ids: set[int] = set(global_ids)
            needed_unames: set[str] = set(global_unames)
            if g["channel_id"] is not None:
                needed_ids.add(int(g["channel_id"]))
            if g["channel_username"]:
                needed_unames.add(str(g["channel_username"]).strip().lstrip("@").lower())
            try:
                for rc in json.loads(g["required_channels_json"] or "[]"):
                    if rc.get("chat_id") is not None:
                        needed_ids.add(int(rc["chat_id"]))
                    if rc.get("username"):
                        needed_unames.add(str(rc["username"]).strip().lstrip("@").lower())
            except Exception:
                pass
            if cid in needed_ids or (left_uname and left_uname in needed_unames):
                affected_gws[gid] = dict(g)

        if not affected_gws:
            return []

        now_iso = utcnow_iso()
        placeholders = ",".join("?" for _ in affected_gws)
        rows = c.execute(
            f"SELECT id, giveaway_id, candidate_id FROM votes "
            f"WHERE voter_id = ? AND status = 'valid' AND giveaway_id IN ({placeholders})",
            [uid] + list(affected_gws.keys()),
        ).fetchall()
        if not rows:
            return []

        for r in rows:
            vid, gid, cand_id = int(r["id"]), int(r["giveaway_id"]), int(r["candidate_id"])
            cur = c.execute(
                "UPDATE votes SET status = 'revoked', revoked_at = ?, revoke_reason = 'left_channel' "
                "WHERE id = ? AND status = 'valid'",
                (now_iso, vid),
            )
            if cur.rowcount == 0:
                continue
            cand_row = c.execute(
                "SELECT name, username, votes, post_chat_id, post_message_id FROM candidates WHERE id = ?",
                (cand_id,),
            ).fetchone()
            old_votes = int(cand_row["votes"]) if cand_row else 0
            c.execute(
                "UPDATE candidates SET votes = MAX(0, votes - 1) WHERE id = ?",
                (cand_id,),
            )
            new_row = c.execute("SELECT votes FROM candidates WHERE id = ?", (cand_id,)).fetchone()
            new_votes = int(new_row["votes"]) if new_row else max(0, old_votes - 1)
            c.execute(
                "UPDATE users SET total_votes_cast = MAX(0, total_votes_cast - 1) WHERE user_id = ?",
                (uid,),
            )
            ginfo = affected_gws[gid]
            revoked.append({
                "gw_id": gid,
                "gw_title": ginfo["title"],
                "owner_id": int(ginfo["owner_id"]),
                "channel_id": ginfo["channel_id"],
                "channel_title": ginfo.get("channel_title") or "",
                "channel_username": ginfo.get("channel_username") or "",
                "candidate_id": cand_id,
                "candidate_name": (cand_row["name"] if cand_row else f"#{cand_id}"),
                "candidate_username": (cand_row["username"] if cand_row else ""),
                "post_chat_id": (cand_row["post_chat_id"] if cand_row else None),
                "post_message_id": (cand_row["post_message_id"] if cand_row else None),
                "old_votes": old_votes,
                "new_votes": new_votes,
            })
        c.commit()
    return revoked


def list_votes_for_export(giveaway_id: int) -> list[dict[str, Any]]:
    with _LOCK:
        rows = _conn().execute(
            "SELECT v.id, c.name AS candidate_name, v.voter_id, v.voter_name, v.voter_username, "
            "v.vote_date, COALESCE(v.status, 'valid') AS status, v.created_at "
            "FROM votes v JOIN candidates c ON c.id = v.candidate_id "
            "WHERE v.giveaway_id = ? ORDER BY v.id DESC",
            (int(giveaway_id),),
        ).fetchall()
        return [dict(r) for r in rows]


def total_votes_in_giveaway(giveaway_id: int) -> int:
    with _LOCK:
        row = _conn().execute(
            "SELECT COUNT(*) AS cnt FROM votes WHERE giveaway_id = ? AND COALESCE(status, 'valid') = 'valid'",
            (int(giveaway_id),),
        ).fetchone()
        return int(row["cnt"])


def count_revoked_votes(giveaway_id: Optional[int] = None) -> int:
    with _LOCK:
        if giveaway_id is not None:
            row = _conn().execute(
                "SELECT COUNT(*) AS cnt FROM votes WHERE giveaway_id = ? AND status = 'revoked'",
                (int(giveaway_id),),
            ).fetchone()
        else:
            row = _conn().execute(
                "SELECT COUNT(*) AS cnt FROM votes WHERE status = 'revoked'"
            ).fetchone()
        return int(row["cnt"])


# ==================== Stats ====================

def get_global_stats() -> dict[str, int]:
    with _LOCK:
        c = _conn()
        total_users = int(c.execute("SELECT COUNT(*) FROM users").fetchone()[0])
        paid_users = int(c.execute("SELECT COUNT(*) FROM users WHERE plan != 'free'").fetchone()[0])
        active_gw = int(c.execute("SELECT COUNT(*) FROM giveaways WHERE status IN ('active', 'paused')").fetchone()[0])
        ended_gw = int(c.execute("SELECT COUNT(*) FROM giveaways WHERE status = 'ended'").fetchone()[0])
        total_votes = int(c.execute("SELECT COUNT(*) FROM votes WHERE COALESCE(status, 'valid') = 'valid'").fetchone()[0])
        revoked_votes = int(c.execute("SELECT COUNT(*) FROM votes WHERE status = 'revoked'").fetchone()[0])
        verified_users = int(c.execute("SELECT COUNT(*) FROM users WHERE bot_verified = 1").fetchone()[0])
        pending_orders = int(
            c.execute("SELECT COUNT(*) FROM membership_orders WHERE status = 'pending'").fetchone()[0]
        )
        return {
            "total_users": total_users,
            "paid_users": paid_users,
            "verified_users": verified_users,
            "active_gw": active_gw,
            "ended_gw": ended_gw,
            "total_votes": total_votes,
            "revoked_votes": revoked_votes,
            "pending_orders": pending_orders,
        }


async def run_db(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)
