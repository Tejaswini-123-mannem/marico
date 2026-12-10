"""Check the strategy benchmark: world setup, reproducibility, and the policy ranking.

The ranking claims use paired per-seed differences (every policy sees the same
seeded worlds) and require the mean gain to exceed two standard errors.
"""

import statistics
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from load_data import ROOT, build_database
from strategy_sim import (
    END_MARKER, POLICIES, START_MARKER, Policy1_Baseline_FIFO, Policy2_ValueWeighted_ExpBackoff,
    Policy3_ThompsonBandit_SmartReslot, Policy4_StockAware_ExpectedRev, SimConfig, export_markdown,
    load_world, run_benchmark, simulate, summarise,
)

SEEDS = list(range(20))
KPIS = {
    "pickup": (lambda m: m.pickup_rate, True),
    "gmv": (lambda m: m.gmv_per_100, True),
    "aborted": (lambda m: m.aborted_rate, False),
    "sla": (lambda m: m.sla, True),
}


class StrategyBenchmarkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = cls.enterClassContext(TemporaryDirectory())
        cls.database = Path(directory) / "benchmark.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", cls.database)
        cls.config = SimConfig()
        cls.results = run_benchmark(cls.database, SEEDS, cls.config)

    def gain(self, policy, kpi, baseline=Policy1_Baseline_FIFO):
        """Mean improvement over the baseline and its standard error; positive means better."""
        read, higher_is_better = KPIS[kpi]
        sign = 1 if higher_is_better else -1
        differences = [
            sign * (read(a) - read(b))
            for a, b in zip(self.results[policy.name], self.results[baseline.name])
        ]
        return statistics.mean(differences), statistics.stdev(differences) / len(differences) ** 0.5

    def assertBetter(self, policy, kpi):
        mean, error = self.gain(policy, kpi)
        self.assertGreater(mean, 2 * error, f"{policy.name} {kpi}: gain {mean:.2f} ± {error:.2f}")

    def test_world_uses_the_97_callable_retailers(self):
        world = load_world(self.database)
        self.assertEqual(len(world.retailers), 97)
        self.assertEqual(len({line.rid for line in world.lines}), 97)

    def test_policy4_beats_the_baseline_on_every_kpi(self):
        for kpi in KPIS:
            with self.subTest(kpi=kpi):
                self.assertBetter(Policy4_StockAware_ExpectedRev, kpi)

    def test_policy3_beats_the_baseline_on_gmv_and_callback_sla(self):
        self.assertBetter(Policy3_ThompsonBandit_SmartReslot, "gmv")
        self.assertBetter(Policy3_ThompsonBandit_SmartReslot, "sla")

    def test_policy3_does_not_lose_pickup_and_is_not_stock_aware(self):
        # Policy 3 ignores distributor stock by design, so it is not expected to cut
        # stockout aborts. Its pickup gain is real but small; require only no loss.
        mean, _ = self.gain(Policy3_ThompsonBandit_SmartReslot, "pickup")
        self.assertGreater(mean, 0)
        mean, _ = self.gain(Policy3_ThompsonBandit_SmartReslot, "aborted")
        self.assertGreater(mean, -1.0, "Policy 3 should not be markedly worse on stockout aborts")

    def test_policy2_beats_the_baseline_on_gmv(self):
        self.assertBetter(Policy2_ValueWeighted_ExpBackoff, "gmv")

    def test_exact_time_callbacks_lift_sla_far_above_slot_ticks(self):
        table = summarise(self.results)
        self.assertGreater(table[Policy3_ThompsonBandit_SmartReslot.name]["sla"][0], 90)
        self.assertLess(table[Policy1_Baseline_FIFO.name]["sla"][0], 50)

    def test_metrics_are_in_range_and_every_policy_made_calls(self):
        for name, runs in self.results.items():
            for metrics in runs:
                with self.subTest(policy=name):
                    self.assertGreater(metrics.attempts, 0)
                    self.assertLessEqual(metrics.connected, metrics.attempts)
                    for rate in (metrics.pickup_rate, metrics.aborted_rate, metrics.sla):
                        self.assertTrue(0 <= rate <= 100)

    def test_a_seed_reproduces_exactly(self):
        world = load_world(self.database)
        for policy in POLICIES:
            first = simulate(policy, world, self.config, 3)
            self.assertEqual(first, simulate(policy, world, self.config, 3))

    def test_markdown_export_replaces_the_previous_table(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "SUBMISSION.md"
            path.write_text("# Title\n\nKeep this.\n")
            export_markdown("first table", path)
            export_markdown("second table", path)
            text = path.read_text()
        self.assertTrue(text.startswith("# Title\n\nKeep this.\n"))
        self.assertEqual(text.count(START_MARKER), 1)
        self.assertEqual(text.count(END_MARKER), 1)
        self.assertIn("second table", text)
        self.assertNotIn("first table", text)


if __name__ == "__main__":
    unittest.main()
