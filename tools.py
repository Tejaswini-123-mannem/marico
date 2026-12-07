"""Deterministic catalogue, cart and persistence tools for one call session."""

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from threading import Lock
from uuid import uuid4

from load_data import ROOT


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
           i.Available_Stock_Units AS available_stock_units
    FROM product_master p JOIN distributor_inventory i USING (SKU_ID)
    WHERE i.Distributor_ID = ?
"""
UNIT_ALIASES = {
    "piece": {"piece", "pieces", "pc", "pcs"},
    "sachet": {"sachet", "sachets"},
    "1-litre pack": {"1 litre pack", "1 litre packs", "1 liter pack", "1 liter packs"},
    "5-litre pack": {"5 litre pack", "5 litre packs", "5 liter pack", "5 liter packs"},
}


def money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def cart_snapshot(items) -> dict:
    lines = [item.copy() for item in items]
    total = sum((Decimal(str(item["line_total_inr"])) for item in lines), Decimal("0"))
    return {"items": lines, "total_billing_value_inr": money(total)}


class CallSession:
    """Keep the model's tools bound to a backend-selected retailer and cart."""

    def __init__(self, retailer_id: str, database_path: Path = ROOT / "marico.db"):
        self.database_path = database_path
        with open_database(database_path) as connection:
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
        self._summary_read = False
        self._lock = Lock()

    def _stock_item(self, connection, sku_id):
        return connection.execute(
            CATALOGUE_SQL + " AND p.SKU_ID = ?", (self.distributor_id, sku_id)
        ).fetchone()

    def search_catalogue_and_stock(self, query: str) -> dict:
        terms = re.findall(r"\w+", query.casefold())
        matches = []
        if not terms:
            return {"status": "INVALID_QUERY", "matches": matches}
        with open_database(self.database_path) as connection:
            catalogue = [
                dict(row) for row in connection.execute(
                    CATALOGUE_SQL + " ORDER BY p.SKU_ID", (self.distributor_id,)
                )
            ]
        for item in catalogue:
            searchable = " ".join(item[key] for key in (
                "sku_id", "brand", "product", "pack_size", "category"
            )).casefold()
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
            with open_database(self.database_path) as connection:
                product = self._stock_item(connection, sku_id)
            if product is None:
                return {"status": "SKU_NOT_FOUND"}
            selling_unit = product["selling_unit"]
            unit = " ".join(unit_mentioned.casefold().replace("-", " ").split())
            if unit not in UNIT_ALIASES.get(selling_unit, {selling_unit.casefold()}):
                return {"status": "CLARIFICATION_REQUIRED", "expected_unit": selling_unit}
            if quantity > product["available_stock_units"]:
                return {"status": "INSUFFICIENT_STOCK", "available_stock_units": product["available_stock_units"]}
            if 0 < quantity < product["moq_units"]:
                return {"status": "BELOW_MOQ", "moq_units": product["moq_units"]}
            if quantity == 0:
                self._cart.pop(sku_id, None)
            else:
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
            self._summary_read = False
            return {"status": "OK", **cart_snapshot(self._cart.values())}

    def get_cart_summary(self) -> dict:
        with self._lock:
            self._summary_read = bool(self._cart)
            return {"status": "OK", **cart_snapshot(self._cart.values())}

    def confirm_and_submit_order(self, retailer_confirmed: bool) -> dict:
        with self._lock:
            if retailer_confirmed is not True:
                return {"status": "CONFIRMATION_REQUIRED"}
            if not self._cart:
                return {"status": "EMPTY_CART"}
            if not self._summary_read:
                return {"status": "READBACK_REQUIRED"}

            payload = {
                "order_id": str(uuid4()),
                "retailer_id": self.retailer_id,
                "distributor_id": self.distributor_id,
                **cart_snapshot(self._cart.values()),
                "confirmation_status": "confirmed",
            }
            with open_database(self.database_path) as connection:
                connection.execute("BEGIN IMMEDIATE")
                for item in payload["items"]:
                    product = self._stock_item(connection, item["sku_id"])
                    available = product["available_stock_units"] if product else 0
                    if item["quantity"] > available:
                        self._summary_read = False
                        return {
                            "status": "INSUFFICIENT_STOCK",
                            "sku_id": item["sku_id"],
                            "available_stock_units": available,
                        }
                for item in payload["items"]:
                    connection.execute(
                        """UPDATE distributor_inventory
                           SET Available_Stock_Units = Available_Stock_Units - ?,
                               Stock_Status = CASE
                                   WHEN Available_Stock_Units - ? = 0 THEN 'Out of stock'
                                   WHEN Available_Stock_Units - ? <= 15 THEN 'Low stock'
                                   ELSE 'Available' END
                           WHERE Distributor_ID = ? AND SKU_ID = ?""",
                        (item["quantity"], item["quantity"], item["quantity"],
                         self.distributor_id, item["sku_id"]),
                    )
                saved = connection.execute(
                    """INSERT INTO orders (order_id, retailer_id, distributor_id, items_json,
                                           total_billing_value_inr, confirmation_status)
                       VALUES (?, ?, ?, ?, ?, ?) RETURNING created_at""",
                    (payload["order_id"], self.retailer_id, self.distributor_id,
                     json.dumps(payload["items"], ensure_ascii=False),
                     payload["total_billing_value_inr"], payload["confirmation_status"]),
                ).fetchone()
                payload["created_at"] = saved["created_at"]
            self._cart.clear()
            self._summary_read = False
            return {"status": "CONFIRMED", **payload}

    def schedule_callback(self, requested_time: str, reason: str) -> dict:
        requested_time, reason = requested_time.strip(), reason.strip()
        if not requested_time or not reason:
            return {"status": "DETAILS_REQUIRED"}
        callback_id = str(uuid4())
        with open_database(self.database_path) as connection:
            saved = connection.execute(
                """INSERT INTO callbacks (callback_id, retailer_id, requested_time, reason, status)
                   VALUES (?, ?, ?, ?, 'scheduled') RETURNING created_at""",
                (callback_id, self.retailer_id, requested_time, reason),
            ).fetchone()
        return {
            "status": "scheduled", "callback_id": callback_id, "retailer_id": self.retailer_id,
            "requested_time": requested_time, "reason": reason, "created_at": saved["created_at"],
        }

    def log_escalation(self, category: str, summary: str) -> dict:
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
