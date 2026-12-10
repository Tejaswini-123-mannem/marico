"""Verify call scheduling and pickup history using synthetic retailers."""

import os
import random
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from call_planner import _preferred_slot, begin_attempt, finish_attempt, list_today_calls
from callback_queue import (
    IST, LEASE, UNLIMITED_CALLS, callback_history, claim_callback, finish_callback, max_calls_per_distributor, timestamp,
)
from load_data import ROOT, build_database
from tools import CallSession, open_database


def callback_session(retailer_id, database):
    return CallSession(retailer_id, database, clock=lambda: datetime(2026, 12, 8, tzinfo=IST))


class MeanRng:
    """Stand-in for random.Random that returns each Beta posterior's mean (no randomness)."""

    @staticmethod
    def betavariate(alpha, beta):
        return alpha / (alpha + beta)


class TodayCallPlanTest(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "plan.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", self.database)
        self.today = datetime(2026, 12, 9, 12, 30, tzinfo=IST)

    def test_due_and_later_callbacks_are_included_in_the_daily_plan(self):
        due = callback_session("R014", self.database).schedule_callback(
            "2026-12-09 12:15 IST", "Review order"
        )
        later = callback_session("R002", self.database).schedule_callback(
            "2026-12-09 17:15 IST", "Evening follow-up"
        )
        callback_session("R001", self.database).schedule_callback("2026-12-09 15:30 IST", "DND test")
        with open_database(self.database) as connection:
            plan = list_today_calls(connection, self.today, 20)
        items = plan["items"]
        self.assertEqual(plan["date_ist"], "2026-12-09")
        self.assertLessEqual(len(items), 20)
        self.assertEqual(items[0]["callback_id"], due["callback_id"])
        self.assertEqual(items[0]["status"], "ready")
        future_item = next(item for item in items if item.get("callback_id") == later["callback_id"])
        self.assertEqual(future_item["status"], "scheduled")
        self.assertTrue(all(item["retailer_id"] != "R001" for item in items))
        self.assertEqual(sum(item["retailer_id"] == "R014" for item in items), 1)

    def test_past_pickups_prefer_the_stronger_calling_slot(self):
        with open_database(self.database) as connection:
            for index in range(1, 4):
                good = self.today.replace(hour=17, minute=35) - timedelta(days=index)
                poor = good.replace(minute=5)
                begin_attempt(connection, f"good-{index}", "R002", good, source="outbound")
                finish_attempt(connection, f"good-{index}", good + timedelta(seconds=10),
                               good + timedelta(minutes=2), "answered")
                begin_attempt(connection, f"poor-{index}", "R002", poor, source="outbound")
                finish_attempt(connection, f"poor-{index}", None, poor + timedelta(minutes=5), "no_answer")
            plan = list_today_calls(connection, self.today.replace(hour=16), 100, rng=MeanRng())
        selected = next(item for item in plan["items"] if item["retailer_id"] == "R002")
        self.assertEqual(selected["planned_at"], timestamp(self.today.replace(hour=17, minute=30)))
        self.assertEqual((selected["answered_count"], selected["attempt_count"]), (3, 3))

    def test_unknown_slot_takes_priority_over_repeated_missed_calls(self):
        with open_database(self.database) as connection:
            for index in range(1, 4):
                poor = self.today.replace(hour=17, minute=5) - timedelta(days=index)
                begin_attempt(connection, f"miss-{index}", "R002", poor, source="outbound")
                finish_attempt(connection, f"miss-{index}", None, poor + timedelta(minutes=5), "no_answer")
            plan = list_today_calls(connection, self.today.replace(hour=16), 100, rng=MeanRng())
        selected = next(item for item in plan["items"] if item["retailer_id"] == "R002")
        self.assertEqual(selected["planned_at"], timestamp(self.today.replace(hour=17, minute=30)))
        self.assertNotIn("attempt_count", selected)

    def test_two_workers_cannot_claim_the_same_daily_call(self):
        slot = self.today.replace(hour=17, minute=10)

        def begin(session_id):
            with open_database(self.database) as connection:
                return begin_attempt(
                    connection, session_id, "R002", slot, source="outbound", from_plan=True,
                )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(begin, ("worker-a", "worker-b")))
        self.assertEqual(sum(results), 1)
        winner = "worker-a" if results[0] else "worker-b"
        with open_database(self.database) as connection:
            finish_attempt(connection, winner, None, slot + timedelta(minutes=1), "no_answer")
            self.assertFalse(begin_attempt(
                connection, "worker-c", "R002", slot + timedelta(minutes=2),
                source="outbound", from_plan=True,
            ))

    def test_refresh_delay_targets_the_scheduled_callback_second(self):
        callback_session("R014", self.database).schedule_callback(
            "2026-12-09 12:30:20 IST", "Timed follow-up"
        )
        with open_database(self.database) as connection:
            connection.execute(
                "UPDATE retailer_preferences SET Preferred_Calling_Window = '12:00-14:00' WHERE Retailer_ID = 'R001'"
            )
        callback_session("R001", self.database).schedule_callback(
            "2026-12-09 12:30:10 IST", "DND test"
        )
        now = self.today + timedelta(milliseconds=375)
        with open_database(self.database) as connection:
            plan = list_today_calls(connection, now)
        self.assertEqual(plan["refresh_after_ms"], 19_625)

    def test_refresh_delay_targets_callback_retry_instead_of_original_time(self):
        callback = callback_session("R014", self.database).schedule_callback(
            "2026-12-09 12:15 IST", "Timed follow-up"
        )
        callback_id = callback["callback_id"]
        with open_database(self.database) as connection:
            self.assertIsNotNone(claim_callback(connection, callback_id, "R014", "session", self.today))
            finish_callback(connection, callback_id, "session", "no_answer", now=self.today)
            plan = list_today_calls(connection, self.today)
            retry = next(item for item in plan["items"] if item.get("callback_id") == callback_id)
            self.assertEqual(retry["status"], "scheduled")
            self.assertEqual(retry["planned_at"], timestamp(self.today + timedelta(minutes=1)))
            self.assertEqual(plan["refresh_after_ms"], 60_000)

    def test_refresh_delay_tracks_ist_calling_windows_slots_and_midnight(self):
        with open_database(self.database) as connection:
            connection.execute(
                """UPDATE retailer_preferences
                   SET Do_Not_Call_Flag = CASE WHEN Retailer_ID = 'R014' THEN 'No' ELSE 'Yes' END,
                       Preferred_Calling_Window = '11:45-13:35'"""
            )
        with open_database(self.database) as connection:
            for (hour, minute, second), delay in (
                ((11, 44, 30), 30_000),
                ((12, 45, 0), 900_000),
                ((13, 31, 0), 240_000),
                ((23, 57, 0), 180_000),
            ):
                with self.subTest(hour=hour, minute=minute):
                    now = self.today.replace(hour=hour, minute=minute, second=second)
                    plan = list_today_calls(connection, now.astimezone(timezone.utc))
                    self.assertEqual(plan["refresh_after_ms"], delay)

    def test_refresh_delay_targets_active_callback_and_attempt_leases(self):
        callback = callback_session("R014", self.database).schedule_callback(
            "2026-12-09 12:10 IST", "Review order"
        )
        with open_database(self.database) as connection:
            callback_start = self.today - LEASE + timedelta(seconds=20)
            attempt_start = self.today - LEASE + timedelta(seconds=35)
            self.assertTrue(begin_attempt(connection, "active", "R002", attempt_start, source="outbound"))
            claim = claim_callback(connection, callback["callback_id"], "R014", "claim", callback_start)
            self.assertIsNotNone(claim)

            self.assertEqual(list_today_calls(connection, self.today)["refresh_after_ms"], 20_000)
            finish_callback(connection, callback["callback_id"], "claim", "completed")
            self.assertEqual(list_today_calls(connection, self.today)["refresh_after_ms"], 35_000)


