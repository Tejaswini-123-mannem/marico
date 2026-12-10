"""Soft stock holds, order idempotency and the DMS outbox, migrated lazily."""

from datetime import datetime, timedelta, timezone

HOLD_TTL = timedelta(minutes=10)

# Raw stock minus unexpired holds from every session except :session_id.
# Bind :session_id (use '' for "no session") and :now (UTC ISO timestamp).
EFFECTIVE_STOCK_SQL = """MAX(0, i.Available_Stock_Units - COALESCE((
    SELECT SUM(h.reserved_qty) FROM stock_reservations h
    WHERE h.distributor_id = i.Distributor_ID AND h.sku_id = i.SKU_ID
      AND h.session_id <> :session_id AND h.expires_at > :now
), 0))"""


def utc_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def ensure_stock_schema(connection):
    """Create the hold and outbox tables and the order idempotency column if missing."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    columns = {row[1] for row in connection.execute("PRAGMA table_info(orders)")}
    if {"stock_reservations", "dms_outbox"} <= tables and "idempotency_key" in columns:
        return
    with connection:
        if not connection.in_transaction:  # otherwise join the caller's transaction
            connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS stock_reservations (
                   reservation_id TEXT PRIMARY KEY,
                   session_id TEXT NOT NULL,
                   distributor_id TEXT NOT NULL,
                   retailer_id TEXT NOT NULL,
                   sku_id TEXT NOT NULL,
                   reserved_qty INTEGER NOT NULL CHECK (reserved_qty > 0),
                   expires_at TEXT NOT NULL
               )"""
        )
        connection.execute(
            """CREATE INDEX IF NOT EXISTS idx_res_dist_sku
               ON stock_reservations(distributor_id, sku_id, expires_at)"""
        )
        connection.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_res_session_sku
               ON stock_reservations(session_id, distributor_id, sku_id)"""
        )
        if "idempotency_key" not in {row[1] for row in connection.execute("PRAGMA table_info(orders)")}:
            connection.execute("ALTER TABLE orders ADD COLUMN idempotency_key TEXT")
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idempotency ON orders(idempotency_key)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS dms_outbox (
                   outbox_id TEXT PRIMARY KEY,
                   idempotency_key TEXT UNIQUE NOT NULL,
                   distributor_id TEXT NOT NULL,
                   order_id TEXT NOT NULL,
                   payload_json TEXT NOT NULL,
                   sync_status TEXT DEFAULT 'PENDING',
                   created_at TEXT NOT NULL
               )"""
        )


def purge_expired_holds(connection, now: datetime):
    connection.execute("DELETE FROM stock_reservations WHERE expires_at <= ?", (utc_timestamp(now),))


def release_session_reservations(connection, session_id: str) -> int:
    """Drop every hold a session still has; safe to call after an order or on disconnect."""
    ensure_stock_schema(connection)
    return connection.execute(
        "DELETE FROM stock_reservations WHERE session_id = ?", (session_id,)
    ).rowcount
