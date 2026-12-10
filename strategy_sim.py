"""Offline 50-day Monte Carlo benchmark of four calling and callback policies.

    python strategy_sim.py [--seeds 20] [--days 50] [--database PATH] [--export-md]

The world is synthetic and hidden from the policies. A policy sees what the
production system could see: retailer attributes, a distributor stock snapshot
and its own past call outcomes. It never sees the true pickup curves.

Every policy runs on the same seeded world (common random numbers), so the
differences between rows come from the policy, not from luck. The numbers are
only as realistic as the assumptions in SimConfig and Environment.
"""

import argparse
import math
import random
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from load_data import ROOT, build_database
from tools import open_database

DAY = 1440
FIRST_SLOT, LAST_SLOT_END = 600, 1140  # every calling window sits inside 10:00-19:00 IST
START_MARKER, END_MARKER = "<!-- strategy-benchmark:start -->", "<!-- strategy-benchmark:end -->"
SEGMENT_TIEBREAK = {"High": 1.0, "Medium": 0.6, "Low": 0.3}


@dataclass(frozen=True)
class SimConfig:
    days: int = 50
    slot_minutes: int = 30
    slot_capacity: int = 3          # calls the voice workers can dial per 30-minute slot
    fresh_per_day: int = 8          # new outbound calls planned per day
    max_attempts: int = 4           # first dial plus up to three retries
    distributor_cap: int = 2        # used only by the stock-aware policy
    burn_in_days: int = 15          # Policy 2 freezes its pickup table after this
    sla_minutes: int = 10
    overdue_threshold: float = 0.8


@dataclass(frozen=True)
class Retailer:
    rid: str
    distributor: str
    segment: str
    window: tuple
    frequency: int
    order_value: float
    monthly_sales: float


@dataclass(frozen=True)
class SkuLine:
    rid: str
    sku: str
    days: int
    last_quantity: int
    monthly_quantity: float


@dataclass
class World:
    retailers: list
    lines: list
    price: dict
    moq: dict
    stock: dict


def load_world(database: Path) -> World:
    with open_database(database) as connection:
        retailers = [
            Retailer(
                row["Retailer_ID"], row["Distributor_ID"], row["Retailer_Segment"],
                tuple(int(part[:2]) * 60 + int(part[3:5]) for part in row["Preferred_Calling_Window"].split("-")),
                row["Purchase_Frequency_Days"], float(row["Typical_Order_Value_INR"]),
                float(row["Estimated_Monthly_Sales_INR"]),
            )
            for row in connection.execute(
                """SELECT r.Retailer_ID, r.Distributor_ID, r.Retailer_Segment, r.Estimated_Monthly_Sales_INR,
                          p.Preferred_Calling_Window, p.Purchase_Frequency_Days, p.Typical_Order_Value_INR
                   FROM retailer_master r JOIN retailer_preferences p USING (Retailer_ID)
                   WHERE p.Do_Not_Call_Flag = 'No' ORDER BY r.Retailer_ID"""
            )
        ]
        eligible = {retailer.rid for retailer in retailers}
        lines = [
            SkuLine(row["Retailer_ID"], row["SKU_ID"], row["Days_Since_Last_Order"],
                    row["Last_Order_Quantity_Units"], float(row["Average_Monthly_Quantity_Units"]))
            for row in connection.execute(
                "SELECT * FROM purchase_history ORDER BY Retailer_ID, SKU_ID"
            ) if row["Retailer_ID"] in eligible
        ]
        products = connection.execute(
            "SELECT SKU_ID, Distributor_Billing_Price_INR, MOQ_Units FROM product_master"
        ).fetchall()
        stock = {
            (row["Distributor_ID"], row["SKU_ID"]): row["Available_Stock_Units"]
            for row in connection.execute("SELECT * FROM distributor_inventory")
        }
    return World(
        retailers, lines,
        {row[0]: float(row[1]) for row in products}, {row[0]: row[2] for row in products}, stock,
    )


def desired_quantity(line: SkuLine, moq: int) -> int:
    return max(moq, line.last_quantity, round(line.monthly_quantity))


