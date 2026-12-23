"""Unit tests covering core logic, database scoping, scraper formatting, and config safety.

Compatible with both `pytest` and `python -m unittest`.
"""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import (
    ConfigError,
    ScraperSelectors,
    SecretRedactingFilter,
    load_settings,
    validate_persistent_db_path,
)
from database import Database
from scraper import (
    CAPTION_BOTTOM,
    CAPTION_FOOTER,
    CAPTION_TOP,
    AnimeEntry,
    ScheduleScraper,
    ScraperError,
    format_schedule_caption,
    normalize_episode,
    normalize_season,
    normalize_weekday,
)


class TestConfigAndSecurity(unittest.TestCase):
    def test_persistent_db_path_validation_succeeds_for_writable_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nested" / "anime_schedule.db"
            resolved = validate_persistent_db_path(str(db_path))
            self.assertEqual(resolved, db_path)
            self.assertTrue(db_path.parent.is_dir())

    def test_persistent_db_path_rejects_directory_path(self) -> None:
        with self.assertRaises(ConfigError):
            validate_persistent_db_path("/var/data/")

    def test_load_settings_validates_required_vars(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                load_settings(validate_storage=False)

    def test_load_settings_parses_ist_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = str(Path(tmp) / "bot.db")
            env = {
                "BOT_TOKEN": "123456:ABCDEF_fake_token_value_12345",
                "OWNER_ID": "999999",
                "DATABASE_PATH": db_file,
            }
            with patch.dict(os.environ, env, clear=True):
                settings = load_settings(validate_storage=True)
                self.assertEqual(settings.owner_id, 999999)
                self.assertEqual(settings.timezone_name, "Asia/Kolkata")
                self.assertEqual(settings.post_hour, 9)
                self.assertEqual(settings.post_minute, 0)
                self.assertEqual(settings.sticker_delay_seconds, 60)

    def test_secret_redacting_filter_masks_bot_token(self) -> None:
        token = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw"
        flt = SecretRedactingFilter([token])
        record = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg=f"Request failed for https://api.telegram.org/bot{token}/sendMessage",
            args=(),
            exc_info=None,
        )
        flt.filter(record)
        self.assertNotIn(token, record.msg)
        self.assertIn("[REDACTED_TOKEN]", record.msg)