class PriorityAndPacingTest(unittest.TestCase):
    """Composite priority, distributor pacing and Thompson-sampled slots on a controlled fixture."""

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "plan.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", self.database)
        self.now = datetime(2026, 12, 9, 12, 30, tzinfo=IST)
        with open_database(self.database) as connection:
            connection.execute("UPDATE retailer_preferences SET Do_Not_Call_Flag = 'Yes'")
            self.by_distributor = {}
            for row in connection.execute(
                "SELECT Retailer_ID, Distributor_ID FROM retailer_master ORDER BY Retailer_ID"
            ):
                self.by_distributor.setdefault(row["Distributor_ID"], []).append(row["Retailer_ID"])

    def prepare(self, retailer_id, *, value, sales, skus, stock):
        """Make one retailer callable now. skus maps SKU to days since last order; stock maps SKU to units."""
        with open_database(self.database) as connection:
            distributor = connection.execute(
                "SELECT Distributor_ID FROM retailer_master WHERE Retailer_ID = ?", (retailer_id,)
            ).fetchone()[0]
            connection.execute(
                """UPDATE retailer_preferences SET Do_Not_Call_Flag = 'No', Purchase_Frequency_Days = 10,
                          Preferred_Calling_Window = '09:00-20:00', Typical_Order_Value_INR = ?
                   WHERE Retailer_ID = ?""",
                (value, retailer_id),
            )
            connection.execute(
                "UPDATE retailer_master SET Estimated_Monthly_Sales_INR = ? WHERE Retailer_ID = ?",
                (sales, retailer_id),
            )
            connection.execute("DELETE FROM purchase_history WHERE Retailer_ID = ?", (retailer_id,))
            for index, (sku, days) in enumerate(skus.items()):
                connection.execute(
                    "INSERT INTO purchase_history VALUES (?, ?, ?, '2026-11-01', 5, 5, 5, ?)",
                    (f"T9{retailer_id}{index}", retailer_id, sku, days),
                )
            for sku, units in stock.items():
                connection.execute(
                    "UPDATE distributor_inventory SET Available_Stock_Units = ? WHERE Distributor_ID = ? AND SKU_ID = ?",
                    (units, distributor, sku),
                )

    def plan(self, **options):
        with open_database(self.database) as connection:
            return list_today_calls(connection, self.now, 100, rng=MeanRng(), **options)

    def test_callbacks_and_valuable_in_stock_stores_outrank_a_stocked_out_small_store(self):
        high, low, callback = (retailers[0] for retailers in list(self.by_distributor.values())[:3])
        self.prepare(high, value=15000, sales=300000, skus={"P001": 20}, stock={"P001": 100})
        self.prepare(
            low, value=1000, sales=10000, skus={"P001": 20, "P002": 20, "P003": 20},
            stock={"P001": 100, "P002": 0, "P003": 0},
        )
        self.prepare(callback, value=5000, sales=100000, skus={"P001": 20}, stock={"P001": 100})
        callback_session(callback, self.database).schedule_callback("2026-12-09 12:00 IST", "Follow-up")
        items = self.plan()["items"]
        order = [item["retailer_id"] for item in items]
        self.assertEqual(sorted(order), sorted([high, low, callback]))
        self.assertEqual(order[-1], low)
        by_id = {item["retailer_id"]: item for item in items}
        self.assertEqual(by_id[callback]["priority_factors"]["callback"], 1.0)
        self.assertEqual(by_id[low]["priority_factors"]["stock"], 0.33)
        self.assertEqual(by_id[high]["priority_factors"]["stock"], 1.0)
        self.assertTrue(all(0 <= item["priority_score"] <= 100 for item in items))
        self.assertGreater(by_id[high]["priority_score"], by_id[callback]["priority_score"])
        self.assertGreater(by_id[callback]["priority_score"], by_id[low]["priority_score"])

    def test_units_held_by_a_live_call_lower_the_fulfillability_score(self):
        retailer = next(iter(self.by_distributor.values()))[0]
        self.prepare(retailer, value=5000, sales=50000, skus={"P001": 20}, stock={"P001": 100})
        before = self.plan()["items"][0]["priority_factors"]["stock"]
        with open_database(self.database) as connection:
            distributor = connection.execute(
                "SELECT Distributor_ID FROM retailer_master WHERE Retailer_ID = ?", (retailer,)
            ).fetchone()[0]
        other = next(iter(self.by_distributor.values()))[1]
        held = CallSession(other, self.database, clock=lambda: self.now.astimezone(timezone.utc))
        self.assertEqual(held.update_cart_item("P001", 99, "pieces")["status"], "OK")
        after = self.plan()["items"]
        self.assertEqual(before, 1.0)
        self.assertEqual(after[0]["priority_factors"]["stock"], 0.0)
        self.assertEqual(after[0]["distributor_id"], distributor)

    def ready_count(self, plan, distributor):
        return sum(
            item["status"] == "ready" and item["distributor_id"] == distributor for item in plan["items"]
        )

    def test_distributor_cap_paces_planned_calls_and_blocks_starts(self):
        distributor, retailers = next(iter(self.by_distributor.items()))
        retailers = retailers[:4]
        for retailer in retailers:
            self.prepare(retailer, value=5000, sales=50000, skus={"P001": 20}, stock={"P001": 500})
        plan = self.plan(max_active_calls_per_distributor=2)
        self.assertEqual(self.ready_count(plan, distributor), 2)
        paced = [item for item in plan["items"] if item.get("distributor_paced")]
        self.assertEqual(len(paced), 2)
        self.assertTrue(all(item["status"] == "scheduled" for item in paced))
        self.assertEqual(self.ready_count(self.plan(max_active_calls_per_distributor=4), distributor), 4)

        with open_database(self.database) as connection:
            started = [
                begin_attempt(
                    connection, f"call-{retailer}", retailer, self.now, source="outbound",
                    from_plan=True, max_active_calls_per_distributor=2,
                ) for retailer in retailers
            ]
        self.assertEqual(started, [True, True, False, False])
        self.assertEqual(self.ready_count(self.plan(max_active_calls_per_distributor=2), distributor), 0)
        with open_database(self.database) as connection:
            finish_attempt(connection, f"call-{retailers[0]}", None, self.now + timedelta(minutes=1), "no_answer")
            self.assertTrue(begin_attempt(
                connection, "later", retailers[2], self.now + timedelta(minutes=1), source="outbound",
                from_plan=True, max_active_calls_per_distributor=2,
            ))

    def test_other_distributors_are_not_paced_by_a_busy_one(self):
        (busy, first), (quiet, second) = [
            (name, retailers) for name, retailers in list(self.by_distributor.items())[:2]
        ]
        for retailer in first[:3] + second[:1]:
            self.prepare(retailer, value=5000, sales=50000, skus={"P001": 20}, stock={"P001": 500})
        plan = self.plan(max_active_calls_per_distributor=1)
        self.assertEqual(self.ready_count(plan, busy), 1)
        self.assertEqual(self.ready_count(plan, quiet), 1)

    def test_thompson_sampling_converges_on_the_high_pickup_slot(self):
        window_start = datetime(2026, 12, 9, 17, 0, tzinfo=IST)
        window_end = datetime(2026, 12, 9, 19, 0, tzinfo=IST)
        best_minute, now = 17 * 60 + 30, datetime(2026, 12, 9, 16, 0, tzinfo=IST)
        chooser, outcomes = random.Random(2026), random.Random(7)
        history, picks = {}, []
        for _ in range(80):
            planned, _, _, _ = _preferred_slot(window_start, window_end, now, history, chooser)
            minute = planned.hour * 60 + planned.minute
            answered, attempts = history.get(minute, (0, 0))
            hit = outcomes.random() < (0.9 if minute == best_minute else 0.1)
            history[minute] = (answered + hit, attempts + 1)
            picks.append(minute)
        self.assertGreaterEqual(picks[-30:].count(best_minute), 24)
        self.assertGreater(len({*picks[:20]}), 1)  # it explored other slots early

    def test_same_seed_gives_the_same_slots_and_default_plan_is_stable(self):
        retailers = [r for ids in self.by_distributor.values() for r in ids[:1]][:6]
        for retailer in retailers:
            self.prepare(retailer, value=5000, sales=50000, skus={"P001": 20}, stock={"P001": 500})
        with open_database(self.database) as connection:
            seeded = [
                [(i["retailer_id"], i["planned_at"]) for i in list_today_calls(
                    connection, self.now, 100, rng=random.Random(5))["items"]]
                for _ in range(2)
            ]
            defaults = [list_today_calls(connection, self.now, 100)["items"] for _ in range(2)]
        self.assertEqual(seeded[0], seeded[1])
        self.assertEqual(defaults[0], defaults[1])


