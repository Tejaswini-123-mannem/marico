"""SQLite callback lifecycle and optional Redis queue cache."""

import hashlib
import json
import logging
import os
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from functools import lru_cache
from time import monotonic
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
LEASE = timedelta(minutes=15)
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5))
CALLBACK_DUE_AT = "COALESCE(c.next_attempt_at, c.due_at)"


UNLIMITED_CALLS = 1_000_000


def max_calls_per_distributor():
    """The per-distributor live-call limit; off unless MARICO_MAX_CALLS_PER_DISTRIBUTOR is a positive number."""
    try:
        value = int(os.getenv("MARICO_MAX_CALLS_PER_DISTRIBUTOR", ""))
    except ValueError:
        return UNLIMITED_CALLS
    return value if value > 0 else UNLIMITED_CALLS


DISTRIBUTOR_LIVE_CALLS = """(
    SELECT COUNT(*) FROM call_attempts busy
    JOIN retailer_master peer ON peer.Retailer_ID = busy.retailer_id
    WHERE busy.result = 'in_progress' AND busy.started_at > :lease_cutoff
      AND peer.Distributor_ID = (SELECT Distributor_ID FROM retailer_master WHERE Retailer_ID = c.retailer_id)
)"""
logger = logging.getLogger(__name__)
CACHE_RETRY_SECONDS = 30
cache_retry_after = {}
REQUEST_SCHEMA = """
CREATE TABLE callback_requests (
    request_key TEXT PRIMARY KEY NOT NULL,
    callback_id TEXT NOT NULL REFERENCES callbacks(callback_id),
    retailer_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    reason TEXT NOT NULL
)
"""


def parse_callback_time(value):
    requested = datetime.fromisoformat(value.removesuffix(" IST").strip())
    if "T" not in value and " " not in value.strip().removesuffix(" IST"):
        raise ValueError("A time is required")
    if requested.tzinfo is None:
        requested = requested.replace(tzinfo=IST)
    return timestamp(requested)


def timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def calling_window(window):
    return tuple(time.fromisoformat(part) for part in window.split("-"))


def callback_time_status(due_at, now, window):
    requested = datetime.fromisoformat(due_at).astimezone(IST)
    start, end = calling_window(window)
    if requested <= now:
        return "CALLBACK_TIME_IN_PAST"
    if not start <= requested.time() < end:
        return "CALLBACK_OUTSIDE_WINDOW"
    return None


def next_callback_attempt(now, window, delay):
    earliest = now.astimezone(IST) + delay
    start, end = calling_window(window)
    if earliest.time() >= end:
        return datetime.combine(earliest.date() + timedelta(days=1), start, IST)
    return max(earliest, datetime.combine(earliest.date(), start, IST))