class TestDatabaseAndMultiAdmin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        self.owner_id = 1001
        self.db = Database(self.db_path)
        self.db.initialize(owner_id=self.owner_id)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_owner_seeded_and_cannot_be_removed(self) -> None:
        self.assertTrue(self.db.is_owner(self.owner_id))
        self.assertTrue(self.db.is_authorized(self.owner_id))
        ok, reason = self.db.remove_admin(self.owner_id)
        self.assertFalse(ok)
        self.assertEqual(reason, "cannot_remove_owner")

    def test_add_and_remove_admin(self) -> None:
        admin_id = 2002
        self.assertFalse(self.db.is_authorized(admin_id))
        self.assertTrue(self.db.add_admin(admin_id, added_by=self.owner_id, username="admin_a"))
        self.assertTrue(self.db.is_authorized(admin_id))
        self.assertFalse(self.db.is_owner(admin_id))

        ok, reason = self.db.remove_admin(admin_id)
        self.assertTrue(ok)
        self.assertEqual(reason, "removed")
        self.assertFalse(self.db.is_authorized(admin_id))

    def test_independent_admin_settings_and_channels(self) -> None:
        admin_a = 2002
        admin_b = 3003
        self.db.add_admin(admin_a, added_by=self.owner_id)
        self.db.add_admin(admin_b, added_by=self.owner_id)

        self.db.add_channel(admin_a, -100111, "@chan_a", "Channel A")
        self.db.add_channel(admin_b, -100222, "@chan_b", "Channel B")
        self.db.set_poster(admin_a, "poster_file_a")
        self.db.set_sticker(admin_a, "sticker_file_a", "regular")
        self.db.set_poster(admin_b, "poster_file_b")
        self.db.set_sticker(admin_b, "sticker_file_b", "animated")

        self.assertEqual([c["chat_id"] for c in self.db.list_channels(admin_a)], [-100111])
        self.assertEqual([c["chat_id"] for c in self.db.list_channels(admin_b)], [-100222])
        self.assertEqual(self.db.get_admin_settings(admin_a)["poster_file_id"], "poster_file_a")
        self.assertEqual(self.db.get_admin_settings(admin_b)["poster_file_id"], "poster_file_b")
        self.assertEqual(self.db.get_admin_settings(admin_a)["sticker_type"], "regular")
        self.assertEqual(self.db.get_admin_settings(admin_b)["sticker_type"], "animated")

        # Removing channel under admin_a cannot affect admin_b
        self.assertIsNone(self.db.remove_channel(admin_a, -100222))
        self.assertEqual(len(self.db.list_channels(admin_b)), 1)

        # Poster & sticker deletion scoped to admin
        self.assertTrue(self.db.delete_poster(admin_a))
        self.assertIsNone(self.db.get_admin_settings(admin_a)["poster_file_id"])
        self.assertEqual(self.db.get_admin_settings(admin_b)["poster_file_id"], "poster_file_b")

        self.assertTrue(self.db.delete_sticker(admin_a))
        self.assertIsNone(self.db.get_admin_settings(admin_a)["sticker_file_id"])
        self.assertEqual(self.db.get_admin_settings(admin_b)["sticker_file_id"], "sticker_file_b")

    def test_duplicate_post_protection_and_sticker_job_atomicity(self) -> None:
        self.assertFalse(self.db.has_successful_post(self.owner_id, -100111, "2026-12-23", "scheduled"))
        post_log_id = self.db.record_post_log(
            admin_id=self.owner_id,
            channel_id=-100111,
            schedule_date="2026-12-23",
            weekday="WEDNESDAY",
            post_type="scheduled",
            status="sent",
            message_id=42,
            items_count=2,
        )
        self.assertTrue(self.db.has_successful_post(self.owner_id, -100111, "2026-12-23", "scheduled"))

        run_at = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        job_id = self.db.create_sticker_job(
            post_log_id=post_log_id,
            admin_id=self.owner_id,
            channel_id=-100111,
            sticker_file_id="stk_123",
            schedule_date="2026-12-23",
            run_at_iso=run_at,
        )
        self.assertIsNotNone(job_id)

        # Duplicate sticker job for same post_log_id must be ignored
        dup_job = self.db.create_sticker_job(
            post_log_id=post_log_id,
            admin_id=self.owner_id,
            channel_id=-100111,
            sticker_file_id="stk_123",
            schedule_date="2026-12-23",
            run_at_iso=run_at,
        )
        self.assertIsNone(dup_job)

        # Atomic claim succeeds once, fails second time
        claimed = self.db.claim_sticker_job(job_id)
        self.assertIsNotNone(claimed)
        self.assertIsNone(self.db.claim_sticker_job(job_id))

        # Crash recovery resets 'sending' back to 'pending'
        self.assertEqual(self.db.reset_stuck_sticker_jobs(), 1)
        self.assertEqual(len(self.db.get_pending_sticker_jobs()), 1)

        self.db.mark_sticker_job(job_id, status="sent")
        self.assertEqual(len(self.db.get_pending_sticker_jobs()), 0)

    def test_stats_counts(self) -> None:
        self.db.add_admin(2002, added_by=self.owner_id)
        self.db.add_channel(2002, -100555, "@c555", "C555")
        stats = self.db.get_stats()
        self.assertEqual(stats["admins"], 1)
        self.assertEqual(stats["channels"], 1)


