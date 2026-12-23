"""Multi-channel registration, permission verification, and per-admin management."""

from __future__ import annotations

import html
import logging
from typing import Optional

from telegram import Bot, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from admin import require_admin
from database import Database

logger = logging.getLogger(__name__)


def parse_channel_identifier(raw: str) -> Optional[str | int]:
    """Parse a Telegram channel username (@channel) or numeric ID (-100...)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("https://t.me/") or cleaned.startswith("http://t.me/"):
        slug = cleaned.split("t.me/", 1)[1].strip("/").split("?")[0]
        if slug and not slug.startswith("+"):
            return f"@{slug}"
        return None
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    if cleaned.startswith("@") and len(cleaned) >= 5:
        return cleaned
    return None


async def verify_bot_can_post(bot: Bot, chat_identifier: str | int) -> tuple[bool, str, Optional[dict]]:
    """Verify the bot can access the channel and has permission to post messages."""
    try:
        chat = await bot.get_chat(chat_identifier)
    except TelegramError as exc:
        return False, f"Cannot access channel: {exc}", None

    if chat.type != ChatType.CHANNEL:
        return False, "The specified chat is not a Telegram channel.", None

    try:
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
    except TelegramError as exc:
        return False, f"Could not verify bot permissions in channel: {exc}", None

    if member.status == ChatMemberStatus.OWNER:
        can_post = True
    elif member.status == ChatMemberStatus.ADMINISTRATOR:
        can_post = bool(getattr(member, "can_post_messages", False))
    else:
        can_post = False

    if not can_post:
        return (
            False,
            "Bot must be an administrator in the channel with 'Post Messages' permission.",
            None,
        )

    info = {
        "chat_id": int(chat.id),
        "username": f"@{chat.username}" if chat.username else None,
        "title": chat.title or str(chat.id),
    }
    return True, "ok", info


@require_admin
async def cmd_addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /addchannel @channel_or_id (or reply to a forwarded channel message)."""
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    identifier: Optional[str | int] = None
    if context.args:
        identifier = parse_channel_identifier(context.args[0])
    elif message.reply_to_message:
        origin = getattr(message.reply_to_message, "forward_origin", None)
        if origin is not None and getattr(origin, "chat", None) is not None:
            identifier = int(origin.chat.id)
        else:
            fwd_chat = getattr(message.reply_to_message, "forward_from_chat", None)
            if fwd_chat is not None:
                identifier = int(fwd_chat.id)

    if identifier is None:
        await message.reply_text(
            "Usage: <code>/addchannel @yourchannel</code> or <code>/addchannel -1001234567890</code>\n"
            "You can also reply to a forwarded message from the channel with <code>/addchannel</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    ok, reason, info = await verify_bot_can_post(context.bot, identifier)
    if not ok or info is None:
        await message.reply_text(f"❌ {html.escape(reason)}", parse_mode=ParseMode.HTML)
        return

    added = db.add_channel(
        admin_id=user.id,
        chat_id=info["chat_id"],
        username=info["username"],
        title=info["title"],
    )
    label = html.escape(info["title"])
    handle = f" ({html.escape(info['username'])})" if info["username"] else ""
    if added:
        await message.reply_text(
            f"✅ Channel connected: <b>{label}</b>{handle}\nID: <code>{info['chat_id']}</code>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await message.reply_text(
            f"ℹ️ Channel updated: <b>{label}</b>{handle}\nID: <code>{info['chat_id']}</code>",
            parse_mode=ParseMode.HTML,
        )


@require_admin
async def cmd_removechannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /removechannel @channel_or_id."""
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    if not context.args:
        await message.reply_text(
            "Usage: <code>/removechannel @yourchannel</code> or <code>/removechannel -1001234567890</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    identifier = parse_channel_identifier(context.args[0]) or context.args[0].strip()
    removed = db.remove_channel(admin_id=user.id, identifier=identifier)
    if not removed:
        await message.reply_text("ℹ️ Channel not found in your connected channels.")
        return

    title = html.escape(removed.get("title") or str(removed["chat_id"]))
    await message.reply_text(
        f"✅ Channel removed: <b>{title}</b> (<code>{removed['chat_id']}</code>)",
        parse_mode=ParseMode.HTML,
    )


@require_admin
async def cmd_channels(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin command: /channels."""
    db: Database = context.bot_data["db"]
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return

    channels = db.list_channels(admin_id=user.id)
    if not channels:
        await message.reply_text(
            "You have no connected channels yet.\nUse <code>/addchannel @yourchannel</code> to add one.",
            parse_mode=ParseMode.HTML,
        )
        return

    lines = ["<b>Your Connected Channels</b>"]
    for idx, ch in enumerate(channels, start=1):
        title = html.escape(ch.get("title") or "Untitled")
        username = f" ({html.escape(ch['username'])})" if ch.get("username") else ""
        lines.append(f"{idx}. <b>{title}</b>{username} — <code>{ch['chat_id']}</code>")
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
