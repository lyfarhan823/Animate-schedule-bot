"""Reusable per-admin poster system storing Telegram photo file_id values."""

from __future__ import annotations

import logging
from typing import Optional

from telegram import Message, Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from admin import require_admin
from database import Database

logger = logging.getLogger(__name__)


def extract_best_photo_file_id(message: Optional[Message]) -> Optional[str]:
    """Return the highest-resolution Telegram photo file_id from a message."""
    if message is None or not message.photo:
        return None
    return message.photo[-1].file_id


async def _save_poster_common(update: Update, context: ContextTypes.DEFAULT_TYPE, replacing: bool) -> None:
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    target = message.reply_to_message or message
    file_id = extract_best_photo_file_id(target)
    if not file_id:
        cmd = "/changeposter" if replacing else "/saveposter"
        await message.reply_text(
            f"Send a photo first, then reply to that photo with <code>{cmd}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    db.set_poster(admin_id=user.id, file_id=file_id)
    action = "updated" if replacing else "saved"
    await message.reply_text(
        f"✅ Reusable poster {action}. It will be attached to your daily schedule posts."
    )


@require_admin
async def cmd_saveposter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /saveposter (reply to a photo)."""
    await _save_poster_common(update, context, replacing=False)


@require_admin
async def cmd_changeposter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /changeposter (reply to a photo)."""
    await _save_poster_common(update, context, replacing=True)


@require_admin
async def cmd_deleteposter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /deleteposter."""
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    deleted = db.delete_poster(admin_id=user.id)
    if deleted:
        await message.reply_text("🗑️ Your saved poster has been deleted.")
    else:
        await message.reply_text("ℹ️ You don't have a saved poster right now.")
