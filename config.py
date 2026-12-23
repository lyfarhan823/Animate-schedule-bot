"""Application configuration, environment validation, and secret-safe logging."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    """Raised when required configuration or persistent storage is invalid."""


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts sensitive tokens from log messages and args."""

    def __init__(self, secrets: Optional[list[str]] = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets or []) if s]
        self._tg_token_re = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")

    def _redact(self, value: object) -> object:
        if not isinstance(value, str):
            return value
        redacted = value
        for secret in self._secrets:
            if secret in redacted:
                redacted = redacted.replace(secret, "[REDACTED_TOKEN]")
        return self._tg_token_re.sub("[REDACTED_TOKEN]", redacted)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = str(self._redact(record.msg))
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(self._redact(arg) for arg in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: self._redact(v) for k, v in record.args.items()}
        return True


def configure_logging(log_level: str = "INFO", bot_token: str = "") -> logging.Logger:
    """Configure centralized logging with secret redaction."""
    level = getattr(logging, log_level.upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Clear existing handlers to avoid duplicate entries on reload.
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    handler = logging.StreamHandler()
    handler.setLevel(level)
    handler.setFormatter(formatter)
    handler.addFilter(SecretRedactingFilter([bot_token]))
    root_logger.addHandler(handler)

    # Suppress verbose httpx request URLs that may contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext").setLevel(logging.INFO)
    logging.getLogger("apscheduler").setLevel(logging.INFO)

    return logging.getLogger("anime_schedule_bot")


@dataclass(frozen=True)
class ScraperSelectors:
    """Optional CSS selector overrides for the schedule website parser."""

    day_selector: str = ""
    item_selector: str = ""
    title_selector: str = ""
    season_selector: str = ""
    episode_selector: str = ""


@dataclass(frozen=True)
class Settings:
    """Validated runtime settings loaded from environment variables."""

    bot_token: str
    owner_id: int
    timezone_name: str
    post_hour: int
    post_minute: int
    schedule_url: str
    database_path: str
    request_timeout: int
    scraper_retries: int
    log_level: str
    sticker_delay_seconds: int
    selectors: ScraperSelectors

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)


def validate_persistent_db_path(database_path: str) -> Path:
    """Validate that the database directory exists/can be created and is writable.

    Never falls back to temporary local storage if persistent storage is unavailable.
    """
    if not database_path or not database_path.strip():
        raise ConfigError("DATABASE_PATH cannot be empty.")

    path = Path(database_path).expanduser()
    if path.suffix == "" and str(database_path).endswith(("/", os.sep)):
        raise ConfigError(
            f"DATABASE_PATH must point to a SQLite file, not a directory: {database_path}"
        )

    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(
            f"Persistent database directory '{parent}' could not be created or accessed: {exc}. "
            "On Render, verify a Persistent Disk is attached with Mount Path '/var/data'."
        ) from exc

    if not parent.is_dir():
        raise ConfigError(f"Database parent path is not a directory: {parent}")

    probe_file = parent / f".write_test_{os.getpid()}"
    try:
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink(missing_ok=True)
    except OSError as exc:
        raise ConfigError(
            f"Persistent database directory '{parent}' is not writable: {exc}. "
            "Refusing to fall back to temporary storage."
        ) from exc

    return path


def load_settings(env_file: Optional[str] = None, validate_storage: bool = True) -> Settings:
    """Load and validate application settings from environment variables."""
    if env_file:
        load_dotenv(env_file)
    else:
        load_dotenv()

    bot_token = os.getenv("BOT_TOKEN", "").strip()
    if not bot_token:
        raise ConfigError("Missing required environment variable: BOT_TOKEN")

    owner_id_raw = os.getenv("OWNER_ID", "").strip()
    if not owner_id_raw:
        raise ConfigError("Missing required environment variable: OWNER_ID")
    try:
        owner_id = int(owner_id_raw)
    except ValueError as exc:
        raise ConfigError(f"OWNER_ID must be a valid integer Telegram user ID, got: {owner_id_raw!r}") from exc
    if owner_id <= 0:
        raise ConfigError(f"OWNER_ID must be a positive integer, got: {owner_id}")

    timezone_name = os.getenv("TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid TIMEZONE '{timezone_name}': {exc}") from exc

    try:
        post_hour = int(os.getenv("POST_HOUR", "9").strip())
        post_minute = int(os.getenv("POST_MINUTE", "0").strip())
    except ValueError as exc:
        raise ConfigError("POST_HOUR and POST_MINUTE must be integers.") from exc

    if not (0 <= post_hour <= 23):
        raise ConfigError(f"POST_HOUR must be between 0 and 23, got: {post_hour}")
    if not (0 <= post_minute <= 59):
        raise ConfigError(f"POST_MINUTE must be between 0 and 59, got: {post_minute}")

    schedule_url = os.getenv("SCHEDULE_URL", "https://hindianimeszone.com/schedule.html").strip()
    if not schedule_url.startswith(("http://", "https://")):
        raise ConfigError(f"SCHEDULE_URL must start with http:// or https://, got: {schedule_url!r}")

    database_path = os.getenv("DATABASE_PATH", "/var/data/anime_schedule.db").strip()
    if validate_storage:
        validate_persistent_db_path(database_path)

    try:
        request_timeout = int(os.getenv("REQUEST_TIMEOUT", "30").strip())
    except ValueError as exc:
        raise ConfigError("REQUEST_TIMEOUT must be an integer (seconds).") from exc
    if request_timeout <= 0:
        raise ConfigError(f"REQUEST_TIMEOUT must be positive, got: {request_timeout}")

    try:
        scraper_retries = int(os.getenv("SCRAPER_RETRIES", "3").strip())
    except ValueError as exc:
        raise ConfigError("SCRAPER_RETRIES must be an integer.") from exc
    if scraper_retries < 1:
        raise ConfigError(f"SCRAPER_RETRIES must be >= 1, got: {scraper_retries}")

    try:
        sticker_delay_seconds = int(os.getenv("STICKER_DELAY_SECONDS", "60").strip())
    except ValueError as exc:
        raise ConfigError("STICKER_DELAY_SECONDS must be an integer.") from exc
    if sticker_delay_seconds < 0:
        raise ConfigError(f"STICKER_DELAY_SECONDS must be >= 0, got: {sticker_delay_seconds}")

    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

    selectors = ScraperSelectors(
        day_selector=os.getenv("SCRAPER_DAY_SELECTOR", "").strip(),
        item_selector=os.getenv("SCRAPER_ITEM_SELECTOR", "").strip(),
        title_selector=os.getenv("SCRAPER_TITLE_SELECTOR", "").strip(),
        season_selector=os.getenv("SCRAPER_SEASON_SELECTOR", "").strip(),
        episode_selector=os.getenv("SCRAPER_EPISODE_SELECTOR", "").strip(),
    )

    return Settings(
        bot_token=bot_token,
        owner_id=owner_id,
        timezone_name=timezone_name,
        post_hour=post_hour,
        post_minute=post_minute,
        schedule_url=schedule_url,
        database_path=database_path,
        request_timeout=request_timeout,
        scraper_retries=scraper_retries,
        log_level=log_level,
        sticker_delay_seconds=sticker_delay_seconds,
        selectors=selectors,
    )
