"""Automatic Telegram BotCommand menu registration via setMyCommands."""

from __future__ import annotations

import logging

from telegram import Bot, BotCommand, BotCommandScopeChat, BotCommandScopeDefault
from telegram.error import TelegramError

from database import Database

logger = logging.getLogger(__name__)

PUBLIC_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Check bot access and overview"),
    BotCommand("help", "Show available commands"),
]

ADMIN_COMMANDS: list[BotCommand] = [
    BotCommand("start", "Open bot overview"),
    BotCommand("addchannel", "Connect a Telegram channel"),
    BotCommand("removechannel", "Disconnect a Telegram channel"),
    BotCommand("channels", "List connected channels"),
    BotCommand("saveposter", "Save reusable schedule poster"),
    BotCommand("changeposter", "Replace saved poster"),
    BotCommand("deleteposter", "Delete saved poster"),
    BotCommand("savesticker", "Save reusable follow-up sticker"),
    BotCommand("changesticker", "Replace saved sticker"),
    BotCommand("deletesticker", "Delete saved sticker"),
    BotCommand("today", "Preview today's anime schedule"),
    BotCommand("postnow", "Post today's schedule immediately"),
    BotCommand("status", "View your bot status & settings"),
    BotCommand("help", "Show available commands"),
]

OWNER_COMMANDS: list[BotCommand] = ADMIN_COMMANDS + [
    BotCommand("addadmin", "Approve a new admin by user ID"),
    BotCommand("removeadmin", "Remove an admin by user ID"),
    BotCommand("admins", "List owner and active admins"),
    BotCommand("stats", "View global bot statistics"),
]


async def register_all_menus(bot: Bot, db: Database) -> None:
    """Register default commands and per-user scoped commands on startup."""
    try:
        await bot.set_my_commands(PUBLIC_COMMANDS, scope=BotCommandScopeDefault())
        logger.info("Registered default public command menu.")
    except TelegramError as exc:
        logger.warning("Failed to set default bot commands: %s", exc)

    for admin in db.list_admins(include_owner=True):
        await sync_user_menu(bot, db, int(admin["user_id"]))


async def sync_user_menu(bot: Bot, db: Database, user_id: int) -> None:
    """Update a single user's Telegram command menu to match their current role."""
    try:
        scope = BotCommandScopeChat(chat_id=user_id)
        if db.is_owner(user_id):
            await bot.set_my_commands(OWNER_COMMANDS, scope=scope)
        elif db.is_authorized(user_id):
            await bot.set_my_commands(ADMIN_COMMANDS, scope=scope)
        else:
            await bot.set_my_commands(PUBLIC_COMMANDS, scope=scope)
    except TelegramError as exc:
        # Telegram returns BadRequest if the user has never started a chat with the bot yet.
        logger.debug("Could not sync command menu for user %s: %s", user_id, exc)
