# VOTING VOTE — Telegram Giveaway & Voting Bot (with Membership)

Complete `aiogram 3` + SQLite Telegram voting bot inspired by `@RVNVOTEBOT`, featuring colored inline buttons, live channel voting cards, candidate self-join deep links, anti-fake force-join verification, auto-end winner announcements, CSV vote exports, UPI QR Membership plans, and a full `/admin` panel.

## Features
- **Exact Welcome UI**: Banner photo, styled welcome message, colored buttons (`CREATE GIVEAWAY`, `CONNECT`, `MY GIVEAWAYS`, `PROFILE`, `HELP`, `END GIVEAWAY`, `UPDATES`, `MEMBERSHIP`).
- **Live Channel Voting**: Connect any channel where the bot is Admin; every approved candidate gets a live-updating `Vote (N)` card with rate-limit debounce.
- **Anti-Fake Protection**: Atomic single-vote or 1-vote-per-day constraint + required channel force-join verification before voting.
- **Candidate Join Links**: Share deep links (`?start=join_CODE`) so participants can submit their own entries for owner approval.
- **Auto-End & Winners**: Set timers (`6h`, `12h`, `1d`, `3d`, `7d`) or end manually to announce Top-N winners automatically.
- **Membership System**: `FREE`, `SILVER (7d)`, `PRO (30d)`, and `VIP (Lifetime)` plans with UPI QR generation, UTR/screenshot proof submission, 1-tap Admin Approval, expiry reminders, and automatic downgrade.
- **Admin Panel (`/admin`)**: Stats, pending payment approvals, user search & manual plan grant/ban, live plan price editor, UPI/QR settings, welcome banner upload, global force-join, broadcast, and maintenance toggle.

## Quick Setup
1. Copy `.env.example` to `.env` and fill in `BOT_TOKEN` and `ADMIN_IDS`.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Run:
   ```bash
   python bot.py
   ```
4. Send `/admin` to your bot to upload your Welcome Banner, set your UPI ID / QR, and customize Plan Prices.

## Deploy on Railway
1. Push the `voting_bot` folder to a GitHub repo.
2. Create a new Railway service from that repo.
3. Add environment variables (`BOT_TOKEN`, `ADMIN_IDS`, `UPI_ID`, `UPDATES_URL`, `SUPPORT_URL`).
4. Attach a **Volume** mounted at `/data` so your SQLite database persists across redeploys.
