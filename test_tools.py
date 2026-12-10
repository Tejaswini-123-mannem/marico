"""Test the deterministic parts of the six scenarios against a database copy."""

import json
import os
import shutil
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from redis.exceptions import ConnectionError as RedisConnectionError

from callback_queue import (
    CACHE_RETRY_SECONDS, LEASE, cache_queue, cache_retry_after, callback_history, cancel_callback,
    claim_callback, due_callbacks, finish_callback, load_callback_preview, read_cached_queue,
)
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

    def test_catalogue_matches_pack_size_with_or_without_spaces(self):
        compact = self.session.search_catalogue_and_stock("Livon Serum 100ml")
        spaced = self.session.search_catalogue_and_stock("Livon Serum 100 ml")
        self.assertEqual(compact, spaced)
        self.assertEqual([item["sku_id"] for item in compact["matches"]], ["P012"])
        self.assertTrue(compact["matches"][0]["alternatives"])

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

    def test_stock_shortages_keep_original_demand_after_a_partial_order(self):
        self.assertEqual(self.session.update_cart_item("P001", 140, "pieces")["status"], "INSUFFICIENT_STOCK")
        self.assertEqual(self.session.update_cart_item("P001", 135, "pieces")["status"], "INSUFFICIENT_STOCK")
        self.assertEqual(self.session.update_cart_item("P012", 4, "pieces")["status"], "INSUFFICIENT_STOCK")
        self.assertEqual(self.session.get_cart_summary()["items"], [])

        self.assertEqual(self.session.update_cart_item("P001", 5, "pieces")["status"], "OK")
        self.session.get_cart_summary()
        self.assertEqual(self.session.confirm_and_submit_order(True)["status"], "CONFIRMED")
        items = self.session.stock_shortages()
        self.assertEqual(
            [
                (item["sku_id"], item["requested_quantity"], item["available_stock_units"], item["shortfall_units"])
                for item in items
            ],
            [("P001", 140, 134, 6), ("P012", 4, 0, 4)],
        )
        self.assertEqual(CallSession("R002", self.database).stock_shortages(), [])

    def test_confirmation_reports_every_sku_that_lost_stock(self):
        for sku in ("P001", "P002"):
            self.assertEqual(self.session.update_cart_item(sku, 4, "pieces")["status"], "OK")
        self.session.get_cart_summary()
        with open_database(self.database) as connection:
            connection.execute(
                """UPDATE distributor_inventory SET Available_Stock_Units = 1
                   WHERE Distributor_ID = 'D001' AND SKU_ID IN ('P001', 'P002')"""
            )
        self.assertEqual(self.session.confirm_and_submit_order(True)["status"], "INSUFFICIENT_STOCK")
        self.assertEqual(
            {item["sku_id"]: item["shortfall_units"] for item in self.session.stock_shortages()},
            {"P001": 3, "P002": 3},
        )
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)

    def test_refusal_persists_callback_without_order(self):
        result = self.callback_session().schedule_callback("2026-12-08 17:30 IST", "Retailer busy")
        with open_database(self.database) as connection:
            record = connection.execute(
                "SELECT * FROM callbacks WHERE callback_id = ?", (result["callback_id"],)
            ).fetchone()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)
        self.assertEqual(record["retailer_id"], "R002")
        self.assertEqual(record["requested_time"], result["requested_time"])
        self.assertEqual(record["status"], "scheduled")

    def test_two_due_callbacks_and_atomic_claim_across_connections(self):
        now = datetime(2026, 12, 8, 17, 30, tzinfo=IST)
        requested = "2026-12-08 17:15 IST"
        first = self.callback_session().schedule_callback(requested, "Busy", request_key="retry-1")
        other_session = self.callback_session()
        replay = other_session.schedule_callback(requested, "Busy", request_key="retry-1")
        self.assertEqual(first, replay)
        self.assertEqual(first, other_session.schedule_callback(requested, "Busy", request_key="retry-2"))
        self.assertEqual(
            other_session.schedule_callback(requested, "Different reason", request_key="retry-1")["status"],
            "IDEMPOTENCY_CONFLICT",
        )
        self.assertEqual(
            other_session.schedule_callback("2026-12-08 18:00 IST", "Busy", request_key="retry-2")["status"],
            "IDEMPOTENCY_CONFLICT",
        )
        second = self.callback_session("R005").schedule_callback(requested, "At the counter")
        self.callback_session("R001").schedule_callback("2026-12-08 15:15 IST", "DND")
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM callbacks").fetchone()[0], 3)
            self.assertEqual(
                {row["callback_id"] for row in due_callbacks(connection, now)},
                {first["callback_id"], second["callback_id"]},
            )
            self.assertEqual(due_callbacks(connection, now.replace(hour=19)), [])

        def claim(callback, token, at=now):
            with open_database(self.database) as connection:
                return claim_callback(
                    connection, callback["callback_id"], callback["retailer_id"], token, at
                )

        with ThreadPoolExecutor(max_workers=3) as executor:
            contenders = [executor.submit(claim, first, token) for token in ("worker-1", "worker-2")]
            second_claim = executor.submit(claim, second, "worker-3")
            winners = [index for index, job in enumerate(contenders, 1) if job.result()]
            self.assertEqual(len(winners), 1)
            self.assertIsNotNone(second_claim.result())

        later = now + LEASE + timedelta(seconds=1)
        self.assertIsNotNone(claim(first, "replacement", later))
        with open_database(self.database) as connection:
            finish_callback(connection, first["callback_id"], f"worker-{winners[0]}", "completed")
            active = connection.execute(
                "SELECT claim_token FROM callbacks WHERE callback_id = ?", (first["callback_id"],)
            ).fetchone()
            self.assertEqual(active["claim_token"], "replacement")
            finish_callback(connection, first["callback_id"], "replacement", "completed")
        self.assertIsNone(claim(first, "late-retry", later))

    def test_callback_history_includes_not_yet_due_and_outside_window(self):
        session = self.callback_session()
        session.schedule_callback("2026-12-08 17:15 IST", "Call after the rush")
        future = session.schedule_callback("2026-12-09 17:15 IST", "Call tomorrow")
        with open_database(self.database) as connection:
            connection.execute(
                """INSERT INTO callbacks (callback_id, retailer_id, requested_time, reason, status)
                   VALUES ('legacy', 'R002', 'Tomorrow evening', 'Legacy request', 'scheduled')"""
            )
            now = datetime(2026, 12, 8, 19, 0, tzinfo=IST)
            statuses = {row["availability"] for row in callback_history(connection, now)}
            self.assertEqual(statuses, {"outside_window", "scheduled", "needs_time"})
            self.assertEqual(due_callbacks(connection, now), [])
            eligible = callback_history(connection, now.replace(hour=18))
            self.assertEqual(eligible[0]["availability"], "ready")
            preview = load_callback_preview(connection, future["callback_id"], "R002")
            self.assertEqual(preview["reason"], "Call tomorrow")
            self.assertIsNone(load_callback_preview(connection, future["callback_id"], "R005"))
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM callbacks WHERE callback_id = ?",
                    (future["callback_id"],),
                ).fetchone()["status"],
                "scheduled",
            )

    def test_delete_hides_callback_without_recreating_it_on_retry(self):
        now = datetime(2026, 12, 8, 17, 30, tzinfo=IST)
        requested = "2026-12-08 17:15 IST"
        session = self.callback_session()
        original = session.schedule_callback(requested, "Busy", request_key="original")
        callback_id = original["callback_id"]
        with open_database(self.database) as connection:
            self.assertIsNotNone(claim_callback(connection, callback_id, "R002", "claim", now))
            self.assertEqual(cancel_callback(connection, callback_id, now), "in_progress")
            finish_callback(connection, callback_id, "claim", "scheduled")
            self.assertEqual(cancel_callback(connection, callback_id, now), "cancelled")
            self.assertEqual(callback_history(connection, now), [])
            self.assertIsNone(load_callback_preview(connection, callback_id, "R002"))
        replay = session.schedule_callback(requested, "Busy", request_key="original")
        self.assertEqual(replay["status"], "cancelled")
        self.assertEqual(replay["callback_id"], callback_id)
        replacement = session.schedule_callback(requested, "Busy", request_key="replacement")
        self.assertEqual(replacement["status"], "scheduled")
        self.assertNotEqual(replacement["callback_id"], callback_id)

    def callback_session(self, retailer_id="R002"):
        return CallSession(retailer_id, self.database, clock=lambda: datetime(2026, 12, 8, tzinfo=IST))

    def test_callback_rejects_past_and_out_of_window_times_but_replays_saved_requests(self):
        saved = self.callback_session().schedule_callback("2026-12-08 17:15 IST", "Follow-up", request_key="save")
        now = datetime(2026, 12, 8, 17, 30, tzinfo=IST)
        session = CallSession("R002", self.database, clock=lambda: now)
        self.assertEqual(session.schedule_callback("2026-12-08 17:15 IST", "Follow-up", request_key="save"), saved)
        self.assertEqual(session.schedule_callback("2026-12-08 17:15 IST", "Follow-up")["status"], "CALLBACK_TIME_IN_PAST")
        self.assertEqual(session.schedule_callback("2026-12-08 19:00 IST", "After hours"), {
            "status": "CALLBACK_OUTSIDE_WINDOW", "calling_window_ist": "17:00-19:00",
        })
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM callbacks").fetchone()[0], 1)

    def test_callback_retries_are_durable_and_respect_window_and_retry_limit(self):
        callback = self.callback_session().schedule_callback("2026-12-08 18:59 IST", "Follow-up")
        callback_id = callback["callback_id"]
        first = datetime(2026, 12, 8, 18, 59, 15, tzinfo=IST)
        second = datetime(2026, 12, 9, 17, 0, tzinfo=IST)
        third = second + timedelta(minutes=5)
        with open_database(self.database) as connection:
            connection.execute("ALTER TABLE callbacks DROP COLUMN next_attempt_at")
            connection.execute("ALTER TABLE callbacks DROP COLUMN retry_count")
            self.assertIsNotNone(claim_callback(connection, callback_id, "R002", "first", first))
            rescheduled = finish_callback(connection, callback_id, "first", "no_answer", now=first)
            self.assertEqual(datetime.fromisoformat(rescheduled["next_attempt_at"]), second)
        with open_database(self.database) as connection:
            row, = callback_history(connection, second - timedelta(seconds=1))
            self.assertEqual(row["availability"], "retry_scheduled")
            self.assertEqual(row["requested_time"], callback["requested_time"])
            self.assertEqual(row["due_at"], callback["due_at"])
            self.assertIsNone(claim_callback(connection, callback_id, "R002", "early", second - timedelta(seconds=1)))
            self.assertIsNotNone(claim_callback(connection, callback_id, "R002", "second", second))
            rescheduled = finish_callback(connection, callback_id, "second", "interrupted", now=second)
            self.assertEqual(datetime.fromisoformat(rescheduled["next_attempt_at"]), third)
            self.assertIsNotNone(claim_callback(connection, callback_id, "R002", "third", third))
            exhausted = finish_callback(connection, callback_id, "third", "no_answer", now=third)
            self.assertEqual(dict(exhausted), {"status": "no_answer", "next_attempt_at": None})
            self.assertEqual(due_callbacks(connection, third + timedelta(minutes=10)), [])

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
        # A live hold now rejects the second cart; lapse it to race the two confirmations.
        self.assertEqual(other.update_cart_item("P001", 130, "pieces")["status"], "INSUFFICIENT_STOCK")
        self.session.release_reservations()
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


class CallbackCacheTest(unittest.TestCase):
    def test_failed_redis_is_skipped_until_cooldown_expires(self):
        client = Mock()
        client.get.side_effect = [RedisConnectionError("Redis unavailable"), "[]"]
        with (
            patch.dict(os.environ, {"REDIS_URL": "redis://test-cache"}),
            patch.dict(cache_retry_after, clear=True),
            patch("callback_queue.redis_client", return_value=client),
            patch("callback_queue.monotonic", return_value=100) as clock,
        ):
            path = Path("test.db")
            self.assertIsNone(read_cached_queue(path))
            cache_queue(path, [])
            self.assertIsNone(read_cached_queue(path))
            client.get.assert_called_once()
            client.set.assert_not_called()

            clock.return_value += CACHE_RETRY_SECONDS
            self.assertEqual(read_cached_queue(path), [])
            self.assertEqual(client.get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
