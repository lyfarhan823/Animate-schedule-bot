"""SQLite database layer with versioned migrations, transactions, and safe locking."""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

logger = logging.getLogger(__name__)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (
        1,
        "initial_schema",
        [
            """
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                role TEXT NOT NULL CHECK(role IN ('owner', 'admin')),
                added_by INTEGER,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS admin_settings (
                admin_id INTEGER PRIMARY KEY,
                poster_file_id TEXT,
                poster_updated_at TEXT,
                sticker_file_id TEXT,
                sticker_type TEXT,
                sticker_updated_at TEXT,
                timezone TEXT,
                post_hour INTEGER,
                post_minute INTEGER,
                auto_post_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (admin_id) REFERENCES admins(user_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                username TEXT,
                title TEXT,
                is_active INTEGER NOT NULL DEFAULT 1,
                added_at TEXT NOT NULL,
                UNIQUE(admin_id, chat_id),
                FOREIGN KEY (admin_id) REFERENCES admins(user_id) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS posting_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                schedule_date TEXT NOT NULL,
                weekday TEXT NOT NULL,
                post_type TEXT NOT NULL CHECK(post_type IN ('scheduled', 'manual')),
                message_id INTEGER,
                status TEXT NOT NULL CHECK(status IN ('sent', 'failed', 'skipped')),
                error_message TEXT,
                items_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_posting_logs_lookup
            ON posting_logs (admin_id, channel_id, schedule_date, post_type, status)
            """,
            """
            CREATE TABLE IF NOT EXISTS pending_sticker_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_log_id INTEGER NOT NULL UNIQUE,
                admin_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                sticker_file_id TEXT NOT NULL,
                schedule_date TEXT NOT NULL,
                run_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending', 'sending', 'sent', 'failed', 'cancelled')),
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (post_log_id) REFERENCES posting_logs(id) ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_pending_sticker_status_run_at
            ON pending_sticker_jobs (status, run_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS error_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                component TEXT NOT NULL,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                details TEXT,
                created_at TEXT NOT NULL
            )
            """,
        ],
    ),
]


