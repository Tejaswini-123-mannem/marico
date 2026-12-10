"""Soft stock holds, order idempotency and the DMS outbox."""

import json
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from load_data import ROOT, build_database
from pre_call import build_pre_call_brief
from tools import CallSession, open_database


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


class StockHoldsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(TemporaryDirectory())
        cls.fixture = Path(directory) / "fixture.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", cls.fixture)

    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "marico.db"
        shutil.copyfile(self.fixture, self.database)
        self.clock = Clock()
        # R002 and R003 share distributor D001.
        self.first = CallSession("R002", self.database, clock=self.clock)
        self.second = CallSession("R003", self.database, clock=self.clock)
        self.assertEqual(self.first.distributor_id, self.second.distributor_id)

    def stock(self, sku="P001"):
        with open_database(self.database) as connection:
            return connection.execute(
                "SELECT Available_Stock_Units FROM distributor_inventory WHERE Distributor_ID = ? AND SKU_ID = ?",
                (self.first.distributor_id, sku),
            ).fetchone()[0]

    def visible(self, session, sku="P001"):
        match = session.search_catalogue_and_stock(sku)["matches"][0]
        return match["available_stock_units"]

    def test_hold_reduces_effective_stock_for_other_sessions_only(self):
        raw = self.stock()
        self.assertEqual(self.first.update_cart_item("P001", 100, "pieces")["status"], "OK")
        self.assertEqual(self.visible(self.second), raw - 100)
        self.assertEqual(self.visible(self.first), raw)
        too_many = self.second.update_cart_item("P001", raw - 99, "pieces")
        self.assertEqual(too_many, {"status": "INSUFFICIENT_STOCK", "available_stock_units": raw - 100})
        self.assertEqual(self.second.update_cart_item("P001", raw - 100, "pieces")["status"], "OK")
        self.assertEqual(self.first.update_cart_item("P001", 101, "pieces")["status"], "INSUFFICIENT_STOCK")

    def test_preview_uses_a_practice_cart_without_reserving_or_deducting_stock(self):
        preview = CallSession("R002", self.database, clock=self.clock, preview=True)
        raw = self.stock()
        self.assertEqual(preview.update_cart_item("P001", raw, "pieces")["status"], "OK")
        self.assertEqual(preview.get_cart_summary()["items"][0]["quantity"], raw)
        self.assertEqual(self.visible(self.second), raw)
        self.assertEqual(preview.confirm_and_submit_order(True)["status"], "PREVIEW_ONLY")
        self.assertEqual(preview.log_escalation("billing", "Practice complaint")["status"], "PREVIEW_ONLY")
        self.assertEqual(preview.release_reservations(), 0)
        self.assertEqual(self.stock(), raw)
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM stock_reservations").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM escalations").fetchone()[0], 0)

    def test_changing_or_clearing_a_quantity_updates_the_hold(self):
        raw = self.stock()
        self.first.update_cart_item("P001", 100, "pieces")
        self.first.update_cart_item("P001", 40, "pieces")
        self.assertEqual(self.visible(self.second), raw - 40)
        self.first.update_cart_item("P001", 0, "pieces")
        self.assertEqual(self.visible(self.second), raw)

    def test_hold_releases_on_disconnect_and_on_expiry(self):
        raw = self.stock()
        self.first.update_cart_item("P001", 100, "pieces")
        self.assertEqual(self.first.release_reservations(), 1)
        self.assertEqual(self.visible(self.second), raw)
        self.second.update_cart_item("P001", 50, "pieces")
        self.clock.now += timedelta(minutes=10, seconds=1)
        self.assertEqual(self.visible(self.first), raw)
        self.assertEqual(self.first.update_cart_item("P001", raw, "pieces")["status"], "OK")
        with open_database(self.database) as connection:
            holders = [row[0] for row in connection.execute("SELECT session_id FROM stock_reservations")]
        self.assertEqual(holders, [self.first.session_id])

    def test_pre_call_brief_ignores_units_held_by_calls_in_progress(self):
        now = datetime(2026, 12, 9, 11, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        before = build_pre_call_brief("R003", self.database, now=now)
        sku = before["replenishments"][0]["sku_id"]
        with open_database(self.database) as connection:
            connection.execute(
                """INSERT INTO stock_reservations VALUES ('hold', 'other', ?, 'R002', ?, ?, '2099-01-01T00:00:00+00:00')""",
                (self.first.distributor_id, sku, self.stock(sku)),
            )
        after = build_pre_call_brief("R003", self.database, now=now)
        self.assertNotIn(sku, [item["sku_id"] for item in after["replenishments"]])

    def confirm(self, session, sku="P001", quantity=5):
        session.update_cart_item(sku, quantity, "pieces")
        session.get_cart_summary()
        return session.confirm_and_submit_order(True)

    def test_confirmation_deducts_once_writes_the_outbox_and_clears_holds(self):
        raw = self.stock()
        order = self.confirm(self.first)
        self.assertEqual(order["status"], "CONFIRMED")
        self.assertNotIn("idempotent_replay", order)
        self.assertEqual(self.stock(), raw - 5)
        with open_database(self.database) as connection:
            key = connection.execute("SELECT idempotency_key FROM orders").fetchone()[0]
            outbox = connection.execute("SELECT * FROM dms_outbox").fetchall()
            holds = connection.execute("SELECT COUNT(*) FROM stock_reservations").fetchone()[0]
        self.assertEqual(key, f"D001:R002:{self.first.session_id}")
        self.assertEqual(holds, 0)
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["idempotency_key"], key)
        self.assertEqual(outbox[0]["sync_status"], "PENDING")
        self.assertEqual(json.loads(outbox[0]["payload_json"])["order_id"], order["order_id"])

    def test_duplicate_confirmation_replays_the_receipt_without_a_second_deduction(self):
        raw = self.stock()
        order = self.confirm(self.first)
        replay = self.first.confirm_and_submit_order(True)
        self.assertEqual(replay["status"], "CONFIRMED")
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["order_id"], order["order_id"])
        self.assertEqual(replay["items"], order["items"])
        self.assertEqual(self.stock(), raw - 5)
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM dms_outbox").fetchone()[0], 1)

    def test_committed_order_is_replayed_when_the_session_lost_its_state(self):
        raw = self.stock()
        self.first.update_cart_item("P001", 5, "pieces")
        self.first.get_cart_summary()
        order = self.first.confirm_and_submit_order(True)
        self.first._cart = {"P001": {  # simulate a retry whose in-memory state was not updated
            "sku_id": "P001", "product": "x", "pack_size": "x", "quantity": 5,
            "selling_unit": "piece", "billing_price_inr": 1, "line_total_inr": 5.0,
        }}
        self.first._summary_read = True
        self.first._order_seq = 0
        replay = self.first.confirm_and_submit_order(True)
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(replay["order_id"], order["order_id"])
        self.assertEqual(self.stock(), raw - 5)

    def test_a_second_order_in_the_same_call_is_a_new_order(self):
        first = self.confirm(self.first)
        second = self.confirm(self.first, "P002", 3)
        self.assertNotEqual(first["order_id"], second["order_id"])
        self.assertNotIn("idempotent_replay", second)
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
