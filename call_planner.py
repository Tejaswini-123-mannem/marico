"""Today's simulator call plan and the observed retailer pickup history."""

import random
from collections import defaultdict
from datetime import datetime, time, timedelta
from math import ceil

from callback_queue import (
    CALLBACK_DUE_AT, ELIGIBLE, IST, LEASE, calling_window, ensure_attempt_tables, ensure_callback_schema,
    queue_parameters, timestamp,
)
from purchase_history import EFFECTIVE_PURCHASE_HISTORY_SQL
from stock_holds import EFFECTIVE_STOCK_SQL, ensure_stock_schema

LOOKBACK = timedelta(days=30)
SLOT_MINUTES = 30
REPLENISHMENT_THRESHOLD = 0.8
TOP_OVERDUE_SKUS = 3
# Priority_Score = 100 * (0.35 U + 0.30 V + 0.20 C + 0.15 S); factors are in [0, 1].
WEIGHT_URGENCY, WEIGHT_VALUE, WEIGHT_CALLBACK, WEIGHT_STOCK = 0.35, 0.30, 0.20, 0.15
SEGMENT_WEIGHT = {"High": 1.0, "Medium": 0.6, "Low": 0.3}
DEFAULT_SEGMENT_WEIGHT = 0.3

ACTIVE_ATTEMPT = "(a.result = 'in_progress' AND a.started_at > :lease_cutoff)"
ATTEMPTED_TODAY = """(a.result IN ('answered', 'no_answer')
                      AND a.started_at >= :day_start AND a.started_at < :day_end)"""
HANDLED_OR_ACTIVE = f"({ATTEMPTED_TODAY} OR {ACTIVE_ATTEMPT})"
RETAILER_FIELDS = """
    r.Retailer_ID AS retailer_id, r.Retailer_Name AS retailer_name,
    r.Distributor_ID AS distributor_id, p.Preferred_Language AS preferred_language,
    p.Preferred_Calling_Window AS calling_window_ist
"""


def ensure_attempt_schema(connection):
    ensure_attempt_tables(connection)


def _today_parameters(now, max_active=None):
    if now.utcoffset() is None:
        raise ValueError("now must include a time zone")
    today = now.astimezone(IST).date()
    return queue_parameters(now, max_active) | {
        "day_start": timestamp(datetime.combine(today, time.min, IST)),
        "day_end": timestamp(datetime.combine(today + timedelta(days=1), time.min, IST)),
        "lease_cutoff": timestamp(now - LEASE),
    }


def begin_attempt(
    connection, session_id, retailer_id, now, *, source, from_plan=False,
    max_active_calls_per_distributor=None,
):
    """Record a call and take the per-retailer lock, in one atomic statement.

    Every call is refused while another call to the same retailer is in progress, whichever
    instance placed it. A call that is not itself a claimed callback is also refused while a
    callback to that retailer holds a claim. Every call is also refused while its distributor
    already has max_active_calls_per_distributor calls in progress. A planned outbound call
    additionally needs the retailer to be callable today."""
    ensure_attempt_schema(connection)
    inserted = connection.execute(
        f"""INSERT INTO call_attempts (session_id, retailer_id, source, started_at)
            SELECT :session_id, :retailer_id, :source, :now
            WHERE NOT EXISTS (
                SELECT 1 FROM call_attempts live
                WHERE live.retailer_id = :retailer_id AND {ACTIVE_ATTEMPT.replace("a.", "live.")}
            )
            AND (:source = 'callback' OR NOT EXISTS (
                SELECT 1 FROM callbacks claimed
                WHERE claimed.retailer_id = :retailer_id AND claimed.status = 'in_progress'
                  AND claimed.lease_until > :now
            ))
            AND (
                SELECT COUNT(*) FROM call_attempts a
                JOIN retailer_master peer ON peer.Retailer_ID = a.retailer_id
                WHERE {ACTIVE_ATTEMPT} AND peer.Distributor_ID = (
                    SELECT Distributor_ID FROM retailer_master WHERE Retailer_ID = :retailer_id
                )
            ) < :max_active
            AND (NOT :planned_outbound OR (
                EXISTS (
                    SELECT 1 FROM retailer_preferences p
                    WHERE p.Retailer_ID = :retailer_id AND p.Do_Not_Call_Flag = 'No'
                      AND :local_time >= substr(p.Preferred_Calling_Window, 1, 5)
                      AND :local_time < substr(p.Preferred_Calling_Window, 7, 5)
                )
                AND NOT EXISTS (
                    SELECT 1 FROM call_attempts a
                    WHERE a.retailer_id = :retailer_id AND {HANDLED_OR_ACTIVE}
                )
            ))
            ON CONFLICT(session_id) DO NOTHING""",
        _today_parameters(now, max_active_calls_per_distributor) | {
            "session_id": session_id,
            "retailer_id": retailer_id,
            "source": source,
            "planned_outbound": from_plan and source == "outbound",
        },
    )
    return inserted.rowcount == 1