class Database:
    """Thread-safe SQLite manager with migrations and transaction helpers."""

    def __init__(self, db_path: str) -> None:
        self.db_path = str(Path(db_path).expanduser())
        self._local = threading.local()
        self._write_lock = threading.RLock()

    def _get_connection(self) -> sqlite3.Connection:
        conn: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,  # Explicit transaction control
                check_same_thread=True,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            try:
                conn.execute("PRAGMA journal_mode = WAL")
            except sqlite3.DatabaseError:
                logger.warning("Could not enable WAL mode; continuing with default journal mode.")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        """Close the thread-local database connection if open."""
        conn: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """Run a serialized IMMEDIATE transaction."""
        with self._write_lock:
            conn = self._get_connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def initialize(self, owner_id: int) -> None:
        """Run pending migrations and ensure the owner record exists."""
        self.run_migrations()
        self.ensure_owner(owner_id)
        logger.info("Database initialized successfully at %s", self.db_path)

    def run_migrations(self) -> None:
        """Apply all unapplied versioned schema migrations."""
        with self.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    applied_at TEXT NOT NULL
                )
                """
            )
            rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
            applied = {int(row["version"]) for row in rows}

            for version, name, statements in MIGRATIONS:
                if version in applied:
                    continue
                logger.info("Applying database migration %d: %s", version, name)
                for stmt in statements:
                    conn.execute(stmt)
                conn.execute(
                    "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                    (version, name, utc_now_iso()),
                )

    def ensure_owner(self, owner_id: int) -> None:
        """Ensure the configured OWNER_ID exists as an active owner with settings."""
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO admins (user_id, role, added_by, is_active, created_at, updated_at)
                VALUES (?, 'owner', ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    role = 'owner',
                    is_active = 1,
                    updated_at = excluded.updated_at
                """,
                (owner_id, owner_id, now, now),
            )
            conn.execute(
                """
                INSERT INTO admin_settings (admin_id, auto_post_enabled, updated_at)
                VALUES (?, 1, ?)
                ON CONFLICT(admin_id) DO NOTHING
                """,
                (owner_id, now),
            )

    # ------------------------------------------------------------------
    # Admin & Owner Operations
    # ------------------------------------------------------------------

    def add_admin(
        self,
        user_id: int,
        added_by: int,
        username: Optional[str] = None,
        full_name: Optional[str] = None,
    ) -> bool:
        """Add or reactivate an admin. Returns True if newly added/reactivated."""
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT role, is_active FROM admins WHERE user_id = ?", (user_id,)
            ).fetchone()
            if existing and existing["role"] == "owner":
                return False

            conn.execute(
                """
                INSERT INTO admins (user_id, username, full_name, role, added_by, is_active, created_at, updated_at)
                VALUES (?, ?, ?, 'admin', ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(excluded.username, admins.username),
                    full_name = COALESCE(excluded.full_name, admins.full_name),
                    is_active = 1,
                    added_by = excluded.added_by,
                    updated_at = excluded.updated_at
                """,
                (user_id, username, full_name, added_by, now, now),
            )
            conn.execute(
                """
                INSERT INTO admin_settings (admin_id, auto_post_enabled, updated_at)
                VALUES (?, 1, ?)
                ON CONFLICT(admin_id) DO NOTHING
                """,
                (user_id, now),
            )
            return existing is None or int(existing["is_active"]) == 0

    def remove_admin(self, user_id: int) -> tuple[bool, str]:
        """Deactivate an admin. Owner cannot be removed."""
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT role, is_active FROM admins WHERE user_id = ?", (user_id,)
            ).fetchone()
            if not existing:
                return False, "not_found"
            if existing["role"] == "owner":
                return False, "cannot_remove_owner"
            if int(existing["is_active"]) == 0:
                return False, "already_inactive"

            conn.execute(
                "UPDATE admins SET is_active = 0, updated_at = ? WHERE user_id = ?",
                (now, user_id),
            )
            return True, "removed"

    def get_admin(self, user_id: int) -> Optional[dict[str, Any]]:
        """Fetch an active admin or owner record."""
        row = self._get_connection().execute(
            "SELECT * FROM admins WHERE user_id = ? AND is_active = 1", (user_id,)
        ).fetchone()
        return dict(row) if row else None

    def is_owner(self, user_id: int) -> bool:
        row = self._get_connection().execute(
            "SELECT 1 FROM admins WHERE user_id = ? AND role = 'owner' AND is_active = 1",
            (user_id,),
        ).fetchone()
        return row is not None

    def is_authorized(self, user_id: int) -> bool:
        row = self._get_connection().execute(
            "SELECT 1 FROM admins WHERE user_id = ? AND is_active = 1",
            (user_id,),
        ).fetchone()
        return row is not None

    def list_admins(self, include_owner: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM admins WHERE is_active = 1"
        if not include_owner:
            query += " AND role = 'admin'"
        query += " ORDER BY CASE role WHEN 'owner' THEN 0 ELSE 1 END, created_at ASC"
        rows = self._get_connection().execute(query).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Independent Admin Settings (Poster & Sticker)
    # ------------------------------------------------------------------

    def get_admin_settings(self, admin_id: int) -> dict[str, Any]:
        row = self._get_connection().execute(
            "SELECT * FROM admin_settings WHERE admin_id = ?", (admin_id,)
        ).fetchone()
        if row:
            return dict(row)
        return {
            "admin_id": admin_id,
            "poster_file_id": None,
            "poster_updated_at": None,
            "sticker_file_id": None,
            "sticker_type": None,
            "sticker_updated_at": None,
            "timezone": None,
            "post_hour": None,
            "post_minute": None,
            "auto_post_enabled": 1,
        }

    def set_poster(self, admin_id: int, file_id: str) -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO admin_settings (admin_id, poster_file_id, poster_updated_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(admin_id) DO UPDATE SET
                    poster_file_id = excluded.poster_file_id,
                    poster_updated_at = excluded.poster_updated_at,
                    updated_at = excluded.updated_at
                """,
                (admin_id, file_id, now, now),
            )

    def delete_poster(self, admin_id: int) -> bool:
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE admin_settings
                SET poster_file_id = NULL, poster_updated_at = NULL, updated_at = ?
                WHERE admin_id = ? AND poster_file_id IS NOT NULL
                """,
                (now, admin_id),
            )
            return cur.rowcount > 0

    def set_sticker(self, admin_id: int, file_id: str, sticker_type: str = "regular") -> None:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO admin_settings (admin_id, sticker_file_id, sticker_type, sticker_updated_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(admin_id) DO UPDATE SET
                    sticker_file_id = excluded.sticker_file_id,
                    sticker_type = excluded.sticker_type,
                    sticker_updated_at = excluded.sticker_updated_at,
                    updated_at = excluded.updated_at
                """,
                (admin_id, file_id, sticker_type, now, now),
            )

    def delete_sticker(self, admin_id: int) -> bool:
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE admin_settings
                SET sticker_file_id = NULL, sticker_type = NULL, sticker_updated_at = NULL, updated_at = ?
                WHERE admin_id = ? AND sticker_file_id IS NOT NULL
                """,
                (now, admin_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Channels (Strictly Scoped per Admin)
    # ------------------------------------------------------------------

    def add_channel(
        self,
        admin_id: int,
        chat_id: int,
        username: Optional[str] = None,
        title: Optional[str] = None,
    ) -> bool:
        """Add or reactivate a channel for an admin. Returns True if newly added."""
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT is_active FROM channels WHERE admin_id = ? AND chat_id = ?",
                (admin_id, chat_id),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO channels (admin_id, chat_id, username, title, is_active, added_at)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(admin_id, chat_id) DO UPDATE SET
                    username = COALESCE(excluded.username, channels.username),
                    title = COALESCE(excluded.title, channels.title),
                    is_active = 1
                """,
                (admin_id, chat_id, username, title, now),
            )
            return existing is None or int(existing["is_active"]) == 0

    def remove_channel(self, admin_id: int, identifier: str | int) -> Optional[dict[str, Any]]:
        """Remove (deactivate) an admin's channel by chat_id or @username."""
        with self.transaction() as conn:
            if isinstance(identifier, int) or (
                isinstance(identifier, str) and identifier.lstrip("-").isdigit()
            ):
                row = conn.execute(
                    "SELECT * FROM channels WHERE admin_id = ? AND chat_id = ? AND is_active = 1",
                    (admin_id, int(identifier)),
                ).fetchone()
            else:
                norm = str(identifier).lstrip("@").lower()
                row = conn.execute(
                    """
                    SELECT * FROM channels
                    WHERE admin_id = ? AND LOWER(REPLACE(COALESCE(username, ''), '@', '')) = ? AND is_active = 1
                    """,
                    (admin_id, norm),
                ).fetchone()

            if not row:
                return None

            conn.execute(
                "UPDATE channels SET is_active = 0 WHERE id = ?", (row["id"],)
            )
            return dict(row)

    def list_channels(self, admin_id: int) -> list[dict[str, Any]]:
        rows = self._get_connection().execute(
            "SELECT * FROM channels WHERE admin_id = ? AND is_active = 1 ORDER BY added_at ASC",
            (admin_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Posting Logs & Duplicate Protection
    # ------------------------------------------------------------------

    def has_successful_post(
        self, admin_id: int, channel_id: int, schedule_date: str, post_type: str = "scheduled"
    ) -> bool:
        row = self._get_connection().execute(
            """
            SELECT 1 FROM posting_logs
            WHERE admin_id = ? AND channel_id = ? AND schedule_date = ?
              AND post_type = ? AND status = 'sent'
            LIMIT 1
            """,
            (admin_id, channel_id, schedule_date, post_type),
        ).fetchone()
        return row is not None

    def record_post_log(
        self,
        admin_id: int,
        channel_id: int,
        schedule_date: str,
        weekday: str,
        post_type: str,
        status: str,
        message_id: Optional[int] = None,
        error_message: Optional[str] = None,
        items_count: int = 0,
    ) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO posting_logs (
                    admin_id, channel_id, schedule_date, weekday, post_type,
                    message_id, status, error_message, items_count, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    admin_id,
                    channel_id,
                    schedule_date,
                    weekday,
                    post_type,
                    message_id,
                    status,
                    error_message,
                    items_count,
                    utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def get_last_post_for_admin(self, admin_id: int) -> Optional[dict[str, Any]]:
        row = self._get_connection().execute(
            """
            SELECT * FROM posting_logs
            WHERE admin_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (admin_id,),
        ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # Persistent Sticker Jobs
    # ------------------------------------------------------------------

    def create_sticker_job(
        self,
        post_log_id: int,
        admin_id: int,
        channel_id: int,
        sticker_file_id: str,
        schedule_date: str,
        run_at_iso: str,
    ) -> Optional[int]:
        """Persist a pending sticker job; returns None if one already exists for post_log_id."""
        now = utc_now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO pending_sticker_jobs (
                    post_log_id, admin_id, channel_id, sticker_file_id,
                    schedule_date, run_at, status, attempts, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?)
                """,
                (
                    post_log_id,
                    admin_id,
                    channel_id,
                    sticker_file_id,
                    schedule_date,
                    run_at_iso,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid) if cur.rowcount > 0 else None

    def claim_sticker_job(self, job_id: int) -> Optional[dict[str, Any]]:
        """Atomically claim a pending sticker job to prevent duplicate delivery."""
        now = utc_now_iso()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM pending_sticker_jobs WHERE id = ? AND status = 'pending'",
                (job_id,),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE pending_sticker_jobs
                SET status = 'sending', attempts = attempts + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, job_id),
            )
            updated = dict(row)
            updated["status"] = "sending"
            updated["attempts"] = int(row["attempts"]) + 1
            return updated

    def mark_sticker_job(
        self, job_id: int, status: str, last_error: Optional[str] = None
    ) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE pending_sticker_jobs
                SET status = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (status, last_error, utc_now_iso(), job_id),
            )

    def get_pending_sticker_jobs(self) -> list[dict[str, Any]]:
        rows = self._get_connection().execute(
            """
            SELECT * FROM pending_sticker_jobs
            WHERE status IN ('pending', 'sending')
            ORDER BY run_at ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def reset_stuck_sticker_jobs(self) -> int:
        """Reset any jobs left in 'sending' state after an unexpected crash/restart."""
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE pending_sticker_jobs
                SET status = 'pending', updated_at = ?
                WHERE status = 'sending'
                """,
                (utc_now_iso(),),
            )
            return cur.rowcount

    # ------------------------------------------------------------------
    # Error Logs & Stats
    # ------------------------------------------------------------------

    def log_error(
        self, component: str, message: str, level: str = "ERROR", details: Optional[str] = None
    ) -> None:
        try:
            with self.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO error_logs (component, level, message, details, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (component, level, message, details, utc_now_iso()),
                )
        except Exception:
            logger.exception("Failed to persist error log entry for component=%s", component)

    def get_stats(self) -> dict[str, int]:
        conn = self._get_connection()
        admins_count = conn.execute(
            "SELECT COUNT(*) FROM admins WHERE is_active = 1 AND role = 'admin'"
        ).fetchone()[0]
        channels_count = conn.execute(
            "SELECT COUNT(*) FROM channels WHERE is_active = 1"
        ).fetchone()[0]
        posts_sent = conn.execute(
            "SELECT COUNT(*) FROM posting_logs WHERE status = 'sent'"
        ).fetchone()[0]
        posts_failed = conn.execute(
            "SELECT COUNT(*) FROM posting_logs WHERE status = 'failed'"
        ).fetchone()[0]
        pending_stickers = conn.execute(
            "SELECT COUNT(*) FROM pending_sticker_jobs WHERE status IN ('pending', 'sending')"
        ).fetchone()[0]
        errors_count = conn.execute("SELECT COUNT(*) FROM error_logs").fetchone()[0]
        return {
            "admins": int(admins_count),
            "channels": int(channels_count),
            "posts_sent": int(posts_sent),
            "posts_failed": int(posts_failed),
            "pending_stickers": int(pending_stickers),
            "errors": int(errors_count),
        }
