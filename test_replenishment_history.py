"""Verify replenishment decisions after a retailer's first or repeat order."""

import json
import shutil
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from call_planner import list_today_calls
from load_data import ROOT, build_database
from pre_call import IST, build_pre_call_brief
from tools import CallSession, open_database


class ReplenishmentHistoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = Path(cls.enterClassContext(TemporaryDirectory())) / "fixture.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", cls.fixture)

    def setUp(self):
        self.database = Path(self.enterContext(TemporaryDirectory())) / "plan.db"
        shutil.copyfile(self.fixture, self.database)
        self.retailer_id = "R002"
        self.now = datetime(2026, 12, 10, 12, 30, tzinfo=IST)
        with open_database(self.database) as connection:
            connection.execute("UPDATE retailer_preferences SET Do_Not_Call_Flag = 'Yes'")
            connection.execute(
                """UPDATE retailer_preferences SET Do_Not_Call_Flag = 'No', Purchase_Frequency_Days = 10,
                          Preferred_Calling_Window = '09:00-20:00',
                          Cross_Sell_Opportunity = 'Saffola Gold replenishment'
                   WHERE Retailer_ID = ?""",
                (self.retailer_id,),
            )
            connection.execute("DELETE FROM purchase_history WHERE Retailer_ID = ?", (self.retailer_id,))
            connection.execute(
                "INSERT INTO purchase_history VALUES ('seed-order', ?, 'P001', '2026-11-01', 5, 5, 7, 19)",
                (self.retailer_id,),
            )

    def brief(self, now):
        return build_pre_call_brief(self.retailer_id, self.database, now=now)

    def plan(self, now):
        with open_database(self.database) as connection:
            return list_today_calls(connection, now)["items"]

    def test_confirmed_order_resets_replenishment_age_and_quantity(self):
        self.assertEqual(self.brief(self.now)["replenishments"][0]["quantity"], 7)
        self.assertEqual([item["retailer_id"] for item in self.plan(self.now)], [self.retailer_id])

        session = CallSession(self.retailer_id, self.database, clock=lambda: self.now)
        self.assertEqual(session.update_cart_item("P001", 11, "pieces")["status"], "OK")
        session.get_cart_summary()
        receipt = session.confirm_and_submit_order(True)
        self.assertEqual(receipt["status"], "CONFIRMED")
        following_day = datetime.fromisoformat(receipt["created_at"]).replace(tzinfo=timezone.utc)
        following_day = following_day.astimezone(IST).replace(hour=12, minute=30, second=0) + timedelta(days=1)

        self.assertEqual(self.brief(following_day)["replenishments"], [])
        self.assertEqual(self.plan(following_day), [])
        due = following_day + timedelta(days=8)
        products = self.brief(due)["replenishments"]
        self.assertEqual([(item["sku_id"], item["quantity"]) for item in products], [("P001", 11)])
        self.assertEqual([item["retailer_id"] for item in self.plan(due)], [self.retailer_id])

    def test_existing_orders_advance_new_sku_history_only_when_confirmed_and_effective(self):
        self.assertEqual(self.brief(self.now)["cross_sell"]["sku_id"], "P006")
        with open_database(self.database) as connection:
            orders = [
                ("pending", "P001", 5, "2026-12-09 04:00:00", "pending"),
                ("pre-seed", "P001", 9, "2026-10-03 04:00:00", "confirmed"),
                ("future", "P001", 9, "2026-12-10 09:00:00", "confirmed"),
                ("new-sku", "P006", 3, "2026-12-09 04:00:00", "confirmed"),
            ]
            connection.executemany(
                """INSERT INTO orders (order_id, retailer_id, distributor_id, items_json,
                                       total_billing_value_inr, confirmation_status, created_at)
                   VALUES (?, ?, 'D001', ?, 100, ?, ?)""",
                [(key, self.retailer_id, json.dumps([{"sku_id": sku, "quantity": qty}]), status, placed_at)
                 for key, sku, qty, placed_at, status in orders],
            )

        brief = self.brief(self.now)
        self.assertEqual([(item["sku_id"], item["quantity"]) for item in brief["replenishments"]], [("P001", 7)])
        self.assertEqual(brief["cross_sell"]["sku_id"], "P007")
        later = self.brief(self.now + timedelta(days=8))
        self.assertIn(("P006", 3), [(item["sku_id"], item["quantity"]) for item in later["replenishments"]])
