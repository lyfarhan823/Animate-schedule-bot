# Anime Daily Schedule Auto Poster Bot

A production-ready Telegram bot built with Python 3.11+, `python-telegram-bot`, `APScheduler`, `BeautifulSoup4`, and SQLite. It fetches the daily anime airing schedule, formats it in your exact decorative Unicode HTML template, posts it with a reusable saved poster across multiple channels for independent admins, and sends a saved follow-up sticker 60 seconds after each successful schedule post.

## Important Note on Source Website Inspection

The live HTML of `https://hindianimeszone.com/schedule.html` could **not** be directly inspected during build because outbound browsing/network access was blocked in the build environment.

To stay reliable instead of guessing brittle selectors:
- `scraper.py` supports configurable CSS selector environment variables (`SCRAPER_DAY_SELECTOR`, `SCRAPER_ITEM_SELECTOR`, `SCRAPER_TITLE_SELECTOR`, `SCRAPER_SEASON_SELECTOR`, `SCRAPER_EPISODE_SELECTOR`).
- It falls back across semantic parsing strategies (embedded JSON-LD, weekday container attributes/IDs/classes, and heading + sibling sections).
- If parsing fails or returns no entries, it raises a clear diagnostic error containing the page title and sample headings—never publishing an empty or broken schedule.

After deploying, run `/today` in Telegram to verify the live scrape. If the site uses custom markup or JavaScript rendering, set the `SCRAPER_*_SELECTOR` env vars to match the live DOM.

## Exact Caption Format

```text
╭━━━━━━━━━━━━━━━━━━━━━╮
━━〔 WEDNESDAY 〕━━
╰━━━━━━━━━━━━━━━━━━━━━╯
│
๏ The Detective Is Already Dead
└ ‣ S02 • E09
│
๏ Naruto Shippuden
└ ‣ S19 • E06-07
└─────────────────────
```

HTML special characters (`&`, `<`, `>`) are properly escaped with `html.escape`, long titles are gracefully truncated to fit Telegram's 1024-character photo caption limit, and duplicate or empty entries are filtered out.

## Features

- **Multi-user Owner & Admin system** with strict SQLite-backed per-admin isolation.
- **Multi-channel posting** with permission checks (`Post Messages`) before adding a channel.
- **Reusable poster system** storing only Telegram `file_id` (no re-uploading).
- **Delayed sticker follow-up** sent exactly 60 seconds after each successful schedule post, persisted in SQLite (`pending_sticker_jobs`) and recovered automatically on restart.
- **Daily IST scheduler** defaulting to `09:00 Asia/Kolkata` with duplicate daily post protection.
- **Automatic Telegram menu registration** via `setMyCommands` (default public scope + per-chat owner/admin scopes) updated immediately when admins are added or removed.
- **Secret-safe centralized logging** that automatically redacts `BOT_TOKEN` from logs.
- **Persistent disk validation** at startup (refuses to silently fall back to temporary storage if `/var/data` is unavailable or read-only).

## Project Structure

```text
anime-schedule-bot/
├── bot.py              # Entry point, handlers, lifecycle hooks
├── config.py           # Env validation, DB path check, secret-safe logging
├── database.py         # SQLite WAL DB, migrations, transactions, scoping
├── scraper.py          # Configurable HTML scraper & exact caption formatter
├── scheduler.py        # APScheduler daily IST cron & sticker recovery
├── poster.py           # /saveposter, /changeposter, /deleteposter
├── sticker.py          # /savesticker, /changesticker, /deletesticker & delivery
├── admin.py            # Role decorators & owner commands
├── channels.py         # /addchannel, /removechannel, /channels + permissions
├── menu.py             # Automatic setMyCommands registration
├── tests/
│   ├── __init__.py
│   └── test_bot.py     # Unit tests (pytest / unittest)
├── requirements.txt
├── render.yaml
├── Procfile
├── .env.example
├── .gitignore
└── README.md
```

## Bot Commands

### Public
- `/start` — Check access status and show your Telegram user ID
- `/help` — Display role-appropriate commands

### Owner Only
- `/addadmin USER_ID` — Approve a new admin
- `/removeadmin USER_ID` — Remove an admin (owner cannot be removed)
- `/admins` — List owner and active admins
- `/stats` — View global bot statistics

