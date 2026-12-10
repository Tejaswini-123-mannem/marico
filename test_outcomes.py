"""Verify that saved call outcomes are available across sessions."""

import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from callback_queue import IST
from load_data import ROOT, build_database
from main import get_call_outcomes
from tools import CallSession, open_database


class CallOutcomeHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "history.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", self.database)
        self.enterContext(patch("main.DATABASE_PATH", self.database))

    def test_history_reads_each_outcome_from_shared_storage(self):
        session = CallSession("R002", self.database)
        session.update_cart_item("P001", 2, "pieces")
        session.get_cart_summary()
        order = session.confirm_and_submit_order(True)
        def callback_session(retailer_id):
            return CallSession(retailer_id, self.database, clock=lambda: datetime(2026, 12, 8, tzinfo=IST))

        callback = callback_session("R014").schedule_callback(
            "2026-12-09 12:30 IST", "Pending follow-up"
        )
        ticket = CallSession("R005", self.database).log_escalation("billing_dispute", "Invoice review")
        removed = callback_session("R002").schedule_callback("2026-12-10 17:30 IST", "Cancelled follow-up")
        with open_database(self.database) as connection:
            connection.execute(
                """INSERT INTO orders (order_id, retailer_id, distributor_id, items_json,
                                       total_billing_value_inr, confirmation_status)
                   VALUES ('pending-test', 'R002', 'D001', '[]', 0, 'pending')"""
            )
            connection.execute(
                "UPDATE callbacks SET status = 'cancelled' WHERE callback_id = ?", (removed["callback_id"],)
            )

        order_row, = get_call_outcomes("orders")["items"]
        self.assertEqual(order_row["order_id"], order["order_id"])
        self.assertEqual(order_row["items"], order["items"])
        self.assertEqual(order_row["total_billing_value_inr"], order["total_billing_value_inr"])
        callback_row, = get_call_outcomes("callbacks")["items"]
        self.assertEqual(callback_row["callback_id"], callback["callback_id"])
        self.assertEqual(callback_row["retailer_name"], "Kumar Stores")
        self.assertNotIn("claim_token", callback_row)
        ticket_row, = get_call_outcomes("escalations")["items"]
        self.assertEqual(ticket_row["ticket_id"], ticket["ticket_id"])
        self.assertEqual(ticket_row["summary"], "Invoice review")

    def test_cursor_retains_records_with_the_same_timestamp(self):
        session = CallSession("R002", self.database)
        ids = [
            session.log_escalation("delivery", f"Ticket {index}")["ticket_id"]
            for index in range(3)
        ]
        with open_database(self.database) as connection:
            connection.execute("UPDATE escalations SET created_at = '2026-12-08 10:00:00'")

        first = get_call_outcomes("escalations", limit=2)
        cursor = first["next_cursor"]
        self.assertIsNotNone(cursor)
        second = get_call_outcomes(
            "escalations", limit=2, before_created_at=cursor["created_at"], before_id=cursor["id"]
        )
        self.assertEqual(
            [row["ticket_id"] for row in first["items"] + second["items"]], sorted(ids, reverse=True)
        )
        self.assertIsNone(second["next_cursor"])