def ensure_attempt_tables(connection):
    """Create the call_attempts table, which records every live call and doubles as the per-retailer lock."""
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'call_attempts'"
    ).fetchone():
        return
    with connection:
        if not connection.in_transaction:  # otherwise join the caller's transaction
            connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS call_attempts (
                   session_id TEXT PRIMARY KEY,
                   retailer_id TEXT NOT NULL REFERENCES retailer_master(Retailer_ID),
                   source TEXT NOT NULL CHECK (source IN ('outbound', 'callback')),
                   started_at TEXT NOT NULL,
                   answered_at TEXT,
                   finished_at TEXT,
                   result TEXT NOT NULL DEFAULT 'in_progress'
                       CHECK (result IN ('in_progress', 'answered', 'no_answer', 'interrupted'))
               )"""
        )
        connection.execute(
            """CREATE INDEX IF NOT EXISTS call_attempts_retailer_start_idx
               ON call_attempts(retailer_id, started_at)"""
        )
        connection.execute(
            """CREATE INDEX IF NOT EXISTS call_attempts_source_start_idx
               ON call_attempts(source, started_at)"""
        )


def ensure_callback_schema(connection):
    ensure_attempt_tables(connection)
    table_query = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'callback_requests'"
    retry_column_query = "SELECT 1 FROM pragma_table_info('callbacks') WHERE name = 'next_attempt_at'"
    if connection.execute(table_query).fetchone() and connection.execute(retry_column_query).fetchone():
        return
    # Older project databases migrate on first callback use, under a write lock.
    connection.execute("BEGIN IMMEDIATE")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(callbacks)")}
    if "due_at" not in columns:
        for column in ("due_at", "claim_token", "lease_until"):
            connection.execute(f"ALTER TABLE callbacks ADD COLUMN {column} TEXT")
        connection.execute("CREATE INDEX callbacks_due_idx ON callbacks(status, due_at, callback_id)")
        legacy = connection.execute(
            "SELECT callback_id, requested_time FROM callbacks WHERE status = 'scheduled'"
        ).fetchall()
        for row in legacy:
            try:
                due_at = parse_callback_time(row["requested_time"])
            except (ValueError, OverflowError):
                continue
            connection.execute(
                "UPDATE callbacks SET due_at = ? WHERE callback_id = ?", (due_at, row["callback_id"])
            )
    if not connection.execute(table_query).fetchone():
        connection.execute(REQUEST_SCHEMA)
        connection.execute("CREATE INDEX callbacks_retailer_time_idx ON callbacks(retailer_id, due_at)")
        if "request_key" in columns:
            connection.execute(
                """INSERT INTO callback_requests
                   SELECT request_key, callback_id, retailer_id, due_at, reason FROM callbacks
                   WHERE request_key IS NOT NULL AND due_at IS NOT NULL"""
            )
    if "next_attempt_at" not in columns:
        connection.execute("ALTER TABLE callbacks ADD COLUMN next_attempt_at TEXT")
        connection.execute("ALTER TABLE callbacks ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
    connection.commit()


ELIGIBLE = f"""
    {CALLBACK_DUE_AT} <= :now
    AND (c.status = 'scheduled' OR (c.status = 'in_progress' AND c.lease_until <= :now))
    AND p.Do_Not_Call_Flag = 'No'
    AND :local_time >= substr(p.Preferred_Calling_Window, 1, 5)
    AND :local_time < substr(p.Preferred_Calling_Window, 7, 5)
    AND NOT EXISTS (
        SELECT 1 FROM callbacks other
        WHERE other.retailer_id = c.retailer_id AND other.callback_id <> c.callback_id
          AND other.status = 'in_progress' AND other.lease_until > :now
    )
    AND NOT EXISTS (
        SELECT 1 FROM call_attempts live
        WHERE live.retailer_id = c.retailer_id AND live.result = 'in_progress'
          AND live.started_at > :lease_cutoff
    )
    AND """ + DISTRIBUTOR_LIVE_CALLS + """ < :max_active