class RetailerLockTest(unittest.TestCase):
    """One retailer, one live call: whichever instance or path starts first holds the lock."""

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "lock.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", self.database)
        self.now = datetime(2026, 12, 9, 12, 30, tzinfo=IST)
        with open_database(self.database) as connection:
            connection.execute("UPDATE retailer_preferences SET Preferred_Calling_Window = '09:00-20:00'")

    def begin(self, session, retailer="R002", *, source="outbound", from_plan=False, at=None):
        with open_database(self.database) as connection:
            return begin_attempt(
                connection, session, retailer, at or self.now, source=source, from_plan=from_plan,
            )

    def test_two_instances_cannot_both_call_the_same_retailer_manually_or_from_the_plan(self):
        self.assertTrue(self.begin("instance-a"))
        self.assertFalse(self.begin("instance-b"))                                  # manual vs manual
        self.assertFalse(self.begin("instance-c", from_plan=True))                  # plan vs manual
        self.assertTrue(self.begin("instance-d", "R003"))                           # another retailer is free

    def test_threads_racing_for_one_retailer_produce_exactly_one_call(self):
        def start(index):
            return self.begin(f"racer-{index}", from_plan=index % 2 == 0)
        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(start, range(6)))
        self.assertEqual(sum(results), 1)

    def test_the_lock_is_released_when_the_call_ends_and_expires_after_the_lease(self):
        self.assertTrue(self.begin("first"))
        with open_database(self.database) as connection:
            finish_attempt(connection, "first", None, self.now + timedelta(minutes=1), "interrupted")
        self.assertTrue(self.begin("second", at=self.now + timedelta(minutes=2)))
        # A crashed instance never finishes its call; the lock lapses after the lease.
        self.assertFalse(self.begin("third", at=self.now + timedelta(minutes=5)))
        self.assertTrue(self.begin("fourth", at=self.now + timedelta(minutes=2) + LEASE + timedelta(seconds=1)))

    def schedule_due_callback(self, retailer="R002"):
        return callback_session(retailer, self.database).schedule_callback("2026-12-09 12:00 IST", "Follow-up")

    def test_a_live_call_blocks_a_callback_claim_for_that_retailer(self):
        callback = self.schedule_due_callback()
        self.assertTrue(self.begin("outbound-live"))
        with open_database(self.database) as connection:
            self.assertIsNone(claim_callback(connection, callback["callback_id"], "R002", "tok", self.now))
            row = next(r for r in callback_history(connection, self.now) if r["callback_id"] == callback["callback_id"])
        self.assertEqual(row["availability"], "retailer_busy")

    def test_a_claimed_callback_blocks_outbound_calls_but_not_its_own_attempt(self):
        callback = self.schedule_due_callback()
        with open_database(self.database) as connection:
            self.assertIsNotNone(claim_callback(connection, callback["callback_id"], "R002", "tok", self.now))
        self.assertFalse(self.begin("manual", at=self.now + timedelta(seconds=1)))
        self.assertFalse(self.begin("planned", from_plan=True, at=self.now + timedelta(seconds=1)))
        self.assertTrue(self.begin("callback-call", source="callback", at=self.now + timedelta(seconds=1)))
        # Once the callback call is live, nothing else can claim that retailer.
        self.assertFalse(self.begin("late-manual", at=self.now + timedelta(seconds=2)))


