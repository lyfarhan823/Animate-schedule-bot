"""Daily IST scheduler, posting pipeline with retries, and persistent sticker recovery."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import NetworkError, RetryAfter, TelegramError, TimedOut

from config import Settings
from database import Database
from scraper import AnimeEntry, ScheduleScraper, ScraperError, format_schedule_caption
from sticker import deliver_sticker_job

logger = logging.getLogger(__name__)


def current_date_and_weekday(tz_name: str) -> tuple[str, str]:
    """Return (YYYY-MM-DD, UPPERCASE_WEEKDAY) in the configured timezone."""
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo(tz_name))
    return now.strftime("%Y-%m-%d"), now.strftime("%A").upper()


async def send_schedule_with_retry(
    bot: Bot,
    channel_id: int,
    caption: str,
    poster_file_id: Optional[str],
    max_attempts: int = 3,
) -> int:
    """Send poster+caption (or text fallback if no poster saved) with exponential backoff."""
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            if poster_file_id:
                msg = await bot.send_photo(
                    chat_id=channel_id,
                    photo=poster_file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                )
            else:
                msg = await bot.send_message(
                    chat_id=channel_id,
                    text=caption,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            return int(msg.message_id)
        except RetryAfter as exc:
            last_exc = exc
            wait_seconds = min(float(exc.retry_after) + 1.0, 60.0)
            logger.warning(
                "RetryAfter on channel %s (attempt %d/%d); sleeping %.1fs",
                channel_id,
                attempt,
                max_attempts,
                wait_seconds,
            )
            await asyncio.sleep(wait_seconds)
        except (TimedOut, NetworkError) as exc:
            last_exc = exc
            if attempt < max_attempts:
                backoff = 2 ** (attempt - 1)
                logger.warning(
                    "Temporary network error on channel %s (attempt %d/%d): %s; retrying in %ds",
                    channel_id,
                    attempt,
                    max_attempts,
                    exc,
                    backoff,
                )
                await asyncio.sleep(backoff)
        except TelegramError:
            # Non-retryable Telegram error (e.g., forbidden, invalid chat_id, bad file_id)
            raise

    assert last_exc is not None
    raise last_exc


class ScheduleService:
    """Coordinates scraping, multi-admin posting, APScheduler jobs, and sticker recovery."""

    def __init__(
        self,
        bot: Bot,
        db: Database,
        scraper: ScheduleScraper,
        settings: Settings,
    ) -> None:
        self.bot = bot
        self.db = db
        self.scraper = scraper
        self.settings = settings
        self.scheduler = AsyncIOScheduler(timezone=settings.tzinfo)

    def start(self) -> None:
        """Start daily cron schedule and recover any persisted pending sticker jobs."""
        trigger = CronTrigger(
            hour=self.settings.post_hour,
            minute=self.settings.post_minute,
            timezone=self.settings.tzinfo,
        )
        self.scheduler.add_job(
            self.run_daily_job,
            trigger=trigger,
            id="daily_anime_schedule",
            replace_existing=True,
            misfire_grace_time=3600,
        )
        self.scheduler.start()
        self.recover_pending_stickers()
        logger.info(
            "Scheduler started: daily job at %02d:%02d %s",
            self.settings.post_hour,
            self.settings.post_minute,
            self.settings.timezone_name,
        )

    def shutdown(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("Scheduler stopped.")

    def recover_pending_stickers(self) -> int:
        """Re-enqueue persisted sticker jobs from SQLite after a restart."""
        reset_count = self.db.reset_stuck_sticker_jobs()
        if reset_count:
            logger.info("Reset %d stuck 'sending' sticker job(s) back to 'pending'.", reset_count)

        pending = self.db.get_pending_sticker_jobs()
        now_utc = datetime.now(timezone.utc)
        for job in pending:
            job_id = int(job["id"])
            try:
                run_at = datetime.fromisoformat(job["run_at"])
                if run_at.tzinfo is None:
                    run_at = run_at.replace(tzinfo=timezone.utc)
            except ValueError:
                run_at = now_utc + timedelta(seconds=5)

            if run_at <= now_utc:
                run_at = now_utc + timedelta(seconds=3)
            self._schedule_sticker_apscheduler_job(job_id, run_at)

        if pending:
            logger.info("Recovered %d pending sticker job(s) from database.", len(pending))
        return len(pending)

    def _schedule_sticker_apscheduler_job(self, job_id: int, run_at: datetime) -> None:
        self.scheduler.add_job(
            self._execute_sticker_job,
            trigger=DateTrigger(run_date=run_at),
            args=[job_id],
            id=f"sticker_job_{job_id}",
            replace_existing=True,
            misfire_grace_time=3600,
        )

    async def _execute_sticker_job(self, job_id: int) -> None:
        try:
            await deliver_sticker_job(self.bot, self.db, job_id)
        except RetryAfter as exc:
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=min(float(exc.retry_after) + 1.0, 120.0))
            self._schedule_sticker_apscheduler_job(job_id, retry_at)

    def queue_delayed_sticker(
        self,
        post_log_id: int,
        admin_id: int,
        channel_id: int,
        sticker_file_id: str,
        schedule_date: str,
    ) -> Optional[int]:
        """Persist a sticker job for +60s and register it with APScheduler."""
        run_at = datetime.now(timezone.utc) + timedelta(seconds=self.settings.sticker_delay_seconds)
        job_id = self.db.create_sticker_job(
            post_log_id=post_log_id,
            admin_id=admin_id,
            channel_id=channel_id,
            sticker_file_id=sticker_file_id,
            schedule_date=schedule_date,
            run_at_iso=run_at.isoformat(),
        )
        if job_id is None:
            return None
        self._schedule_sticker_apscheduler_job(job_id, run_at)
        logger.info(
            "Queued sticker job=%d for channel=%s in %ds",
            job_id,
            channel_id,
            self.settings.sticker_delay_seconds,
        )
        return job_id

    async def fetch_today_schedule(self) -> tuple[str, str, list[AnimeEntry], str]:
        """Fetch and format today's schedule in a worker thread."""
        schedule_date, weekday = current_date_and_weekday(self.settings.timezone_name)
        entries = await asyncio.to_thread(self.scraper.get_schedule_for_weekday, weekday)
        caption = format_schedule_caption(weekday, entries)
        return schedule_date, weekday, entries, caption

    async def run_daily_job(self) -> dict[str, int]:
        """Fetch today's schedule once and deliver it to all authorized admins' channels."""
        logger.info("Running daily scheduled anime post job...")
        summary = {"sent": 0, "failed": 0, "skipped": 0, "stickers_queued": 0}
        try:
            schedule_date, weekday, entries, caption = await self.fetch_today_schedule()
        except ScraperError as exc:
            logger.error("Daily schedule scrape failed: %s", exc)
            self.db.log_error("scraper", "Daily schedule scrape failed", details=str(exc))
            return summary

        for admin in self.db.list_admins(include_owner=True):
            admin_id = int(admin["user_id"])
            res = await self.post_for_admin(
                admin_id=admin_id,
                schedule_date=schedule_date,
                weekday=weekday,
                entries_count=len(entries),
                caption=caption,
                post_type="scheduled",
                skip_if_already_sent=True,
            )
            for key in summary:
                summary[key] += res.get(key, 0)

        logger.info("Daily job completed: %s", summary)
        return summary

    async def post_for_admin(
        self,
        admin_id: int,
        schedule_date: str,
        weekday: str,
        entries_count: int,
        caption: str,
        post_type: str = "manual",
        skip_if_already_sent: bool = False,
    ) -> dict[str, int]:
        """Post schedule to every connected channel owned by admin_id."""
        result = {"sent": 0, "failed": 0, "skipped": 0, "stickers_queued": 0}
        channels = self.db.list_channels(admin_id)
        if not channels:
            return result

        settings = self.db.get_admin_settings(admin_id)
        poster_file_id: Optional[str] = settings.get("poster_file_id")
        sticker_file_id: Optional[str] = settings.get("sticker_file_id")

        for ch in channels:
            channel_id = int(ch["chat_id"])
            if skip_if_already_sent and self.db.has_successful_post(
                admin_id=admin_id,
                channel_id=channel_id,
                schedule_date=schedule_date,
                post_type="scheduled",
            ):
                logger.info(
                    "Skipping duplicate scheduled post for admin=%s channel=%s date=%s",
                    admin_id,
                    channel_id,
                    schedule_date,
                )
                result["skipped"] += 1
                continue

            try:
                message_id = await send_schedule_with_retry(
                    bot=self.bot,
                    channel_id=channel_id,
                    caption=caption,
                    poster_file_id=poster_file_id,
                )
                post_log_id = self.db.record_post_log(
                    admin_id=admin_id,
                    channel_id=channel_id,
                    schedule_date=schedule_date,
                    weekday=weekday,
                    post_type=post_type,
                    status="sent",
                    message_id=message_id,
                    items_count=entries_count,
                )
                result["sent"] += 1
                if sticker_file_id:
                    job_id = self.queue_delayed_sticker(
                        post_log_id=post_log_id,
                        admin_id=admin_id,
                        channel_id=channel_id,
                        sticker_file_id=sticker_file_id,
                        schedule_date=schedule_date,
                    )
                    if job_id is not None:
                        result["stickers_queued"] += 1
            except Exception as exc:
                err_msg = str(exc)
                logger.error(
                    "Failed posting to channel=%s for admin=%s: %s",
                    channel_id,
                    admin_id,
                    err_msg,
                )
                self.db.record_post_log(
                    admin_id=admin_id,
                    channel_id=channel_id,
                    schedule_date=schedule_date,
                    weekday=weekday,
                    post_type=post_type,
                    status="failed",
                    error_message=err_msg,
                    items_count=entries_count,
                )
                self.db.log_error(
                    "posting",
                    f"Failed post for admin={admin_id} channel={channel_id}",
                    details=err_msg,
                )
                result["failed"] += 1

        return result