class TestScraperAndCaption(unittest.TestCase):
    def test_exact_caption_design_preserved(self) -> None:
        entries = [
            AnimeEntry("WEDNESDAY", "The Detective Is Already Dead", "S02", "E09"),
            AnimeEntry("WEDNESDAY", "Naruto Shippuden", "S19", "E06-07"),
        ]
        caption = format_schedule_caption("Wednesday", entries)
        expected = "\n".join(
            [
                CAPTION_TOP,
                "━━〔 WEDNESDAY 〕━━",
                CAPTION_BOTTOM,
                "│",
                "๏ The Detective Is Already Dead",
                "└ ‣ S02 • E09",
                "│",
                "๏ Naruto Shippuden",
                "└ ‣ S19 • E06-07",
                CAPTION_FOOTER,
            ]
        )
        self.assertEqual(caption, expected)

    def test_caption_escapes_html_and_deduplicates(self) -> None:
        entries = [
            AnimeEntry("FRIDAY", "Re:ZERO <Director's Cut> & Specials", "S3", "Ep 1-2"),
            AnimeEntry("FRIDAY", "Re:ZERO <Director's Cut> & Specials", "S03", "E01-02"),
        ]
        caption = format_schedule_caption("FRIDAY", entries)
        self.assertIn("&lt;Director's Cut&gt; &amp; Specials", caption)
        self.assertEqual(caption.count("๏ "), 1)

    def test_empty_schedule_raises_error(self) -> None:
        with self.assertRaises(ScraperError):
            format_schedule_caption("MONDAY", [])

    def test_normalizers(self) -> None:
        self.assertEqual(normalize_weekday("Wed"), "WEDNESDAY")
        self.assertEqual(normalize_season("Season 2"), "S02")
        self.assertEqual(normalize_episode("Ep 6-7"), "E06-07")
        self.assertEqual(normalize_episode("Episode 9"), "E09")

    def test_parser_with_custom_selectors(self) -> None:
        sample_html = """
        <html><body>
          <div class="day-block" data-day="WEDNESDAY">
            <h3>Wednesday</h3>
            <div class="anime-item">
              <span class="title">The Detective Is Already Dead</span>
              <span class="season">Season 2</span>
              <span class="episode">Episode 9</span>
            </div>
            <div class="anime-item">
              <span class="title">Naruto Shippuden</span>
              <span class="season">S19</span>
              <span class="episode">E06-07</span>
            </div>
          </div>
        </body></html>
        """
        scraper = ScheduleScraper(
            url="https://example.com/schedule.html",
            selectors=ScraperSelectors(
                day_selector=".day-block",
                item_selector=".anime-item",
                title_selector=".title",
                season_selector=".season",
                episode_selector=".episode",
            ),
        )
        entries = scraper.parse_html_for_weekday(sample_html, "WEDNESDAY")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].title, "The Detective Is Already Dead")
        self.assertEqual(entries[0].season, "S02")
        self.assertEqual(entries[0].episode, "E09")
        self.assertEqual(entries[1].episode, "E06-07")

    def test_parser_with_heading_fallback(self) -> None:
        sample_html = """
        <html><body>
          <h2>Wednesday</h2>
          <ul>
            <li>Solo Leveling S02 E05</li>
          </ul>
          <h2>Thursday</h2>
          <ul>
            <li>Bleach S03 E10</li>
          </ul>
        </body></html>
        """
        scraper = ScheduleScraper(url="https://example.com/schedule.html")
        entries = scraper.parse_html_for_weekday(sample_html, "WEDNESDAY")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "Solo Leveling")
        self.assertEqual(entries[0].season, "S02")
        self.assertEqual(entries[0].episode, "E05")

    def test_parser_raises_diagnostic_error_on_unknown_html(self) -> None:
        scraper = ScheduleScraper(url="https://example.com/schedule.html")
        with self.assertRaises(ScraperError) as ctx:
            scraper.parse_html_for_weekday("<html><head><title>Test</title></head><body><h1>Empty</h1></body></html>", "MONDAY")
        self.assertIn("SCRAPER_DAY_SELECTOR", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
