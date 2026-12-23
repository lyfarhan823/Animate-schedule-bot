"""Reusable per-admin sticker management and safe delayed delivery."""

from __future__ import annotations

import logging
from typing import Optional

from telegram import Bot, Message, Update
from telegram.constants import ParseMode
from telegram.error import RetryAfter, TelegramError
from telegram.ext import ContextTypes

from admin import require_admin
from database import Database

logger = logging.getLogger(__name__)


def extract_sticker_info(message: Optional[Message]) -> Optional[tuple[str, str]]:
    """Return (file_id, sticker_type) from a message containing a Telegram sticker."""
    if message is None or not message.sticker:
        return None
    sticker = message.sticker
    if getattr(sticker, "is_video", False):
        sticker_type = "video"
    elif getattr(sticker, "is_animated", False):
        sticker_type = "animated"
    else:
        sticker_type = "regular"
    return sticker.file_id, sticker_type


async def _save_sticker_common(update: Update, context: ContextTypes.DEFAULT_TYPE, replacing: bool) -> None:
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    target = message.reply_to_message or message
    info = extract_sticker_info(target)
    if not info:
        cmd = "/changesticker" if replacing else "/savesticker"
        await message.reply_text(
            f"Send a Telegram sticker first, then reply to it with <code>{cmd}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    file_id, sticker_type = info
    db.set_sticker(admin_id=user.id, file_id=file_id, sticker_type=sticker_type)
    action = "updated" if replacing else "saved"
    await message.reply_text(
        f"✅ Reusable {sticker_type} sticker {action}. "
        "It will be sent 60 seconds after each successful schedule post."
    )


@require_admin
async def cmd_savesticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /savesticker (reply to a sticker)."""
    await _save_sticker_common(update, context, replacing=False)


@require_admin
async def cmd_changesticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /changesticker (reply to a sticker)."""
    await _save_sticker_common(update, context, replacing=True)


@require_admin
async def cmd_deletesticker(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /deletesticker."""
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    deleted = db.delete_sticker(admin_id=user.id)
    if deleted:
        await message.reply_text("🗑️ Your saved sticker has been deleted.")
    else:
        await message.reply_text("ℹ️ You don't have a saved sticker right now.")


async def deliver_sticker_job(bot: Bot, db: Database, job_id: int) -> bool:
    """Atomically claim and send a persisted sticker job."""
    job = db.claim_sticker_job(job_id)
    if job is None:
        logger.debug("Sticker job %d already claimed or not pending; skipping.", job_id)
        return False

    channel_id = int(job["channel_id"])
    sticker_file_id = str(job["sticker_file_id"])

    try:
        await bot.send_sticker(chat_id=channel_id, sticker=sticker_file_id)
        db.mark_sticker_job(job_id, status="sent")
        logger.info("Sent delayed sticker job=%d to channel=%s", job_id, channel_id)
        return True
    except RetryAfter as exc:
        logger.warning(
            "Telegram RetryAfter (%ss) while sending sticker job=%d to channel=%s",
            exc.retry_after,
            job_id,
            channel_id,
        )
        db.mark_sticker_job(job_id, status="pending", last_error=f"RetryAfter: {exc.retry_after}s")
        raise
    except TelegramError as exc:
        err_msg = str(exc)
        logger.error("Failed to send sticker job=%d to channel=%s: %s", job_id, channel_id, err_msg)
        db.mark_sticker_job(job_id, status="failed", last_error=err_msg)
        db.log_error("sticker", f"Sticker delivery failed for channel {channel_id}", details=err_msg)
        return False