class DistributorCapForEveryCallTest(unittest.TestCase):
    """When the per-distributor limit is switched on it applies to manual and callback calls too."""

    CAP = 2

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"MARICO_MAX_CALLS_PER_DISTRIBUTOR": str(self.CAP)}))
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.database = directory / "cap.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", self.database)
        self.now = datetime(2026, 12, 9, 12, 30, tzinfo=IST)
        with open_database(self.database) as connection:
            connection.execute(
                "UPDATE retailer_preferences SET Preferred_Calling_Window = '09:00-20:00', Do_Not_Call_Flag = 'No'"
            )
            self.same, self.other = {}, None
            for row in connection.execute("SELECT Retailer_ID, Distributor_ID FROM retailer_master ORDER BY 1"):
                self.same.setdefault(row["Distributor_ID"], []).append(row["Retailer_ID"])
        (self.distributor, ids), (_, others) = list(self.same.items())[:2]
        self.first, self.second, self.third, self.fourth = ids[:4]
        self.other = others[0]

    def begin(self, session, retailer, *, source="outbound", from_plan=False, at=None):
        with open_database(self.database) as connection:
            return begin_attempt(
                connection, session, retailer, at or self.now, source=source, from_plan=from_plan,
                max_active_calls_per_distributor=self.CAP,
            )

    def test_manual_calls_stop_at_the_cap_and_resume_when_one_ends(self):
        self.assertTrue(self.begin("a", self.first))
        self.assertTrue(self.begin("b", self.second))
        self.assertFalse(self.begin("c", self.third))                    # third manual call refused
        self.assertTrue(self.begin("d", self.other))                     # another distributor is unaffected
        with open_database(self.database) as connection:
            finish_attempt(connection, "a", None, self.now + timedelta(minutes=1), "interrupted")
        self.assertTrue(self.begin("e", self.third, at=self.now + timedelta(minutes=2)))

    def test_callback_calls_are_blocked_and_shown_as_distributor_busy(self):
        callback = callback_session(self.third, self.database).schedule_callback("2026-12-09 12:00 IST", "Follow-up")
        self.begin("a", self.first)
        self.begin("b", self.second)
        with open_database(self.database) as connection:
            self.assertIsNone(claim_callback(connection, callback["callback_id"], self.third, "tok", self.now))
            row = next(r for r in callback_history(connection, self.now) if r["callback_id"] == callback["callback_id"])
            plan = list_today_calls(connection, self.now, 50, max_active_calls_per_distributor=self.CAP)
        self.assertEqual(row["availability"], "distributor_busy")
        self.assertFalse(self.begin("cb", self.third, source="callback"))
        item = next(i for i in plan["items"] if i.get("callback_id") == callback["callback_id"])
        self.assertEqual(item["status"], "scheduled")
        with open_database(self.database) as connection:  # once a slot frees up the callback is ready again
            finish_attempt(connection, "a", None, self.now + timedelta(minutes=1), "interrupted")
            claimed = claim_callback(
                connection, callback["callback_id"], self.third, "tok", self.now + timedelta(minutes=2)
            )
        self.assertIsNotNone(claimed)

    def test_a_planned_call_and_a_manual_call_share_the_same_limit(self):
        self.assertTrue(self.begin("plan", self.first, from_plan=True))
        self.assertTrue(self.begin("manual", self.second))
        self.assertFalse(self.begin("late-plan", self.third, from_plan=True))
        self.assertFalse(self.begin("late-manual", self.fourth))