### Admin (and Owner)
- `/addchannel @channel_or_id` — Connect a channel (also works by replying to a forwarded message from the channel)
- `/removechannel @channel_or_id` — Disconnect a channel
- `/channels` — List your connected channels
- `/saveposter` — Reply to a photo to save your reusable poster
- `/changeposter` — Reply to a photo to replace your poster
- `/deleteposter` — Delete your saved poster
- `/savesticker` — Reply to a regular, animated, or video sticker to save it
- `/changesticker` — Reply to a sticker to replace your saved sticker
- `/deletesticker` — Delete your saved sticker
- `/today` — Preview today's scraped anime schedule
- `/postnow` — Publish today's schedule to your connected channels immediately
- `/status` — View your channels, poster, sticker, schedule time, and last post

## Local Setup

1. Install Python 3.11+.
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` and fill in `BOT_TOKEN`, `OWNER_ID`, and a writable local `DATABASE_PATH` (e.g., `./data/anime_schedule.db`).
4. Run unit tests:
   ```bash
   pytest -v
   ```
5. Start the bot:
   ```bash
   python bot.py
   ```

## Step-by-Step Deployment on GitHub & Render

### 1. Push Code to GitHub
1. Create a **private** GitHub repository (e.g., `anime-schedule-bot`).
2. Extract the project and push it:
   ```bash
   git init
   git add .
   git commit -m "Initial commit: Anime Daily Schedule Auto Poster Bot"
   git branch -M main
   git remote add origin https://github.com/<your-username>/anime-schedule-bot.git
   git push -u origin main
   ```
   Confirm `.env` and `*.db` are **not** committed (`.gitignore` excludes them).

### 2. Deploy as a Render Background Worker
1. Log in to [Render](https://render.com) and click **New + → Blueprint** (recommended, uses `render.yaml`) or **New + → Background Worker**.
2. Connect your GitHub repository.
3. Verify the worker configuration:
   - **Service Type:** Background Worker
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python bot.py`
4. Attach a **Persistent Disk** (paid Render plan required for disks):
   - **Mount Path:** `/var/data`
   - **Size:** `1 GB`
5. Set the required Environment Variables in Render Dashboard:
   - `BOT_TOKEN` — From `@BotFather`
   - `OWNER_ID` — Your numeric Telegram user ID (send `/start` to `@userinfobot` or check BotFather)
   - `TIMEZONE` — `Asia/Kolkata`
   - `POST_HOUR` — `9`
   - `POST_MINUTE` — `0`
   - `SCHEDULE_URL` — `https://hindianimeszone.com/schedule.html`
   - `DATABASE_PATH` — `/var/data/anime_schedule.db`
   - `REQUEST_TIMEOUT` — `30`
   - `LOG_LEVEL` — `INFO`
6. Click **Deploy** and check the logs for:
   - `Database initialized successfully at /var/data/anime_schedule.db`
   - `Registered default public command menu.`
   - `Scheduler started: daily job at 09:00 Asia/Kolkata`

### 3. First-Time Bot Setup in Telegram
1. Open your bot in Telegram and send `/start`.
2. Add the bot as an **Administrator** with **Post Messages** permission in each target channel.
3. Connect each channel using `/addchannel @yourchannel` (or `/addchannel -100...`).
4. Send a poster image and reply to it with `/saveposter`.
5. Send a sticker and reply to it with `/savesticker`.
6. Run `/today` to test scraping & caption formatting.
7. Run `/postnow` to test posting the poster + caption followed by the sticker 60 seconds later.

## Troubleshooting

- **Startup error about `/var/data` not writable:** Verify the Render Persistent Disk is attached with exact mount path `/var/data`. The bot intentionally refuses to start on ephemeral storage to protect your admin/channel data.
- **Scraper error in `/today`:** Inspect the actual HTML of `https://hindianimeszone.com/schedule.html` in your browser DevTools and configure `SCRAPER_DAY_SELECTOR`, `SCRAPER_ITEM_SELECTOR`, `SCRAPER_TITLE_SELECTOR`, `SCRAPER_SEASON_SELECTOR`, and `SCRAPER_EPISODE_SELECTOR`.
- **Bot cannot post to channel:** Ensure the bot is an **Admin** in the channel with **Post Messages** enabled.