class Environment:
    """Hidden ground truth: pickup curves, retailer intent, background orders and stock flow."""

    def __init__(self, world: World, config: SimConfig, seed: int):
        self.world, self.config, self.seed = world, config, seed
        rng = random.Random(seed)
        self.peak = {segment: rng.uniform(FIRST_SLOT, LAST_SLOT_END) for segment in sorted(SEGMENT_TIEBREAK) + ["Rural / Semi-urban"]}
        self.jitter = {retailer.rid: rng.gauss(0, 25) for retailer in world.retailers}
        self.by_id = {retailer.rid: retailer for retailer in world.retailers}
        self.days = {(line.rid, line.sku): line.days for line in world.lines}
        self.lines = defaultdict(list)
        for line in world.lines:
            self.lines[line.rid].append(line)
        self.stock = dict(world.stock)
        by_sku = defaultdict(list)
        for (distributor, sku), units in world.stock.items():
            by_sku[sku].append(units)
        # Restock level: the opening stock, or the SKU's median where a distributor started empty.
        self.baseline = {
            key: units or max(20, int(statistics.median(by_sku[key[1]]))) for key, units in world.stock.items()
        }
        self.background = [[rng.random() for _ in range(len(world.lines))] for _ in range(config.days)]
        self.supply = [{key: (rng.random(), rng.random(), rng.random()) for key in self.stock} for _ in range(config.days)]

    def u(self, *key) -> float:
        return random.Random(f"{self.seed}|{'|'.join(map(str, key))}").random()

    # -- daily dynamics ----------------------------------------------------------------
    def start_day(self, day: int):
        if day:
            for key in self.days:
                self.days[key] += 1
        for index, line in enumerate(self.world.lines):
            frequency = self.by_id[line.rid].frequency
            key = (line.rid, line.sku)
            if self.days[key] > 1.3 * frequency and self.background[day][index] < 0.08:
                # The retailer reordered through another channel, taking stock from the distributor.
                self.days[key] = 0
                self._take(self.by_id[line.rid].distributor, line)
        for key, (demand, restock, size) in self.supply[day].items():
            self.stock[key] = max(0, self.stock[key] - int(self.baseline[key] * 0.035 * 2 * demand))
            if self.stock[key] <= 0.15 * self.baseline[key] and restock < 0.12:
                self.stock[key] = int(self.baseline[key] * (0.9 + 0.4 * size))

    def _take(self, distributor, line):
        key = (distributor, line.sku)
        moq = self.world.moq[line.sku]
        quantity = min(desired_quantity(line, moq), self.stock[key])
        if quantity >= moq:
            self.stock[key] -= quantity

    # -- truth models ------------------------------------------------------------------
    def pickup_probability(self, retailer: Retailer, slot_start: int) -> float:
        distance = (slot_start + 15) - (self.peak[retailer.segment] + self.jitter[retailer.rid])
        return 0.10 + 0.75 * math.exp(-((distance / 45) ** 2))

    @staticmethod
    def callback_pickup_probability(lateness_minutes: float) -> float:
        return 0.9 if lateness_minutes <= 10 else 0.55 if lateness_minutes <= 60 else 0.3

    @staticmethod
    def order_intent(urgency: float) -> float:
        return 0.25 + 0.35 * min(urgency / 2, 1)

    # -- ordering ----------------------------------------------------------------------
    def top_overdue(self, retailer: Retailer, threshold: float):
        rows = sorted(
            ((self.days[(line.rid, line.sku)] / retailer.frequency, line.sku, line) for line in self.lines[retailer.rid]),
            key=lambda row: (-row[0], row[1]),
        )
        return [row for row in rows if row[0] >= threshold][:3]

    def place_order(self, retailer: Retailer, threshold: float):
        """Fill the top overdue SKUs from live stock; return (gmv, lines_filled, lines_wanted)."""
        gmv, filled, wanted = 0.0, 0, 0
        for _, sku, line in self.top_overdue(retailer, threshold):
            wanted += 1
            key, moq = (retailer.distributor, sku), self.world.moq[sku]
            quantity = min(desired_quantity(line, moq), self.stock[key])
            if quantity >= moq:
                self.stock[key] -= quantity
                self.days[(retailer.rid, sku)] = 0
                gmv += quantity * self.world.price[sku]
                filled += 1
        return gmv, filled, wanted


@dataclass
class Feature:
    retailer: Retailer
    urgency: float      # highest days / frequency over all SKUs
    urgency_norm: float
    value_norm: float
    stock_score: float  # share of the top-3 overdue SKUs the distributor can cover now
    overdue: bool


@dataclass
class Request:
    kind: str           # fresh | retry | callback
    retailer: Retailer
    earliest: int       # absolute minute
    attempt: int = 0
    requested: int = 0  # callback time, absolute minute


