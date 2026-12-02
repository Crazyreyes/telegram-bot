import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

# Bounded retry for transient database errors. Delays by attempt:
# 1s after the first failure, 2s after the second.
DB_WRITE_MAX_ATTEMPTS = 3
DB_WRITE_RETRY_DELAYS = (1, 2)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS twitch_events (
    id BIGSERIAL PRIMARY KEY,
    detected_at TIMESTAMPTZ NOT NULL,
    twitch_username TEXT NOT NULL,
    event_type TEXT NOT NULL,
    twitch_display_name TEXT,
    stream_id TEXT,
    title TEXT,
    game_name TEXT,
    old_title TEXT,
    old_game_name TEXT,
    message TEXT,
    raw_payload JSONB
);

CREATE INDEX IF NOT EXISTS idx_twitch_events_username_detected ON twitch_events (twitch_username, detected_at DESC);

-- Notification outbox: one row per queued message (chat, text, parse
-- mode), written in the same transaction as its twitch_events row.
CREATE TABLE IF NOT EXISTS outbox (
    id BIGSERIAL PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    twitch_event_id BIGINT REFERENCES twitch_events (id),
    chat_id TEXT NOT NULL,
    message_text TEXT NOT NULL,
    parse_mode TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sent', 'failed')),
    attempts INT NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TIMESTAMPTZ,
    sent_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox (status, created_at) WHERE status = 'pending';

-- Outing tracker: outings live in the friend group chat. Photos are
-- stored as bytea; videos are not saved. Money is integer cents.
CREATE TABLE IF NOT EXISTS outings (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    created_by_user_id BIGINT,
    created_by_name TEXT,
    group_chat_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'closed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS outing_attendees (
    outing_id BIGINT REFERENCES outings (id),
    user_id BIGINT,
    display_name TEXT,
    PRIMARY KEY (outing_id, user_id)
);

CREATE TABLE IF NOT EXISTS outing_photos (
    id BIGSERIAL PRIMARY KEY,
    outing_id BIGINT REFERENCES outings (id),
    user_id BIGINT,
    display_name TEXT,
    photo_data BYTEA NOT NULL,
    file_name TEXT,
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_outing_photos_outing ON outing_photos (outing_id);

CREATE TABLE IF NOT EXISTS outing_expenses (
    id BIGSERIAL PRIMARY KEY,
    outing_id BIGINT REFERENCES outings (id),
    paid_by_user_id BIGINT,
    paid_by_name TEXT,
    amount_cents INT NOT NULL,
    description TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_outing_expenses_outing ON outing_expenses (outing_id);

CREATE TABLE IF NOT EXISTS outing_ratings (
    outing_id BIGINT REFERENCES outings (id),
    user_id BIGINT,
    rating INT CHECK (rating BETWEEN 1 AND 5),
    PRIMARY KEY (outing_id, user_id)
);

CREATE TABLE IF NOT EXISTS paynow_numbers (
    user_id BIGINT PRIMARY KEY,
    phone_number TEXT NOT NULL,
    display_name TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


class Database:
    """Owns the asyncpg pool and every query the bot runs."""

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._pool: asyncpg.Pool | None = None

    async def init(self) -> None:
        if self._pool is not None:
            return

        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=1,
            max_size=5,
            command_timeout=30,
        )
        async with self._pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Database has not been initialized.")
        return self._pool

    async def log_twitch_event(
        self,
        *,
        twitch_username: str,
        event_type: str,
        twitch_display_name: str | None = None,
        stream_id: str | None = None,
        title: str | None = None,
        game_name: str | None = None,
        old_title: str | None = None,
        old_game_name: str | None = None,
        message: str | None = None,
        raw_payload: dict[str, Any] | None = None,
        # Optional notification to queue in the outbox, in the same
        # transaction as the event row. The worker sends queued rows.
        notify_chat_id: str | int | None = None,
        notify_message: str | None = None,
        notify_parse_mode: str | None = None,
    ) -> int:
        if (notify_chat_id is None) != (notify_message is None):
            raise ValueError(
                "notify_chat_id and notify_message must be given together."
            )

        pool = self._require_pool()

        for attempt in range(1, DB_WRITE_MAX_ATTEMPTS + 1):
            try:
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        event_id = await conn.fetchval(
                            """
                            INSERT INTO twitch_events
                                (detected_at, twitch_username, event_type, twitch_display_name,
                                 stream_id, title, game_name, old_title, old_game_name, message, raw_payload)
                            VALUES (NOW(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
                            RETURNING id
                            """,
                            twitch_username,
                            event_type,
                            twitch_display_name,
                            stream_id,
                            title,
                            game_name,
                            old_title,
                            old_game_name,
                            message,
                            json.dumps(raw_payload) if raw_payload is not None else None,
                        )

                        if notify_message is not None:
                            await conn.execute(
                                """
                                INSERT INTO outbox
                                    (twitch_event_id, chat_id, message_text, parse_mode)
                                VALUES ($1, $2, $3, $4)
                                """,
                                event_id,
                                str(notify_chat_id),
                                notify_message,
                                notify_parse_mode,
                            )

                return event_id
            except (
                TimeoutError,
                asyncpg.PostgresConnectionError,
                asyncpg.InterfaceError,
            ) as exc:
                # Transient errors get a quick retry; anything else fails now.
                if attempt == DB_WRITE_MAX_ATTEMPTS:
                    raise

                logger.warning(
                    "[DB] Transient database error logging Twitch event "
                    "(attempt %s/%s): %s",
                    attempt,
                    DB_WRITE_MAX_ATTEMPTS,
                    exc,
                )
                await asyncio.sleep(DB_WRITE_RETRY_DELAYS[attempt - 1])

    async def claim_outbox_rows(
        self,
        *,
        limit: int,
        lease_seconds: int,
    ) -> list[asyncpg.Record]:
        """Atomically claim due pending rows (UPDATE ... RETURNING).

        Claimed rows get next_attempt_at pushed into the future as a lease,
        so a second worker cannot claim them and a crashed worker's rows
        become claimable again once the lease expires.
        """
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                """
                UPDATE outbox
                SET next_attempt_at = NOW() + $2
                WHERE id IN (
                    SELECT id
                    FROM outbox
                    WHERE status = 'pending'
                      AND (next_attempt_at IS NULL OR next_attempt_at <= NOW())
                    ORDER BY created_at
                    LIMIT $1
                )
                RETURNING id, chat_id, message_text, parse_mode, attempts
                """,
                limit,
                timedelta(seconds=lease_seconds),
            )

    async def mark_outbox_sent(self, row_id: int) -> None:
        """Mark a claimed outbox row as sent."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE outbox SET status = 'sent', sent_at = NOW() WHERE id = $1",
                row_id,
            )

    async def schedule_outbox_retry(
        self,
        row_id: int,
        *,
        attempts: int,
        error: str,
        backoff_seconds: int,
    ) -> None:
        """Record a failed send and schedule the next try."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE outbox
                SET attempts = $2,
                    last_error = $3,
                    next_attempt_at = NOW() + $4,
                    status = 'pending'
                WHERE id = $1
                """,
                row_id,
                attempts,
                error,
                timedelta(seconds=backoff_seconds),
            )

    async def mark_outbox_failed(
        self,
        row_id: int,
        *,
        attempts: int,
        error: str,
    ) -> None:
        """Give up on a row after the final attempt (kept for inspection)."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE outbox
                SET attempts = $2,
                    last_error = $3,
                    status = 'failed',
                    next_attempt_at = NULL
                WHERE id = $1
                """,
                row_id,
                attempts,
                error,
            )

    async def delete_old_sent_outbox_rows(self, *, retain_days: int) -> int:
        """Delete sent outbox rows older than `retain_days`. Returns the count."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            status = await conn.execute(
                "DELETE FROM outbox WHERE status = 'sent' AND sent_at < NOW() - $1::interval",
                timedelta(days=retain_days),
            )
        return _deleted_count(status)

    # Outing tracker.

    async def create_outing(
        self,
        *,
        name: str,
        group_chat_id: str,
        created_by_user_id: int | None = None,
        created_by_name: str | None = None,
    ) -> int:
        """Create an outing. Returns the new outing id."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                """
                INSERT INTO outings
                    (name, created_by_user_id, created_by_name, group_chat_id)
                VALUES ($1, $2, $3, $4)
                RETURNING id
                """,
                name,
                created_by_user_id,
                created_by_name,
                group_chat_id,
            )

    async def get_outing(self, outing_id: int) -> asyncpg.Record | None:
        """Fetch one outing by id, or None."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT id, name, created_by_user_id, created_by_name,
                    group_chat_id, status, created_at
                FROM outings
                WHERE id = $1
                """,
                outing_id,
            )

    async def list_outings(
        self,
        *,
        group_chat_id: str,
        limit: int = 20,
    ) -> list[asyncpg.Record]:
        """Newest outings in a group chat, most recent first."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, name, created_by_user_id, created_by_name,
                    group_chat_id, status, created_at
                FROM outings
                WHERE group_chat_id = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                group_chat_id,
                limit,
            )

    async def add_attendee(
        self,
        *,
        outing_id: int,
        user_id: int,
        display_name: str | None = None,
    ) -> None:
        """Record that a user went on an outing (rejoining updates the name)."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO outing_attendees (outing_id, user_id, display_name)
                VALUES ($1, $2, $3)
                ON CONFLICT (outing_id, user_id)
                DO UPDATE SET display_name = EXCLUDED.display_name
                """,
                outing_id,
                user_id,
                display_name,
            )

    async def list_attendees(self, outing_id: int) -> list[asyncpg.Record]:
        """Everyone recorded as going on an outing."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT user_id, display_name
                FROM outing_attendees
                WHERE outing_id = $1
                ORDER BY display_name
                """,
                outing_id,
            )

    async def save_photo(
        self,
        *,
        outing_id: int,
        user_id: int,
        photo_data: bytes,
        display_name: str | None = None,
        file_name: str | None = None,
    ) -> int:
        """Save a photo's bytes for an outing. Returns the new photo id."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                """
                INSERT INTO outing_photos
                    (outing_id, user_id, display_name, photo_data, file_name)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                outing_id,
                user_id,
                display_name,
                photo_data,
                file_name,
            )

    async def list_photos(self, outing_id: int) -> list[asyncpg.Record]:
        """Photo metadata for an outing (no bytes — use get_photo for those)."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, user_id, display_name, file_name, uploaded_at
                FROM outing_photos
                WHERE outing_id = $1
                ORDER BY uploaded_at
                """,
                outing_id,
            )

    async def get_photo(self, photo_id: int) -> asyncpg.Record | None:
        """Fetch one photo with its bytes, or None."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT id, outing_id, user_id, display_name, file_name,
                    photo_data, uploaded_at
                FROM outing_photos
                WHERE id = $1
                """,
                photo_id,
            )

    async def add_expense(
        self,
        *,
        outing_id: int,
        paid_by_user_id: int,
        amount_cents: int,
        paid_by_name: str | None = None,
        description: str | None = None,
    ) -> int:
        """Record a spend on an outing (amount in integer cents). Returns the id."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetchval(
                """
                INSERT INTO outing_expenses
                    (outing_id, paid_by_user_id, paid_by_name, amount_cents, description)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id
                """,
                outing_id,
                paid_by_user_id,
                paid_by_name,
                amount_cents,
                description,
            )

    async def list_expenses(self, outing_id: int) -> list[asyncpg.Record]:
        """All spends on an outing, oldest first."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT id, paid_by_user_id, paid_by_name, amount_cents,
                    description, created_at
                FROM outing_expenses
                WHERE outing_id = $1
                ORDER BY created_at
                """,
                outing_id,
            )

    async def set_rating(
        self,
        *,
        outing_id: int,
        user_id: int,
        rating: int,
    ) -> None:
        """Record a user's 1–5 rating for an outing (re-rating replaces it)."""
        if not 1 <= rating <= 5:
            raise ValueError("rating must be between 1 and 5.")
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO outing_ratings (outing_id, user_id, rating)
                VALUES ($1, $2, $3)
                ON CONFLICT (outing_id, user_id)
                DO UPDATE SET rating = EXCLUDED.rating
                """,
                outing_id,
                user_id,
                rating,
            )

    async def get_ratings(self, outing_id: int) -> list[asyncpg.Record]:
        """All ratings for an outing."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetch(
                """
                SELECT user_id, rating
                FROM outing_ratings
                WHERE outing_id = $1
                """,
                outing_id,
            )

    async def set_paynow_number(
        self,
        *,
        user_id: int,
        phone_number: str,
        display_name: str | None = None,
    ) -> None:
        """Save or update a user's PayNow phone number."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO paynow_numbers (user_id, phone_number, display_name)
                VALUES ($1, $2, $3)
                ON CONFLICT (user_id)
                DO UPDATE SET phone_number = EXCLUDED.phone_number,
                    display_name = EXCLUDED.display_name,
                    updated_at = NOW()
                """,
                user_id,
                phone_number,
                display_name,
            )

    async def get_paynow_number(self, user_id: int) -> asyncpg.Record | None:
        """Fetch a user's PayNow number, or None."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            return await conn.fetchrow(
                """
                SELECT user_id, phone_number, display_name, updated_at
                FROM paynow_numbers
                WHERE user_id = $1
                """,
                user_id,
            )


def _deleted_count(status: str) -> int:
    """Parse asyncpg's "DELETE n" command status into the row count."""
    try:
        return int(status.rsplit(" ", 1)[1])
    except (IndexError, ValueError):
        return 0