class DistributorCapOffByDefaultTest(unittest.TestCase):
    def test_the_limit_is_off_unless_a_positive_number_is_configured(self):
        for value, expected in (("5", 5), ("1", 1), ("", UNLIMITED_CALLS), ("0", UNLIMITED_CALLS),
                                ("-3", UNLIMITED_CALLS), ("many", UNLIMITED_CALLS)):
            with self.subTest(value=value), patch.dict(os.environ, {"MARICO_MAX_CALLS_PER_DISTRIBUTOR": value}):
                self.assertEqual(max_calls_per_distributor(), expected)
        with patch.dict(os.environ):
            os.environ.pop("MARICO_MAX_CALLS_PER_DISTRIBUTOR", None)
            self.assertEqual(max_calls_per_distributor(), UNLIMITED_CALLS)

    def test_without_a_limit_every_retailer_of_a_distributor_can_be_on_a_call(self):
        self.enterContext(patch.dict(os.environ, {"MARICO_MAX_CALLS_PER_DISTRIBUTOR": ""}))
        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "open.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", database)
        now = datetime(2026, 12, 9, 12, 30, tzinfo=IST)
        with open_database(database) as connection:
            retailers = [row[0] for row in connection.execute(
                "SELECT Retailer_ID FROM retailer_master WHERE Distributor_ID = 'D001' ORDER BY 1")]
            started = [
                begin_attempt(connection, f"s-{rid}", rid, now, source="outbound") for rid in retailers
            ]
        self.assertEqual(len(retailers), 10)
        self.assertTrue(all(started))