"""


def queue_parameters(now, max_active=None):
    return {
        "now": timestamp(now), "local_time": now.astimezone(IST).strftime("%H:%M"),
        "lease_cutoff": timestamp(now - LEASE),
        "max_active": max_calls_per_distributor() if max_active is None else max_active,
    }


def due_callbacks(connection, now):
    ensure_callback_schema(connection)
    return [dict(row) for row in connection.execute(
        f"""SELECT c.callback_id, c.retailer_id, r.Retailer_Name AS retailer_name,
                   c.requested_time, c.due_at, c.next_attempt_at, c.reason
            FROM callbacks c JOIN retailer_master r ON r.Retailer_ID = c.retailer_id
            JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
            WHERE {ELIGIBLE} ORDER BY {CALLBACK_DUE_AT}, c.callback_id LIMIT 100""",
        queue_parameters(now),
    )]


def callback_history(connection, now):
    ensure_callback_schema(connection)
    return [dict(row) for row in connection.execute(
        f"""SELECT c.callback_id, c.retailer_id, r.Retailer_Name AS retailer_name,
                   c.requested_time, c.due_at, c.next_attempt_at, c.reason, c.status,
                   CASE
                       WHEN {ELIGIBLE} THEN 'ready'
                       WHEN c.status = 'in_progress' AND c.lease_until > :now THEN 'in_progress'
                       WHEN c.status NOT IN ('scheduled', 'in_progress') THEN c.status
                       WHEN p.Do_Not_Call_Flag = 'Yes' THEN 'dnd'
                       WHEN c.due_at IS NULL THEN 'needs_time'
                       WHEN c.next_attempt_at > :now THEN 'retry_scheduled'
                       WHEN c.due_at > :now THEN 'scheduled'
                       WHEN :local_time < substr(p.Preferred_Calling_Window, 1, 5)
                         OR :local_time >= substr(p.Preferred_Calling_Window, 7, 5) THEN 'outside_window'
                       WHEN {DISTRIBUTOR_LIVE_CALLS} >= :max_active THEN 'distributor_busy'
                       ELSE 'retailer_busy'
                   END AS availability
            FROM callbacks c JOIN retailer_master r ON r.Retailer_ID = c.retailer_id
            JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
            WHERE c.status <> 'cancelled'
            ORDER BY availability = 'ready' DESC,
                     CASE WHEN availability = 'ready' THEN {CALLBACK_DUE_AT} END,
                     CASE WHEN availability <> 'ready' THEN c.created_at END DESC,
                     c.callback_id LIMIT 100""",
        queue_parameters(now),
    )]


def load_callback_preview(connection, callback_id, retailer_id):
    ensure_callback_schema(connection)
    return connection.execute(
        """SELECT c.requested_time, c.reason FROM callbacks c
           JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
           WHERE c.callback_id = ? AND c.retailer_id = ? AND c.status = 'scheduled'
             AND p.Do_Not_Call_Flag = 'No'""",
        (callback_id, retailer_id),
    ).fetchone()


def claim_callback(connection, callback_id, retailer_id, token, now):
    ensure_callback_schema(connection)
    return connection.execute(
        f"""UPDATE callbacks SET status = 'in_progress', claim_token = :token, lease_until = :lease
            WHERE callback_id = (
                SELECT c.callback_id FROM callbacks c
                JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
                WHERE c.callback_id = :callback_id AND c.retailer_id = :retailer_id
                  AND {ELIGIBLE}
            )
            RETURNING requested_time, reason""",
        queue_parameters(now) | {
            "callback_id": callback_id, "retailer_id": retailer_id, "token": token,
            "lease": timestamp(now + LEASE),
        },
    ).fetchone()


def finish_callback(connection, callback_id, token, status, *, now=None):
    if now is not None and status in ("no_answer", "interrupted"):
        row = connection.execute(
            """SELECT c.retry_count, p.Preferred_Calling_Window AS calling_window
               FROM callbacks c JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
               WHERE c.callback_id = ? AND c.claim_token = ? AND c.status = 'in_progress'""",
            (callback_id, token),
        ).fetchone()
        if row is None:
            return None
        if row["retry_count"] < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[row["retry_count"]]
            next_attempt_at = timestamp(next_callback_attempt(now, row["calling_window"], delay))
            return connection.execute(
                """UPDATE callbacks SET status = 'scheduled', claim_token = NULL, lease_until = NULL,
                       next_attempt_at = ?, retry_count = retry_count + 1
                   WHERE callback_id = ? AND claim_token = ? AND status = 'in_progress'
                   RETURNING status, next_attempt_at""",
                (next_attempt_at, callback_id, token),
            ).fetchone()
    return connection.execute(
        """UPDATE callbacks SET status = ?, claim_token = NULL, lease_until = NULL,
               next_attempt_at = CASE WHEN ? = 'scheduled' THEN next_attempt_at END
           WHERE callback_id = ? AND claim_token = ? AND status = 'in_progress'
           RETURNING status, next_attempt_at""",
        (status, status, callback_id, token),
    ).fetchone()


def cancel_callback(connection, callback_id, now):
    ensure_callback_schema(connection)
    cancelled = connection.execute(
        """UPDATE callbacks SET status = 'cancelled', claim_token = NULL, lease_until = NULL
           WHERE callback_id = ? AND (status <> 'in_progress' OR lease_until <= ?)
           RETURNING callback_id""",
        (callback_id, timestamp(now)),
    ).fetchone()
    if cancelled:
        return "cancelled"
    exists = connection.execute(
        "SELECT 1 FROM callbacks WHERE callback_id = ?", (callback_id,)
    ).fetchone()
    return "in_progress" if exists else "missing"


@lru_cache
def redis_client(url):
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return Redis.from_url(
        url, decode_responses=True, socket_timeout=0.25, socket_connect_timeout=0.25,
        retry=Retry(NoBackoff(), 0),
    )


@contextmanager
def cache_connection():
    url = os.getenv("REDIS_URL")
    if not url or monotonic() < cache_retry_after.get(url, 0):
        yield None
        return
    from redis.exceptions import RedisError

    try:
        yield redis_client(url)
    except (RedisError, ValueError):
        cache_retry_after[url] = monotonic() + CACHE_RETRY_SECONDS
        logger.debug("Callback queue cache unavailable")


def queue_key(path, view="due"):
    identity = os.getenv("MARICO_CACHE_NAMESPACE") or str(path.resolve())
    digest = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return f"marico:{digest}:{view}-callbacks"


def read_cached_queue(path, view="due"):
    with cache_connection() as cache:
        if cache:
            value = cache.get(queue_key(path, view))
            if value is not None:
                return json.loads(value)
    return None


def cache_queue(path, rows, view="due"):
    with cache_connection() as cache:
        if cache:
            cache.set(queue_key(path, view), json.dumps(rows), ex=2)


def invalidate_queue(path):
    with cache_connection() as cache:
        if cache:
            cache.delete(queue_key(path), queue_key(path, "history"))
