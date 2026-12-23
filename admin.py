"""Owner and admin authorization helpers and Telegram command handlers."""

from __future__ import annotations

import html
import logging
from functools import wraps
from typing import Awaitable, Callable, Optional

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from config import Settings
from database import Database
from menu import sync_user_menu

logger = logging.getLogger(__name__)

HandlerFunc = Callable[[Update, ContextTypes.DEFAULT_TYPE], Awaitable[None]]


def parse_telegram_user_id(raw: str) -> Optional[int]:
    """Validate and parse a positive integer Telegram user ID."""
    cleaned = (raw or "").strip()
    if not cleaned or not cleaned.isdigit():
        return None
    user_id = int(cleaned)
    return user_id if user_id > 0 else None


def require_owner(func: HandlerFunc) -> HandlerFunc:
    """Decorator enforcing that only the bot owner can invoke a handler."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        db: Database = context.bot_data["db"]
        if not user or not db.is_owner(user.id):
            if update.effective_message:
                await update.effective_message.reply_text("⛔ Owner access required.")
            return
        return await func(update, context)

    return wrapper


def require_admin(func: HandlerFunc) -> HandlerFunc:
    """Decorator enforcing that only approved admins or the owner can invoke a handler."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        db: Database = context.bot_data["db"]
        if not user or not db.is_authorized(user.id):
            if update.effective_message:
                await update.effective_message.reply_text(
                    "⛔ You are not authorized to use this bot. Contact the bot owner."
                )
            return
        return await func(update, context)

    return wrapper


@require_owner
async def cmd_addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /addadmin USER_ID."""
    db: Database = context.bot_data["db"]
    message = update.effective_message
    owner = update.effective_user
    if not message or not owner:
        return

    if not context.args or len(context.args) != 1:
        await message.reply_text("Usage: <code>/addadmin USER_ID</code>", parse_mode=ParseMode.HTML)
        return

    target_id = parse_telegram_user_id(context.args[0])
    if target_id is None:
        await message.reply_text("Invalid Telegram USER_ID. Please provide a positive integer.")
        return

    if db.is_owner(target_id):
        await message.reply_text("That user is already the bot owner.")
        return

    username: Optional[str] = None
    full_name: Optional[str] = None
    try:
        chat = await context.bot.get_chat(target_id)
        username = getattr(chat, "username", None)
        full_name = getattr(chat, "full_name", None)
    except Exception:
        # User may not have started the bot yet; still store ID cleanly.
        pass

    added = db.add_admin(target_id, added_by=owner.id, username=username, full_name=full_name)
    await sync_user_menu(context.bot, db, target_id)

    if added:
        await message.reply_text(
            f"✅ Admin added: <code>{target_id}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await message.reply_text(
            f"ℹ️ User <code>{target_id}</code> is already an active admin.",
            parse_mode=ParseMode.HTML,
        )


@require_owner
async def cmd_removeadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /removeadmin USER_ID."""
    db: Database = context.bot_data["db"]
    message = update.effective_message
    if not message:
        return

    if not context.args or len(context.args) != 1:
        await message.reply_text("Usage: <code>/removeadmin USER_ID</code>", parse_mode=ParseMode.HTML)
        return

    target_id = parse_telegram_user_id(context.args[0])
    if target_id is None:
        await message.reply_text("Invalid Telegram USER_ID. Please provide a positive integer.")
        return

    success, reason = db.remove_admin(target_id)
    if success:
        await sync_user_menu(context.bot, db, target_id)
        await message.reply_text(
            f"✅ Admin removed: <code>{target_id}</code>",
            parse_mode=ParseMode.HTML,
        )
    elif reason == "cannot_remove_owner":
        await message.reply_text("⛔ The bot owner cannot be removed.")
    elif reason == "already_inactive":
        await message.reply_text(f"ℹ️ User <code>{target_id}</code> is already inactive.", parse_mode=ParseMode.HTML)
    else:
        await message.reply_text(f"ℹ️ Admin not found: <code>{target_id}</code>", parse_mode=ParseMode.HTML)


@require_owner
async def cmd_admins(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /admins."""
    db: Database = context.bot_data["db"]
    message = update.effective_message
    if not message:
        return

    admins = db.list_admins(include_owner=True)
    lines = ["<b>Authorized Users</b>"]
    for row in admins:
        role_label = "OWNER" if row["role"] == "owner" else "ADMIN"
        name = html.escape(row.get("full_name") or row.get("username") or "Unknown")
        lines.append(f"• [{role_label}] <code>{row['user_id']}</code> — {name}")
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


@require_owner
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner command: /stats."""
    db: Database = context.bot_data["db"]
    settings: Settings = context.bot_data["settings"]
    message = update.effective_message
    if not message:
        return

    stats = db.get_stats()
    text = (
        "<b>Bot Statistics</b>\n"
        f"• Active Admins: <code>{stats['admins']}</code>\n"
        f"• Connected Channels: <code>{stats['channels']}</code>\n"
        f"• Posts Sent: <code>{stats['posts_sent']}</code>\n"
        f"• Posts Failed: <code>{stats['posts_failed']}</code>\n"
        f"• Pending Sticker Jobs: <code>{stats['pending_stickers']}</code>\n"
        f"• Logged Errors: <code>{stats['errors']}</code>\n"
        f"• Schedule Time: <code>{settings.post_hour:02d}:{settings.post_minute:02d} {html.escape(settings.timezone_name)}</code>"
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML)
