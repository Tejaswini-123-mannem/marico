"""Test the deterministic parts of the six scenarios against a database copy."""

import json
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from load_data import ROOT, build_database
from pre_call import IST, build_pre_call_brief
from tools import CallSession, open_database


class TelecallingToolsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(TemporaryDirectory())
        cls.fixture = Path(directory) / "fixture.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", cls.fixture)

    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "marico.db"
        shutil.copyfile(self.fixture, self.database)
        self.session = CallSession("R002", self.database)

    def test_language_context_and_dnd(self):
        now = datetime(2026, 12, 7, 17, 30, tzinfo=IST)
        brief = build_pre_call_brief("R002", self.database, now=now)
        self.assertEqual(brief["preferred_language"], "Hindi")
        self.assertTrue(brief["within_calling_window"])
        self.assertFalse(brief["blocked"])
        dnd = build_pre_call_brief("R001", self.database, now=now)
        self.assertTrue(dnd["blocked"])
        self.assertFalse(dnd["within_calling_window"])
        # The spoken Hindi-to-English switch is exercised in the live integration.

    def test_out_of_stock_returns_local_alternatives(self):
        result = self.session.search_catalogue_and_stock("P012")["matches"][0]
        self.assertEqual(result["available_stock_units"], 0)
        self.assertEqual(len(result["alternatives"]), 2)
        for item in result["alternatives"]:
            self.assertGreater(item["available_stock_units"], 0)
            self.assertTrue(item["brand"] == result["brand"] or item["category"] == result["category"])
            with open_database(self.database) as connection:
                stock = connection.execute(
                    "SELECT Available_Stock_Units FROM distributor_inventory WHERE Distributor_ID = ? AND SKU_ID = ?",
                    (self.session.distributor_id, item["sku_id"]),
                ).fetchone()[0]
            self.assertEqual(item["available_stock_units"], stock)

    def test_complaint_saves_escalation(self):
        result = self.session.log_escalation("previous_order", "Retailer received the wrong pack size")
        with open_database(self.database) as connection:
            record = connection.execute(
                "SELECT * FROM escalations WHERE ticket_id = ?", (result["ticket_id"],)
            ).fetchone()
        self.assertEqual(record["retailer_id"], "R002")
        self.assertEqual(record["category"], "previous_order")
        self.assertEqual(record["summary"], result["summary"])

    def test_quantity_change_overwrites_and_requires_updated_readback(self):
        original = self.session.update_cart_item("P001", 5, "piece")
        self.session.get_cart_summary()
        updated = self.session.update_cart_item("P001", 8, "pieces")
        self.assertEqual(len(updated["items"]), 1)
        line = updated["items"][0]
        self.assertEqual(line["quantity"], 8)
        self.assertEqual(updated["total_billing_value_inr"], original["items"][0]["billing_price_inr"] * 8)
        self.assertEqual(self.session.confirm_and_submit_order(True)["status"], "READBACK_REQUIRED")
        self.session.get_cart_summary()
        self.assertEqual(self.session.confirm_and_submit_order(False)["status"], "CONFIRMATION_REQUIRED")
        confirmed = self.session.confirm_and_submit_order(True)
        self.assertEqual(confirmed["status"], "CONFIRMED")
        self.assertEqual(self.session.get_cart_summary()["items"], [])
        with open_database(self.database) as connection:
            order = connection.execute(
                "SELECT * FROM orders WHERE order_id = ?", (confirmed["order_id"],)
            ).fetchone()
            stock = connection.execute(
                "SELECT Available_Stock_Units FROM distributor_inventory WHERE Distributor_ID = 'D001' AND SKU_ID = 'P001'"
            ).fetchone()[0]
        self.assertEqual(json.loads(order["items_json"]), [line])
        self.assertEqual(stock, 126)

    def test_boxes_require_clarification(self):
        result = self.session.update_cart_item("P001", 10, "boxes")
        self.assertEqual(result, {"status": "CLARIFICATION_REQUIRED", "expected_unit": "piece"})
        self.assertEqual(self.session.get_cart_summary()["items"], [])
        self.assertEqual(self.session.update_cart_item("P001", 10, "pieces")["status"], "OK")
        self.assertEqual(self.session.update_cart_item("P001", 0, "pieces")["items"], [])

    def test_refusal_persists_callback_without_order(self):
        result = self.session.schedule_callback("2026-12-08 17:30 IST", "Retailer busy")
        with open_database(self.database) as connection:
            record = connection.execute(
                "SELECT * FROM callbacks WHERE callback_id = ?", (result["callback_id"],)
            ).fetchone()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
        self.assertEqual(record["retailer_id"], "R002")
        self.assertEqual(record["requested_time"], result["requested_time"])
        self.assertEqual(record["status"], "scheduled")

    def test_stock_moq_and_concurrent_orders(self):
        with open_database(self.database) as connection:
            connection.execute("UPDATE product_master SET MOQ_Units = 2 WHERE SKU_ID = 'P001'")
        self.assertEqual(self.session.update_cart_item("P001", 1, "piece")["status"], "BELOW_MOQ")
        self.assertEqual(
            self.session.update_cart_item("P001", 135, "piece"),
            {"status": "INSUFFICIENT_STOCK", "available_stock_units": 134},
        )
        other = CallSession("R002", self.database)
        self.assertNotEqual(self.session.session_id, other.session_id)
        self.session.update_cart_item("P001", 130, "pieces")
        self.assertEqual(other.get_cart_summary()["items"], [])
        other.update_cart_item("P002", 5, "pieces")
        other.update_cart_item("P001", 130, "pieces")
        self.session.get_cart_summary()
        other.get_cart_summary()
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(self.session.confirm_and_submit_order, True)
            second = executor.submit(other.confirm_and_submit_order, True)
            statuses = {first.result()["status"], second.result()["status"]}
        self.assertEqual(statuses, {"CONFIRMED", "INSUFFICIENT_STOCK"})
        expected_p002 = 86 if second.result()["status"] == "CONFIRMED" else 91
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
            stocks = connection.execute(
                """SELECT Available_Stock_Units, Stock_Status FROM distributor_inventory
                   WHERE Distributor_ID = 'D001' AND SKU_ID IN ('P001', 'P002') ORDER BY SKU_ID"""
            ).fetchall()
        self.assertEqual([tuple(row) for row in stocks], [(4, "Low stock"), (expected_p002, "Available")])


if __name__ == "__main__":
    unittest.main()
