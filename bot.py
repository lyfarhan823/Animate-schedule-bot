"""Main entry point for the Anime Daily Schedule Auto Poster Telegram Bot."""

from __future__ import annotations

import html
import logging
import sys
from typing import Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, ApplicationBuilder, CommandHandler, ContextTypes

from admin import cmd_addadmin, cmd_admins, cmd_removeadmin, cmd_stats, require_admin
from channels import cmd_addchannel, cmd_channels, cmd_removechannel
from config import ConfigError, Settings, configure_logging, load_settings
from database import Database
from menu import register_all_menus, sync_user_menu
from poster import cmd_changeposter, cmd_deleteposter, cmd_saveposter
from scheduler import ScheduleService
from scraper import ScheduleScraper, ScraperError
from sticker import cmd_changesticker, cmd_deletesticker, cmd_savesticker

logger = logging.getLogger("anime_schedule_bot")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Public/admin /start command."""
    db: Database = context.bot_data["db"]
    settings: Settings = context.bot_data["settings"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    await sync_user_menu(context.bot, db, user.id)

    if db.is_owner(user.id):
        role_text = "Owner"
    elif db.is_authorized(user.id):
        role_text = "Admin"
    else:
        await message.reply_text(
            "👋 Welcome to the Anime Daily Schedule Auto Poster Bot.\n\n"
            f"Your Telegram ID: <code>{user.id}</code>\n"
            "You are not approved as an admin yet. Ask the bot owner to approve your ID.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.reply_text(
        f"👋 Welcome, <b>{html.escape(role_text)}</b>!\n\n"
        f"Daily auto-post time: <code>{settings.post_hour:02d}:{settings.post_minute:02d} {html.escape(settings.timezone_name)}</code>\n"
        "Use /help to view all commands available to your role.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show role-appropriate help text."""
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if not db.is_authorized(user.id):
        await message.reply_text(
            "<b>Public Commands</b>\n"
            "• /start — Show your Telegram ID and access status\n"
            "• /help — Show this help message",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = [
        "<b>Admin Commands</b>",
        "• /addchannel — Connect a channel (<code>@username</code> or ID)",
        "• /removechannel — Disconnect a channel",
        "• /channels — List your connected channels",
        "• /saveposter — Reply to a photo to save your reusable poster",
        "• /changeposter — Reply to a photo to replace your poster",
        "• /deleteposter — Remove your saved poster",
        "• /savesticker — Reply to a sticker to save your +60s follow-up sticker",
        "• /changesticker — Reply to a sticker to replace your saved sticker",
        "• /deletesticker — Remove your saved sticker",
        "• /today — Fetch & preview today's schedule",
        "• /postnow — Post today's schedule to your channels now",
        "• /status — View your channels, poster, sticker & last post status",
    ]
    if db.is_owner(user.id):
        lines.extend(
            [
                "",
                "<b>Owner Commands</b>",
                "• /addadmin <code>USER_ID</code> — Approve an admin",
                "• /removeadmin <code>USER_ID</code> — Remove an admin",
                "• /admins — List owner & active admins",
                "• /stats — View global bot statistics",
            ]
        )
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


@require_admin
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Preview today's scraped and formatted anime schedule."""
    service: ScheduleService = context.bot_data["schedule_service"]
    message = update.effective_message
    if not message:
        return

    status_msg = await message.reply_text("⏳ Fetching today's anime schedule...")
    try:
        schedule_date, weekday, entries, caption = await service.fetch_today_schedule()
    except ScraperError as exc:
        await status_msg.edit_text(
            f"❌ Failed to fetch/parse schedule:\n<code>{html.escape(str(exc)[:3500])}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await status_msg.edit_text(
        f"{caption}\n\n<i>Preview for {html.escape(weekday)} ({schedule_date}) • {len(entries)} entries</i>",
        parse_mode=ParseMode.HTML,
    )


@require_admin
async def cmd_postnow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Manually publish today's schedule to all of the invoking admin's connected channels."""
    db: Database = context.bot_data["db"]
    service: ScheduleService = context.bot_data["schedule_service"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    channels = db.list_channels(user.id)
    if not channels:
        await message.reply_text(
            "You have no connected channels. Add one first with <code>/addchannel @yourchannel</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    status_msg = await message.reply_text("⏳ Fetching today's schedule and posting to your channels...")
    try:
        schedule_date, weekday, entries, caption = await service.fetch_today_schedule()
    except ScraperError as exc:
        await status_msg.edit_text(
            f"❌ Schedule fetch failed; nothing was posted:\n<code>{html.escape(str(exc)[:3500])}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    result = await service.post_for_admin(
        admin_id=user.id,
        schedule_date=schedule_date,
        weekday=weekday,
        entries_count=len(entries),
        caption=caption,
        post_type="manual",
        skip_if_already_sent=False,
    )
    await status_msg.edit_text(
        "<b>Manual Post Complete</b>\n"
        f"• Date: <code>{schedule_date}</code> ({html.escape(weekday)})\n"
        f"• Entries: <code>{len(entries)}</code>\n"
        f"• Sent: <code>{result['sent']}</code>\n"
        f"• Failed: <code>{result['failed']}</code>\n"
        f"• Stickers queued (+{service.settings.sticker_delay_seconds}s): <code>{result['stickers_queued']}</code>",
        parse_mode=ParseMode.HTML,
    )


@require_admin
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show independent status and settings for the invoking admin."""
    db: Database = context.bot_data["db"]
    settings: Settings = context.bot_data["settings"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    channels = db.list_channels(user.id)
    user_settings = db.get_admin_settings(user.id)
    last_post = db.get_last_post_for_admin(user.id)

    poster_state = "Saved ✅" if user_settings.get("poster_file_id") else "Not set ❌"
    sticker_state = (
        f"Saved ({user_settings.get('sticker_type') or 'regular'}) ✅"
        if user_settings.get("sticker_file_id")
        else "Not set ❌"
    )
    if last_post:
        last_post_text = (
            f"{last_post['schedule_date']} ({last_post['post_type']}) — "
            f"{last_post['status'].upper()}"
        )
    else:
        last_post_text = "No posts yet"

    text = (
        "<b>Your Bot Status</b>\n"
        f"• Connected Channels: <code>{len(channels)}</code>\n"
        f"• Reusable Poster: {poster_state}\n"
        f"• Follow-up Sticker (+{settings.sticker_delay_seconds}s): {sticker_state}\n"
        f"• Daily Schedule Time: <code>{settings.post_hour:02d}:{settings.post_minute:02d} {html.escape(settings.timezone_name)}</code>\n"
        f"• Last Post: <code>{html.escape(last_post_text)}</code>"
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Global Telegram error handler (never logs BOT_TOKEN)."""
    db: Optional[Database] = context.bot_data.get("db")
    err = context.error
    logger.exception("Unhandled exception while processing update: %s", err)
    if db is not None:
        db.log_error("telegram", "Unhandled update exception", details=str(err))


async def post_init(application: Application) -> None:
    """Initialize Telegram command menus and start APScheduler after bot connects."""
    db: Database = application.bot_data["db"]
    service: ScheduleService = application.bot_data["schedule_service"]
    await register_all_menus(application.bot, db)
    service.start()


async def post_shutdown(application: Application) -> None:
    """Gracefully stop scheduler and close SQLite connections."""
    service: Optional[ScheduleService] = application.bot_data.get("schedule_service")
    db: Optional[Database] = application.bot_data.get("db")
    if service is not None:
        service.shutdown()
    if db is not None:
        db.close()


def build_application(settings: Settings) -> Application:
    """Construct and wire the python-telegram-bot Application."""
    db = Database(settings.database_path)
    db.initialize(owner_id=settings.owner_id)

    scraper = ScheduleScraper(
        url=settings.schedule_url,
        timeout=settings.request_timeout,
        max_retries=settings.scraper_retries,
        selectors=settings.selectors,
    )

    app = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    schedule_service = ScheduleService(
        bot=app.bot,
        db=db,
        scraper=scraper,
        settings=settings,
    )

    app.bot_data["settings"] = settings
    app.bot_data["db"] = db
    app.bot_data["scraper"] = scraper
    app.bot_data["schedule_service"] = schedule_service

    # Public / Shared
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))

    # Owner commands
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("removeadmin", cmd_removeadmin))
    app.add_handler(CommandHandler("admins", cmd_admins))
    app.add_handler(CommandHandler("stats", cmd_stats))

    # Admin commands
    app.add_handler(CommandHandler("addchannel", cmd_addchannel))
    app.add_handler(CommandHandler("removechannel", cmd_removechannel))
    app.add_handler(CommandHandler("channels", cmd_channels))
    app.add_handler(CommandHandler("saveposter", cmd_saveposter))
    app.add_handler(CommandHandler("changeposter", cmd_changeposter))
    app.add_handler(CommandHandler("deleteposter", cmd_deleteposter))
    app.add_handler(CommandHandler("savesticker", cmd_savesticker))
    app.add_handler(CommandHandler("changesticker", cmd_changesticker))
    app.add_handler(CommandHandler("deletesticker", cmd_deletesticker))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("postnow", cmd_postnow))
    app.add_handler(CommandHandler("status", cmd_status))

    app.add_error_handler(on_error)
    return app


def main() -> None:
    try:
        settings = load_settings(validate_storage=True)
    except ConfigError as exc:
        print(f"[STARTUP ERROR] {exc}", file=sys.stderr)
        sys.exit(1)

    configure_logging(log_level=settings.log_level, bot_token=settings.bot_token)
    logger.info(
        "Starting Anime Daily Schedule Auto Poster Bot (TZ=%s, Time=%02d:%02d, DB=%s)",
        settings.timezone_name,
        settings.post_hour,
        settings.post_minute,
        settings.database_path,
    )

    app = build_application(settings)
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
