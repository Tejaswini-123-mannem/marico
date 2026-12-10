"""Deterministic catalogue, cart and persistence tools for one call session."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from callback_queue import IST, callback_time_status, ensure_callback_schema, invalidate_queue, parse_callback_time
from load_data import ROOT
from stock_holds import (
    EFFECTIVE_STOCK_SQL, HOLD_TTL, ensure_stock_schema, purge_expired_holds,
    release_session_reservations, utc_timestamp,
)


@contextmanager
def open_database(path: Path):
    uri = Path(path).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        with connection:
            yield connection


CATALOGUE_SQL = """
    SELECT p.SKU_ID AS sku_id, p.Brand AS brand, p.Product_Name AS product,
           p.Pack_Size AS pack_size, p.Category AS category,
           p.Distributor_Billing_Price_INR AS billing_price_inr,
           p.Selling_Unit AS selling_unit, p.MOQ_Units AS moq_units,
           """ + EFFECTIVE_STOCK_SQL + """ AS available_stock_units
    FROM product_master p JOIN distributor_inventory i USING (SKU_ID)
    WHERE i.Distributor_ID = :distributor_id
"""
UNIT_ALIASES = {
    "piece": {"piece", "pieces", "pc", "pcs"},
    "sachet": {"sachet", "sachets"},
    "1-litre pack": {"1 litre pack", "1 litre packs", "1 liter pack", "1 liter packs"},
    "5-litre pack": {"5 litre pack", "5 litre packs", "5 liter pack", "5 liter packs"},
}
PACK_MEASURE = re.compile(r"\b(\d+(?:[.,]\d+)?)\s*(ml|mg|kg|g|l)\b")


def money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def cart_snapshot(items) -> dict:
    lines = [item.copy() for item in items]
    total = sum((Decimal(str(item["line_total_inr"])) for item in lines), Decimal("0"))
    return {"items": lines, "total_billing_value_inr": money(total)}


class CallSession:
    """Keep the model's tools bound to a backend-selected retailer and cart."""

    def __init__(self, retailer_id: str, database_path: Path = ROOT / "marico.db", *, clock=None, preview=False):
        self.database_path = database_path
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.preview = preview
        with open_database(database_path) as connection:
            ensure_stock_schema(connection)
            retailer = connection.execute(
                "SELECT Distributor_ID FROM retailer_master WHERE Retailer_ID = ?",
                (retailer_id,),
            ).fetchone()
        if retailer is None:
            raise LookupError(f"Unknown retailer: {retailer_id}")
        self.session_id = str(uuid4())
        self.retailer_id = retailer_id
        self.distributor_id = retailer["Distributor_ID"]
        self._cart = {}
        self._stock_shortages = {}
        self._summary_read = False
        self._order_seq = 0
        self._lock = Lock()

    def _stock_params(self, now):
        return {
            "distributor_id": self.distributor_id,
            "session_id": self.session_id,
            "now": utc_timestamp(now),
        }

    def _stock_item(self, connection, sku_id, now):
        return connection.execute(
            CATALOGUE_SQL + " AND p.SKU_ID = :sku_id", self._stock_params(now) | {"sku_id": sku_id}
        ).fetchone()

    def release_reservations(self) -> int:
        """Release this session's stock holds, for example when the call ends."""
        if self.preview:
            return 0
        with self._lock, open_database(self.database_path) as connection:
            return release_session_reservations(connection, self.session_id)

    def _order_key(self, sequence):
        key = f"{self.distributor_id}:{self.retailer_id}:{self.session_id}"
        return key if sequence == 0 else f"{key}:{sequence + 1}"

    def _record_stock_shortage(self, item, requested, available):
        sku_id = item["sku_id"]
        previous = self._stock_shortages.get(sku_id)
        if previous:
            requested = max(requested, previous["requested_quantity"])
        self._stock_shortages[sku_id] = {
            "sku_id": sku_id,
            "product": item["product"],
            "pack_size": item["pack_size"],
            "selling_unit": item["selling_unit"],
            "requested_quantity": requested,
            "available_stock_units": available,
            "shortfall_units": requested - available,
        }

    def stock_shortages(self):
        with self._lock:
            return [item.copy() for item in self._stock_shortages.values()]

    def search_catalogue_and_stock(self, query: str) -> dict:
        terms = re.findall(r"\w+", PACK_MEASURE.sub(r"\1\2", query.casefold()))
        matches = []
        if not terms:
            return {"status": "INVALID_QUERY", "matches": matches}
        with open_database(self.database_path) as connection:
            catalogue = [
                dict(row) for row in connection.execute(
                    CATALOGUE_SQL + " ORDER BY p.SKU_ID", self._stock_params(self._clock())
                )
            ]
        for item in catalogue:
            searchable = PACK_MEASURE.sub(r"\1\2", " ".join(item[key] for key in (
                "sku_id", "brand", "product", "pack_size", "category"
            )).casefold())
            if not all(term in searchable for term in terms):
                continue
            match = item.copy()
            if item["available_stock_units"] == 0:
                alternatives = [
                    candidate for candidate in catalogue
                    if candidate["available_stock_units"] >= candidate["moq_units"]
                    and (candidate["brand"] == item["brand"] or candidate["category"] == item["category"])
                ]
                alternatives.sort(key=lambda candidate: (
                    candidate["category"] != item["category"],
                    candidate["brand"] != item["brand"],
                    -candidate["available_stock_units"],
                    candidate["sku_id"],
                ))
                match["alternatives"] = alternatives[:2]
            matches.append(match)
        return {"status": "OK", "matches": matches}

    def update_cart_item(self, sku_id: str, quantity: int, unit_mentioned: str) -> dict:
        if type(quantity) is not int or quantity < 0:
            return {"status": "INVALID_QUANTITY"}
        sku_id = sku_id.strip().upper()
        with self._lock:
            now = self._clock()
            with open_database(self.database_path) as connection:
                # One write transaction covers the stock check and the hold, so two
                # sessions cannot both reserve the last units. Preview checks stay read-only.
                if not self.preview:
                    connection.execute("BEGIN IMMEDIATE")
                    purge_expired_holds(connection, now)
                product = self._stock_item(connection, sku_id, now)
                if product is None:
                    return {"status": "SKU_NOT_FOUND"}
                selling_unit = product["selling_unit"]
                unit = " ".join(unit_mentioned.casefold().replace("-", " ").split())
                if unit not in UNIT_ALIASES.get(selling_unit, {selling_unit.casefold()}):
                    return {"status": "CLARIFICATION_REQUIRED", "expected_unit": selling_unit}
                if quantity > product["available_stock_units"]:
                    self._record_stock_shortage(product, quantity, product["available_stock_units"])
                    return {"status": "INSUFFICIENT_STOCK", "available_stock_units": product["available_stock_units"]}
                if 0 < quantity < product["moq_units"]:
                    return {"status": "BELOW_MOQ", "moq_units": product["moq_units"]}
                if not self.preview and quantity == 0:
                    connection.execute(
                        "DELETE FROM stock_reservations WHERE session_id = ? AND distributor_id = ? AND sku_id = ?",
                        (self.session_id, self.distributor_id, sku_id),
                    )
                elif not self.preview:
                    connection.execute(
                        """INSERT INTO stock_reservations (reservation_id, session_id, distributor_id,
                                                           retailer_id, sku_id, reserved_qty, expires_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(session_id, distributor_id, sku_id) DO UPDATE
                           SET reserved_qty = excluded.reserved_qty, expires_at = excluded.expires_at""",
                        (str(uuid4()), self.session_id, self.distributor_id, self.retailer_id,
                         sku_id, quantity, utc_timestamp(now + HOLD_TTL)),
                    )
            if quantity:
                price = product["billing_price_inr"]
                self._cart[sku_id] = {
                    "sku_id": sku_id,
                    "product": product["product"],
                    "pack_size": product["pack_size"],
                    "quantity": quantity,
                    "selling_unit": selling_unit,
                    "billing_price_inr": price,
                    "line_total_inr": money(Decimal(str(price)) * quantity),
                }
            else:
                self._cart.pop(sku_id, None)
            self._summary_read = False
            return {"status": "OK", **cart_snapshot(self._cart.values())}

    def get_cart_summary(self) -> dict:
        with self._lock:
            self._summary_read = bool(self._cart)
            return {"status": "OK", **cart_snapshot(self._cart.values())}

    @staticmethod
    def _receipt(row):
        return {
            "order_id": row["order_id"],
            "retailer_id": row["retailer_id"],
            "distributor_id": row["distributor_id"],
            "items": json.loads(row["items_json"]),
            "total_billing_value_inr": float(row["total_billing_value_inr"]),
            "confirmation_status": row["confirmation_status"],
            "created_at": row["created_at"],
        }

    def _stored_order(self, connection, key):
        return connection.execute(
            """SELECT order_id, retailer_id, distributor_id, items_json, total_billing_value_inr,
                      confirmation_status, created_at FROM orders WHERE idempotency_key = ?""",
            (key,),
        ).fetchone()

    def confirm_and_submit_order(self, retailer_confirmed: bool) -> dict:
        if self.preview:
            return {"status": "PREVIEW_ONLY"}
        with self._lock:
            if retailer_confirmed is not True:
                return {"status": "CONFIRMATION_REQUIRED"}
            if not self._cart:
                if self._order_seq:
                    # A repeated confirmation after success returns the saved receipt.
                    with open_database(self.database_path) as connection:
                        previous = self._stored_order(connection, self._order_key(self._order_seq - 1))
                    if previous:
                        return {"status": "CONFIRMED", **self._receipt(previous), "idempotent_replay": True}
                return {"status": "EMPTY_CART"}
            if not self._summary_read:
                return {"status": "READBACK_REQUIRED"}

            key = self._order_key(self._order_seq)
            now = self._clock()
            payload = {
                "order_id": str(uuid4()),
                "retailer_id": self.retailer_id,
                "distributor_id": self.distributor_id,
                **cart_snapshot(self._cart.values()),
                "confirmation_status": "confirmed",
            }
            with open_database(self.database_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = self._stored_order(connection, key)
                if existing:
                    # An earlier attempt committed; never deduct stock twice.
                    self._cart.clear()
                    self._summary_read = False
                    self._order_seq += 1
                    return {"status": "CONFIRMED", **self._receipt(existing), "idempotent_replay": True}
                purge_expired_holds(connection, now)
                first_shortage = None
                for item in payload["items"]:
                    product = self._stock_item(connection, item["sku_id"], now)
                    available = product["available_stock_units"] if product else 0
                    if item["quantity"] > available:
                        self._record_stock_shortage(item, item["quantity"], available)
                        if first_shortage is None:
                            first_shortage = {
                                "status": "INSUFFICIENT_STOCK",
                                "sku_id": item["sku_id"],
                                "available_stock_units": available,
                            }
                if first_shortage:
                    self._summary_read = False
                    return first_shortage
                for item in payload["items"]:
                    connection.execute(
                        """UPDATE distributor_inventory
                           SET Available_Stock_Units = Available_Stock_Units - ?,
                               Stock_Status = CASE
                                   WHEN Available_Stock_Units - ? = 0 THEN 'Out of stock'
                                   WHEN Available_Stock_Units - ? <= 15 THEN 'Low stock'
                                   ELSE 'Available' END,
                               Last_Updated = ?
                           WHERE Distributor_ID = ? AND SKU_ID = ?""",
                        (item["quantity"], item["quantity"], item["quantity"],
                         now.astimezone(IST).date().isoformat(),
                         self.distributor_id, item["sku_id"]),
                    )
                saved = connection.execute(
                    """INSERT INTO orders (order_id, retailer_id, distributor_id, items_json,
                                           total_billing_value_inr, confirmation_status, idempotency_key, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING created_at""",
                    (payload["order_id"], self.retailer_id, self.distributor_id,
                     json.dumps(payload["items"], ensure_ascii=False),
                     payload["total_billing_value_inr"], payload["confirmation_status"], key,
                     now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
                ).fetchone()
                payload["created_at"] = saved["created_at"]
                connection.execute(
                    """INSERT INTO dms_outbox (outbox_id, idempotency_key, distributor_id, order_id,
                                               payload_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (str(uuid4()), key, self.distributor_id, payload["order_id"],
                     json.dumps(payload, ensure_ascii=False), utc_timestamp(now)),
                )
                connection.execute(
                    "DELETE FROM stock_reservations WHERE session_id = ?", (self.session_id,)
                )
            self._cart.clear()
            self._summary_read = False
            self._order_seq += 1
            return {"status": "CONFIRMED", **payload}

    def schedule_callback(self, requested_time: str, reason: str, *, request_key: str | None = None) -> dict:
        requested_time, reason = requested_time.strip(), reason.strip()
        if not requested_time or not reason:
            return {"status": "DETAILS_REQUIRED"}
        try:
            due_at = parse_callback_time(requested_time)
        except (ValueError, OverflowError):
            return {"status": "INVALID_CALLBACK_TIME", "expected": "YYYY-MM-DD HH:MM IST"}
        with open_database(self.database_path) as connection:
            ensure_callback_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            request = connection.execute(
                """SELECT callback_id, retailer_id, due_at, reason
                   FROM callback_requests WHERE request_key = ?""",
                (request_key,),
            ).fetchone()
            if request and (request["retailer_id"], request["due_at"], request["reason"]) != (
                self.retailer_id, due_at, reason
            ):
                return {"status": "IDEMPOTENCY_CONFLICT"}
            if request is None:
                window = connection.execute(
                    "SELECT Preferred_Calling_Window FROM retailer_preferences WHERE Retailer_ID = ?",
                    (self.retailer_id,),
                ).fetchone()[0]
                if status := callback_time_status(due_at, self._clock(), window):
                    return {"status": status, "calling_window_ist": window}
            saved = connection.execute(
                """SELECT callback_id, retailer_id, requested_time, reason, due_at, created_at, status
                   FROM callbacks WHERE callback_id = ?
                     OR (retailer_id = ? AND due_at = ? AND status <> 'cancelled')
                   ORDER BY (callback_id = ?) DESC NULLS LAST, created_at, callback_id LIMIT 1""",
                (request["callback_id"] if request else None, self.retailer_id, due_at,
                 request["callback_id"] if request else None),
            ).fetchone()
            if saved is None:
                saved = connection.execute(
                    """INSERT INTO callbacks (callback_id, retailer_id, requested_time, reason, status, due_at)
                       VALUES (?, ?, ?, ?, 'scheduled', ?)
                       RETURNING callback_id, retailer_id, requested_time, reason, due_at, created_at, status""",
                    (str(uuid4()), self.retailer_id, requested_time, reason, due_at),
                ).fetchone()
            if request_key and request is None:
                connection.execute(
                    """INSERT INTO callback_requests (request_key, callback_id, retailer_id, due_at, reason)
                       VALUES (?, ?, ?, ?, ?)""",
                    (request_key, saved["callback_id"], self.retailer_id, due_at, reason),
                )
        invalidate_queue(self.database_path)
        return dict(saved)

    def log_escalation(self, category: str, summary: str) -> dict:
        if self.preview:
            return {"status": "PREVIEW_ONLY"}
        category, summary = category.strip(), summary.strip()
        if not category or not summary:
            return {"status": "DETAILS_REQUIRED"}
        ticket_id = str(uuid4())
        with open_database(self.database_path) as connection:
            saved = connection.execute(
                """INSERT INTO escalations (ticket_id, retailer_id, category, summary)
                   VALUES (?, ?, ?, ?) RETURNING created_at""",
                (ticket_id, self.retailer_id, category, summary),
            ).fetchone()
        return {
            "status": "logged", "ticket_id": ticket_id, "retailer_id": self.retailer_id,
            "category": category, "summary": summary, "created_at": saved["created_at"],
        }