def minmax(values):
    low, high = min(values), max(values)
    return lambda value: 0.5 if high == low else (value - low) / (high - low)


class SchedulingPolicy:
    name = ""
    exact_callbacks = False
    distributor_cap = False
    stock_aware = False

    def __init__(self, config: SimConfig, seed: int):
        self.config = config
        self.rng = random.Random(seed * 7919 + 13)
        self.counts = defaultdict(lambda: [0, 0])      # (segment, slot) -> [pickups, attempts]
        self.conversion = defaultdict(lambda: [0, 0])  # (segment, urgency bucket) -> [orders, answered]
        self.day = 0

    # hooks ---------------------------------------------------------------------------
    def eligible(self, feature: Feature) -> bool:
        return feature.overdue

    def plan_fresh(self, features, limit):
        raise NotImplementedError

    def request_priority(self, request, feature):
        raise NotImplementedError

    def retry_earliest(self, request, now, feature):
        raise NotImplementedError

    def observe_pickup(self, retailer, slot, answered):
        self.counts[(retailer.segment, slot)][0] += answered
        self.counts[(retailer.segment, slot)][1] += 1

    def observe_conversion(self, retailer, urgency, ordered):
        bucket = (retailer.segment, 0 if urgency < 1.2 else 1 if urgency < 1.6 else 2)
        self.conversion[bucket][0] += ordered
        self.conversion[bucket][1] += 1

    # shared helpers --------------------------------------------------------------------
    @staticmethod
    def slots(retailer, config):
        start, end = retailer.window
        return list(range(start, end - config.slot_minutes + 1, config.slot_minutes))

    def posterior(self, retailer, slot):
        pickups, attempts = self.counts[(retailer.segment, slot)]
        return 1 + pickups, 1 + attempts - pickups

    def thompson_slot(self, retailer, after=None):
        slots = [s for s in self.slots(retailer, self.config) if after is None or s > after]
        if not slots:
            return None
        return max(slots, key=lambda s: (self.rng.betavariate(*self.posterior(retailer, s)), -s))

    def best_posterior_slot(self, retailer, after):
        slots = [s for s in self.slots(retailer, self.config) if s > after]
        if not slots:
            return None
        return max(slots, key=lambda s: (self.posterior(retailer, s)[0] / sum(self.posterior(retailer, s)), -s))

    def conversion_estimate(self, retailer, urgency):
        bucket = (retailer.segment, 0 if urgency < 1.2 else 1 if urgency < 1.6 else 2)
        orders, answered = self.conversion[bucket]
        return (orders + 1) / (answered + 2)


class Policy1_Baseline_FIFO(SchedulingPolicy):
    """Queue in Retailer_ID order, first slot of the window, fixed +60 minute retry, FIFO callbacks."""

    name = "Policy1_Baseline_FIFO"

    def plan_fresh(self, features, limit):
        chosen = sorted((f for f in features if self.eligible(f)), key=lambda f: f.retailer.rid)[:limit]
        return [(f, f.retailer.window[0]) for f in chosen]

    def request_priority(self, request, feature):
        return (request.earliest, request.retailer.rid)

    def retry_earliest(self, request, now, feature):
        return now + 60