def finish_attempt(connection, session_id, answered_at, finished_at, result):
    ensure_attempt_schema(connection)
    connection.execute(
        """UPDATE call_attempts SET answered_at = ?, finished_at = ?, result = ?
           WHERE session_id = ? AND result = 'in_progress'""",
        (timestamp(answered_at) if answered_at else None, timestamp(finished_at), result, session_id),
    )


def _window_today(row, today):
    start, end = calling_window(row["calling_window_ist"])
    return datetime.combine(today, start, IST), datetime.combine(today, end, IST)


def _refresh_after_ms(connection, parameters, now):
    """Wake at a callback deadline, lease expiry, calling-window change or local midnight."""
    today = now.date()
    midnight = datetime.combine(today, time.min, IST)
    deadlines = [midnight + timedelta(days=1)]
    minute = now.hour * 60 + now.minute
    next_slot = midnight + timedelta(minutes=(minute // SLOT_MINUTES + 1) * SLOT_MINUTES)
    windows = connection.execute(
        """SELECT DISTINCT Preferred_Calling_Window AS calling_window_ist
           FROM retailer_preferences WHERE Do_Not_Call_Flag = 'No'"""
    )
    for row in windows:
        start, end = _window_today(row, today)
        if now < start:
            deadlines.append(start)
        elif now < end:
            deadlines.append(min(next_slot, end))

    stored_deadlines = connection.execute(
        f"""SELECT (
               SELECT MIN({CALLBACK_DUE_AT}) FROM callbacks c
               JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
               WHERE {CALLBACK_DUE_AT} > :now AND c.status IN ('scheduled', 'in_progress')
                 AND p.Do_Not_Call_Flag = 'No'
           ) AS callback_due, (
               SELECT MIN(lease_until) FROM callbacks
               WHERE status = 'in_progress' AND lease_until > :now
           ) AS callback_lease, (
               SELECT MIN(started_at) FROM call_attempts
               WHERE result = 'in_progress' AND started_at > :lease_cutoff
           ) AS attempt_start""",
        parameters,
    ).fetchone()
    for key in ("callback_due", "callback_lease"):
        if date := stored_deadlines[key]:
            deadlines.append(datetime.fromisoformat(date))
    if started_at := stored_deadlines["attempt_start"]:
        deadlines.append(datetime.fromisoformat(started_at) + LEASE)
    return ceil((min(deadlines) - now).total_seconds() * 1000)


def _callback_items(connection, parameters, now):
    rows = connection.execute(
        f"""SELECT {RETAILER_FIELDS}, c.callback_id, c.reason, {CALLBACK_DUE_AT} AS due_at,
                   ({ELIGIBLE}) AS eligible_now
            FROM callbacks c JOIN retailer_master r ON r.Retailer_ID = c.retailer_id
            JOIN retailer_preferences p ON p.Retailer_ID = c.retailer_id
            WHERE {CALLBACK_DUE_AT} < :day_end AND p.Do_Not_Call_Flag = 'No'
              AND (c.status = 'scheduled' OR (c.status = 'in_progress' AND c.lease_until <= :now))
              AND NOT EXISTS (
                  SELECT 1 FROM call_attempts a WHERE a.retailer_id = c.retailer_id AND {ACTIVE_ATTEMPT}
              )
              AND NOT EXISTS (
                  SELECT 1 FROM callbacks active
                  WHERE active.retailer_id = c.retailer_id AND active.status = 'in_progress'
                    AND active.lease_until > :now
              )
            ORDER BY {CALLBACK_DUE_AT}, c.callback_id""",
        parameters,
    )
    ready, scheduled = [], []
    for row in rows:
        start, end = _window_today(row, now.date())
        planned = max(now, start, datetime.fromisoformat(row["due_at"]))
        if planned >= end:
            continue
        item = dict(row)
        eligible = item.pop("eligible_now")
        due = datetime.fromisoformat(item.pop("due_at")) <= now
        item.update(
            kind="callback", status="ready" if eligible else "scheduled", planned_at=timestamp(planned),
            _callback_due=due,
        )
        (ready if eligible else scheduled).append(item)
    scheduled.sort(key=lambda item: item["planned_at"])
    return ready + scheduled


def _pickup_history(connection, now):
    """Pickups and attempts per retailer segment and 30-minute slot, from the last 30 days."""
    history = defaultdict(dict)
    rows = connection.execute(
        """SELECT r.Retailer_Segment AS segment,
                  CAST(strftime('%H', a.started_at, '+05:30') AS INTEGER) * 60
                    + CAST(strftime('%M', a.started_at, '+05:30') AS INTEGER) AS local_minute,
                  a.result
           FROM call_attempts a JOIN retailer_master r ON r.Retailer_ID = a.retailer_id
           WHERE a.source = 'outbound' AND a.result IN ('answered', 'no_answer')
             AND a.started_at >= ? AND a.started_at < ? AND a.finished_at <= ?""",
        (timestamp(now - LOOKBACK), timestamp(now), timestamp(now)),
    )
    for row in rows:
        slot = row["local_minute"] // SLOT_MINUTES * SLOT_MINUTES
        answered, attempted = history[row["segment"]].get(slot, (0, 0))
        history[row["segment"]][slot] = (answered + (row["result"] == "answered"), attempted + 1)
    return history


def _preferred_slot(start, end, now, history, rng):
    """Thompson sampling: draw each slot's pickup rate from Beta(1 + pickups, 1 + misses)."""
    first_available = max(start, now)
    first_minute = (first_available.hour * 60 + first_available.minute) // SLOT_MINUTES * SLOT_MINUTES
    end_minute = end.hour * 60 + end.minute
    midnight = datetime.combine(now.date(), time.min, IST)
    candidates = []
    for minute in range(first_minute, end_minute, SLOT_MINUTES):
        slot_start = midnight + timedelta(minutes=minute)
        planned = max(slot_start, first_available)
        answered, attempts = history.get(minute, (0, 0))
        sample = rng.betavariate(1 + answered, 1 + attempts - answered)
        candidates.append((planned, sample, answered, attempts))
    return min(candidates, key=lambda slot: (-slot[1], slot[0])) if candidates else (first_available, 0.5, 0, 0)


def _scale(value, low, high):
    return 0.5 if high == low else (value - low) / (high - low)


def _retailer_signals(connection, parameters):
    """Urgency, value and stock inputs for every callable retailer, from effective stock."""
    profiles = {
        row["retailer_id"]: dict(row) for row in connection.execute(
            """SELECT r.Retailer_ID AS retailer_id, r.Retailer_Segment AS segment,
                      r.Estimated_Monthly_Sales_INR AS monthly_sales,
                      p.Typical_Order_Value_INR AS order_value
               FROM retailer_master r JOIN retailer_preferences p ON p.Retailer_ID = r.Retailer_ID
               WHERE p.Do_Not_Call_Flag = 'No'"""
        )
    }
    stocked = connection.execute(
        EFFECTIVE_PURCHASE_HISTORY_SQL + f"""
            SELECT h.Retailer_ID AS retailer_id, h.SKU_ID AS sku_id, m.MOQ_Units AS moq,
                   h.Days_Since_Last_Order * 1.0 / p.Purchase_Frequency_Days AS urgency,
                   h.Last_Order_Quantity_Units AS last_quantity,
                   h.Average_Monthly_Quantity_Units AS monthly_quantity,
                   {EFFECTIVE_STOCK_SQL} AS stock
            FROM effective_purchase_history h JOIN retailer_master r ON r.Retailer_ID = h.Retailer_ID
            JOIN retailer_preferences p ON p.Retailer_ID = h.Retailer_ID
            JOIN product_master m ON m.SKU_ID = h.SKU_ID
            JOIN distributor_inventory i ON i.SKU_ID = h.SKU_ID AND i.Distributor_ID = r.Distributor_ID
            WHERE p.Do_Not_Call_Flag = 'No'""",
        parameters | {"session_id": "", "history_retailer_id": None},
    )
    skus = defaultdict(list)
    for row in stocked:
        skus[row["retailer_id"]].append(row)
    for retailer_id, profile in profiles.items():
        rows = skus[retailer_id]
        in_stock = [row for row in rows if row["stock"] >= row["moq"]]
        overdue = sorted(
            (row for row in rows if row["urgency"] >= REPLENISHMENT_THRESHOLD),
            key=lambda row: (-row["urgency"], row["sku_id"]),
        )[:TOP_OVERDUE_SKUS]
        fulfillable = sum(
            row["stock"] >= max(row["moq"], row["last_quantity"], round(row["monthly_quantity"]))
            for row in overdue
        )
        profile.update(
            urgency=max((row["urgency"] for row in in_stock), default=0.0),
            due_skus=sum(row["urgency"] >= REPLENISHMENT_THRESHOLD for row in in_stock),
            fulfillability=fulfillable / len(overdue) if overdue else 0.0,
        )
    return profiles


def _score_items(items, signals):
    """Attach Priority_Score (0-100) and its factors; min-max scaling spans the plan."""
    profiles = [signals[item["retailer_id"]] for item in items]
    if not profiles:
        return
    bounds = {
        key: (min(p[key] for p in profiles), max(p[key] for p in profiles))
        for key in ("urgency", "order_value", "monthly_sales")
    }
    for item, profile in zip(items, profiles):
        urgency = _scale(profile["urgency"], *bounds["urgency"])
        value = 0.7 * _scale(profile["order_value"], *bounds["order_value"]) + 0.3 * _scale(
            profile["monthly_sales"], *bounds["monthly_sales"]
        )
        callback = 1.0 if item.get("_callback_due") else 0.0
        stock = profile["fulfillability"]
        score = 100 * (
            WEIGHT_URGENCY * urgency + WEIGHT_VALUE * value
            + WEIGHT_CALLBACK * callback + WEIGHT_STOCK * stock
        )
        item["priority_score"] = round(score, 1)
        item["priority_factors"] = {
            "urgency": round(urgency, 2), "value": round(value, 2),
            "callback": callback, "stock": round(stock, 2),
        }
        item["_tie_break"] = SEGMENT_WEIGHT.get(profile["segment"], DEFAULT_SEGMENT_WEIGHT)


def _outbound_items(connection, parameters, now, signals, rng):
    handled = {
        row[0] for row in connection.execute(
            f"""SELECT r.Retailer_ID FROM retailer_master r
                WHERE EXISTS (SELECT 1 FROM call_attempts a
                              WHERE a.retailer_id = r.Retailer_ID AND {HANDLED_OR_ACTIVE})
                   OR EXISTS (SELECT 1 FROM callbacks c WHERE c.retailer_id = r.Retailer_ID
                              AND c.due_at IS NOT NULL AND c.status IN ('scheduled', 'in_progress'))""",
            parameters,
        )
    }
    candidates = connection.execute(
        """SELECT r.Retailer_ID AS retailer_id, r.Retailer_Name AS retailer_name,
                  r.Distributor_ID AS distributor_id, r.Retailer_Segment AS segment,
                  p.Preferred_Language AS preferred_language,
                  p.Preferred_Calling_Window AS calling_window_ist
           FROM retailer_master r JOIN retailer_preferences p ON p.Retailer_ID = r.Retailer_ID
           WHERE p.Do_Not_Call_Flag = 'No' ORDER BY r.Retailer_ID"""
    ).fetchall()
    history = _pickup_history(connection, now)
    items = []
    for row in candidates:
        signal = signals[row["retailer_id"]]
        if row["retailer_id"] in handled or not signal["due_skus"]:
            continue
        start, end = _window_today(row, now.date())
        if now >= end:
            continue
        slot_rng = rng or random.Random(f"{now.date()}:{row['retailer_id']}")
        planned, _, answered, attempts = _preferred_slot(
            start, end, now, history[row["segment"]], slot_rng
        )
        item = {key: row[key] for key in row.keys() if key != "segment"}
        due_skus = signal["due_skus"]
        item.update(
            kind="outbound",
            status="ready" if planned <= now else "scheduled",
            planned_at=timestamp(planned),
            reason="Replenishment due for 1 stocked item" if due_skus == 1 else f"Replenishment due for {due_skus} stocked items",
        )
        if attempts:
            item.update(answered_count=answered, attempt_count=attempts)
        items.append(item)
    return items


def _pace_by_distributor(connection, parameters, items, cap):
    """Demote ready calls beyond a distributor's cap so its stock is not hit all at once."""
    active = defaultdict(int)
    for row in connection.execute(
        f"""SELECT r.Distributor_ID, COUNT(*) FROM call_attempts a
            JOIN retailer_master r ON r.Retailer_ID = a.retailer_id
            WHERE {ACTIVE_ATTEMPT} GROUP BY r.Distributor_ID""",
        parameters,
    ):
        active[row[0]] = row[1]
    for item in items:
        if item["status"] != "ready":
            continue
        if active[item["distributor_id"]] >= cap:
            item.update(status="scheduled", distributor_paced=True)
        else:
            active[item["distributor_id"]] += 1


def list_today_calls(
    connection, now, limit=20, *, rng=None,
    max_active_calls_per_distributor=None,
):
    """Return a capped IST call list ranked by Priority_Score.

    Pass a random.Random as rng for reproducible Thompson-sampled slots; by default
    each retailer's draw is seeded by the day and its ID so the plan is stable on refresh."""
    parameters = _today_parameters(now, max_active_calls_per_distributor)
    now = now.astimezone(IST)
    ensure_callback_schema(connection)
    ensure_attempt_schema(connection)
    ensure_stock_schema(connection)
    signals = _retailer_signals(connection, parameters)
    callbacks = _callback_items(connection, parameters, now)[:limit]
    outbound_attempts = connection.execute(
        f"""SELECT COUNT(DISTINCT a.retailer_id) FROM call_attempts a
            WHERE a.source = 'outbound' AND a.started_at >= :day_start AND a.started_at < :day_end
              AND {HANDLED_OR_ACTIVE}""",
        parameters,
    ).fetchone()[0]
    budget = limit - len(callbacks) - outbound_attempts
    outbound = _outbound_items(connection, parameters, now, signals, rng) if budget > 0 else []
    items = callbacks + outbound
    _score_items(items, signals)
    items.sort(key=lambda item: (
        item["status"] != "ready", -item["priority_score"], -item["_tie_break"],
        item["planned_at"], item["retailer_id"],
    ))
    kept_outbound = 0
    ranked = []
    for item in items:
        if item["kind"] == "outbound":
            if kept_outbound >= max(budget, 0):
                continue
            kept_outbound += 1
        ranked.append(item)
    _pace_by_distributor(connection, parameters, ranked, parameters["max_active"])
    for item in ranked:
        item.pop("_callback_due", None)
        item.pop("_tie_break", None)
    return {
        "date_ist": now.date().isoformat(),
        "items": ranked,
        "refresh_after_ms": _refresh_after_ms(connection, parameters, now),
    }