class Policy2_ValueWeighted_ExpBackoff(SchedulingPolicy):
    """Urgency plus value, a smoothed pickup table frozen after burn-in, exponential backoff."""

    name = "Policy2_ValueWeighted_ExpBackoff"
    BACKOFF = (30, 90)

    def observe_pickup(self, retailer, slot, answered):
        if self.day < self.config.burn_in_days:
            super().observe_pickup(retailer, slot, answered)

    def smoothed_slot(self, retailer):
        def rate(slot):
            pickups, attempts = self.counts[(retailer.segment, slot)]
            return (pickups + 1) / (attempts + 2)
        return max(self.slots(retailer, self.config), key=lambda s: (rate(s), -s))

    def plan_fresh(self, features, limit):
        chosen = sorted(
            (f for f in features if self.eligible(f)),
            key=lambda f: (-(f.urgency_norm + f.value_norm), f.retailer.rid),
        )[:limit]
        return [(f, self.smoothed_slot(f.retailer)) for f in chosen]

    def request_priority(self, request, feature):
        if request.kind == "callback":
            return (0, request.requested, request.retailer.rid)
        return (1, -(feature.urgency_norm + feature.value_norm), request.retailer.rid)

    def retry_earliest(self, request, now, feature):
        if request.attempt <= len(self.BACKOFF):
            return now + self.BACKOFF[request.attempt - 1]
        return (now // DAY + 1) * DAY + FIRST_SLOT


class Policy3_ThompsonBandit_SmartReslot(SchedulingPolicy):
    """Composite urgency, value and callback score; Thompson-sampled slots; re-slot after a miss."""

    name = "Policy3_ThompsonBandit_SmartReslot"
    exact_callbacks = True

    def score(self, feature, callback):
        return 0.35 * feature.urgency_norm + 0.30 * feature.value_norm + 0.20 * callback

    def plan_fresh(self, features, limit):
        chosen = sorted(
            (f for f in features if self.eligible(f)),
            key=lambda f: (-self.score(f, 0), -SEGMENT_TIEBREAK.get(f.retailer.segment, 0.3), f.retailer.rid),
        )[:limit]
        return [(f, self.thompson_slot(f.retailer)) for f in chosen]

    def request_priority(self, request, feature):
        callback = request.kind == "callback"
        return (-self.score(feature, 1.0 if callback else 0.0), request.retailer.rid)

    def retry_earliest(self, request, now, feature):
        slot = self.best_posterior_slot(request.retailer, now % DAY)
        if slot is None:  # nothing left in today's window
            return (now // DAY + 1) * DAY + self.thompson_slot(request.retailer)
        return (now // DAY) * DAY + slot


class Policy4_StockAware_ExpectedRev(Policy3_ThompsonBandit_SmartReslot):
    """Expected revenue ranking with stock fulfillability, a distributor cap and stock-aware retries."""

    name = "Policy4_StockAware_ExpectedRev"
    distributor_cap = True
    stock_aware = True

    def eligible(self, feature):
        return feature.overdue and feature.stock_score > 0

    def expected_revenue(self, feature, slot, pickup=None):
        retailer = feature.retailer
        if pickup is None:
            alpha, beta = self.posterior(retailer, slot)
            pickup = alpha / (alpha + beta)
        return pickup * self.conversion_estimate(retailer, feature.urgency) * retailer.order_value * feature.stock_score

    def plan_fresh(self, features, limit):
        planned = []
        for feature in features:
            if self.eligible(feature):
                slot = self.thompson_slot(feature.retailer)
                planned.append((self.expected_revenue(feature, slot), feature, slot))
        planned.sort(key=lambda row: (-row[0], row[1].retailer.rid))
        return [(feature, slot) for _, feature, slot in planned[:limit]]

    def request_priority(self, request, feature):
        if request.kind == "callback":
            revenue = self.expected_revenue(feature, None, pickup=0.9) * 1.5  # callbacks convert more often
            return (-revenue, request.retailer.rid)
        slot = request.earliest % DAY // self.config.slot_minutes * self.config.slot_minutes
        return (-self.expected_revenue(feature, slot), request.retailer.rid)

    def retry_earliest(self, request, now, feature):
        if feature.stock_score == 0:  # the distributor cannot cover this retailer, so wait for restock
            return (now // DAY + 1) * DAY + self.thompson_slot(request.retailer)
        return super().retry_earliest(request, now, feature)


POLICIES = (
    Policy1_Baseline_FIFO, Policy2_ValueWeighted_ExpBackoff,
    Policy3_ThompsonBandit_SmartReslot, Policy4_StockAware_ExpectedRev,
)


@dataclass
class Metrics:
    attempts: int = 0
    connected: int = 0
    orders: int = 0
    aborted: int = 0
    gmv: float = 0.0
    callbacks: int = 0
    callbacks_on_time: int = 0

    @property
    def pickup_rate(self):
        return 100 * self.connected / max(self.attempts, 1)

    @property
    def gmv_per_100(self):
        return 100 * self.gmv / max(self.attempts, 1)

    @property
    def aborted_rate(self):
        return 100 * self.aborted / max(self.connected, 1)

    @property
    def sla(self):
        return 100 * self.callbacks_on_time / max(self.callbacks, 1)


def simulate(policy_class, world: World, config: SimConfig, seed: int) -> Metrics:
    environment = Environment(world, config, seed)
    policy = policy_class(config, seed)
    metrics = Metrics()
    pending, cooldown = [], {}
    order_value = minmax([r.order_value for r in world.retailers])
    sales = minmax([r.monthly_sales for r in world.retailers])
    value_norm = {r.rid: 0.7 * order_value(r.order_value) + 0.3 * sales(r.monthly_sales) for r in world.retailers}
    horizon = config.days * DAY

    def features_for(day):
        rows = {}
        urgencies = {}
        for retailer in world.retailers:
            ratios = [environment.days[(l.rid, l.sku)] / retailer.frequency for l in environment.lines[retailer.rid]]
            urgencies[retailer.rid] = max(ratios, default=0.0)
        urgency = minmax(list(urgencies.values()))
        for retailer in world.retailers:
            top = environment.top_overdue(retailer, config.overdue_threshold)
            covered = sum(
                environment.stock[(retailer.distributor, sku)] >= desired_quantity(line, world.moq[sku])
                for _, sku, line in top
            )
            rows[retailer.rid] = Feature(
                retailer, urgencies[retailer.rid], urgency(urgencies[retailer.rid]),
                value_norm[retailer.rid], covered / len(top) if top else 0.0, bool(top),
            )
        return rows

    def finish_order(retailer, urgency, answered_kind):
        gmv, filled, wanted = environment.place_order(retailer, config.overdue_threshold)
        if filled:
            metrics.orders += 1
            metrics.gmv += gmv
        elif wanted:
            metrics.aborted += 1

    def fit_to_window(retailer, earliest):
        """Move a retry that would fall outside the retailer's window to the next window start."""
        minute = earliest % DAY
        if minute >= retailer.window[1]:
            return (earliest // DAY + 1) * DAY + retailer.window[0]
        if minute < retailer.window[0]:
            return (earliest // DAY) * DAY + retailer.window[0]
        return earliest

    for day in range(config.days):
        policy.day = day
        environment.start_day(day)
        features = features_for(day)
        busy = {request.retailer.rid for request in pending}
        candidates = [
            f for rid, f in features.items() if rid not in busy and cooldown.get(rid, -1) < day
        ]
        for feature, slot in policy.plan_fresh(candidates, config.fresh_per_day):
            pending.append(Request("fresh", feature.retailer, day * DAY + slot))

        for slot_start in range(FIRST_SLOT, LAST_SLOT_END, config.slot_minutes):
            slot_abs, slot_end = day * DAY + slot_start, day * DAY + slot_start + config.slot_minutes
            ready = []
            for request in pending:
                window = request.retailer.window
                if request.kind == "callback":
                    due = slot_abs <= request.requested < slot_end or request.requested < slot_abs
                    due = due if policy.exact_callbacks else request.requested <= slot_abs
                    if due:
                        ready.append(request)
                elif request.earliest < slot_end and window[0] <= slot_start and slot_start + config.slot_minutes <= window[1]:
                    ready.append(request)
            ready.sort(key=lambda request: policy.request_priority(request, features[request.retailer.rid]))
            served, per_distributor = [], defaultdict(int)
            for request in ready:
                if len(served) >= config.slot_capacity:
                    break
                if policy.distributor_cap and per_distributor[request.retailer.distributor] >= config.distributor_cap:
                    continue
                per_distributor[request.retailer.distributor] += 1
                served.append(request)

            for position, request in enumerate(served):
                pending.remove(request)
                retailer, feature = request.retailer, features[request.retailer.rid]
                if request.kind == "callback" and policy.exact_callbacks and slot_abs <= request.requested < slot_end:
                    dial = request.requested
                else:
                    dial = max(slot_abs + 3 * position, request.requested if request.kind == "callback" else request.earliest)
                metrics.attempts += 1
                key = (retailer.rid, dial)
                if request.kind == "callback":
                    lateness = abs(dial - request.requested)
                    metrics.callbacks_on_time += lateness <= config.sla_minutes
                    answered = environment.u("cb", *key) < environment.callback_pickup_probability(lateness)
                else:
                    answered = environment.u("pick", *key) < environment.pickup_probability(retailer, slot_start)
                    policy.observe_pickup(retailer, slot_start, answered)
                if not answered:
                    if request.kind != "callback" and request.attempt + 1 < config.max_attempts:
                        retry = Request("retry", retailer, 0, request.attempt + 1)
                        earliest = policy.retry_earliest(retry, dial, feature)
                        retry.earliest = fit_to_window(retailer, earliest)
                        pending.append(retry)
                    continue

                metrics.connected += 1
                cooldown[retailer.rid] = day + max(2, retailer.frequency // 2)
                if request.kind == "callback":
                    if environment.u("cb-order", *key) < 0.55:
                        finish_order(retailer, feature.urgency, "callback")
                    continue
                outcome = environment.u("outcome", *key)
                intent = environment.order_intent(feature.urgency)
                policy.observe_conversion(retailer, feature.urgency, outcome < intent)
                if outcome < intent:
                    finish_order(retailer, feature.urgency, "fresh")
                elif (outcome - intent) / (1 - intent) < 0.35:  # busy: asks for a callback at a time
                    wait = 5 * round((60 + 180 * environment.u("cb-gap", *key)) / 5)
                    requested = dial + wait
                    if requested % DAY >= 1170:  # after 19:30 the callback moves to the next morning
                        requested = (requested // DAY + 1) * DAY + FIRST_SLOT + 5 * int(24 * environment.u("cb-am", *key))
                    if requested < horizon:
                        metrics.callbacks += 1
                        pending.append(Request("callback", retailer, requested, requested=requested))
        # Callbacks and retries that missed their slot today stay pending and run late tomorrow.
    return metrics


def run_benchmark(database: Path, seeds, config: SimConfig):
    world = load_world(database)
    results = {}
    for policy_class in POLICIES:
        results[policy_class.name] = [simulate(policy_class, world, config, seed) for seed in seeds]
    return results


def summarise(results):
    table = {}
    for name, runs in results.items():
        columns = {
            "pickup": [m.pickup_rate for m in runs], "gmv": [m.gmv_per_100 for m in runs],
            "aborted": [m.aborted_rate for m in runs], "sla": [m.sla for m in runs],
        }
        table[name] = {
            key: (statistics.mean(values), statistics.stdev(values) if len(values) > 1 else 0.0)
            for key, values in columns.items()
        }
        table[name]["attempts"] = statistics.mean(m.attempts for m in runs)
    return table


def markdown_table(table, seeds, config):
    lines = [
        "### Strategy benchmark",
        "",
        f"{config.days}-day replay over {len(seeds)} seeded worlds, mean ± standard deviation. "
        "Synthetic world: assumed pickup curves, retailer intent and stock flow (see `strategy_sim.py`); "
        "read the ranking, not the absolute values.",
        "",
        "| Policy | Connected pickup rate (%) | GMV per 100 attempted calls (₹) | Stockout-aborted rate (% of connected calls) | Callback SLA within ±10 min (%) | Attempts |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for name, row in table.items():
        lines.append(
            f"| {name} | {row['pickup'][0]:.1f} ± {row['pickup'][1]:.1f} | {row['gmv'][0]:,.0f} ± {row['gmv'][1]:,.0f} "
            f"| {row['aborted'][0]:.1f} ± {row['aborted'][1]:.1f} | {row['sla'][0]:.1f} ± {row['sla'][1]:.1f} "
            f"| {row['attempts']:.0f} |"
        )
    return "\n".join(lines)


def export_markdown(section: str, path: Path):
    """Append the benchmark to a Markdown file, replacing an earlier export between its markers."""
    block = f"{START_MARKER}\n{section}\n{END_MARKER}\n"
    text = path.read_text() if path.exists() else ""
    if START_MARKER in text and END_MARKER in text:
        head, rest = text.split(START_MARKER, 1)
        tail = rest.split(END_MARKER, 1)[1].lstrip("\n")
        text = head + block + ("\n" + tail if tail else "")
    else:
        text = text.rstrip("\n") + ("\n\n" if text else "") + block
    path.write_text(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--days", type=int, default=50)
    parser.add_argument("--database", type=Path, help="SQLite file to read; default is a fresh import of the workbook")
    parser.add_argument("--export-md", action="store_true", help="append the table to SUBMISSION.md")
    args = parser.parse_args(argv)
    config = SimConfig(days=args.days)
    seeds = list(range(args.seeds))
    with TemporaryDirectory() as directory:
        database = args.database
        if database is None:
            database = Path(directory) / "benchmark.db"
            build_database(ROOT / "Marico_Synthetic_Data.xlsx", database)
        table = summarise(run_benchmark(database, seeds, config))
    section = markdown_table(table, seeds, config)
    print(section)
    if args.export_md:
        export_markdown(section, ROOT / "SUBMISSION.md")
        print("\nWrote the table to SUBMISSION.md")


if __name__ == "__main__":
    sys.exit(main())
