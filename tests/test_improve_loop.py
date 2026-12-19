"""Regression gates for multi-budget improvement runs (no KiCad required)."""
import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "improve_loop", Path(__file__).resolve().parents[1] / "scripts/improve-loop.py")
loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loop)


def metrics(opens, drc=None, rules=None):
    drc = drc or [0] * len(opens)
    rules = rules or [0] * len(opens)
    runs = [dict(unconnected_after=o, drc_errors=d, rule_errors=r,
                 escape_side_agreement="0 of 0", vias=0, length_mm=0,
                 route_seconds=1) for o, d, r in zip(opens, drc, rules)]
    runs[0]["_runs"] = runs[1:]
    return runs[0]


class AcceptanceTests(unittest.TestCase):
    def test_secondary_drc_cannot_be_paid_for_by_better_connectivity(self):
        baseline = metrics([21, 20, 20])
        for errors in ([0, 1, 0], [0, 0, 1], [1, 0, 0]):
            candidate = metrics([15, 15, 15], drc=errors)
            self.assertLess(loop.penalty(candidate, 1), loop.penalty(baseline, 1))
            self.assertTrue(loop.hard_regressions(candidate, baseline))

    def test_rule_tolerance_applies_to_each_budget(self):
        baseline = metrics([21, 20, 20], rules=[2, 4, 6])
        self.assertFalse(loop.hard_regressions(
            metrics([15, 15, 15], rules=[4, 6, 8]), baseline))
        for rules in ([5, 4, 6], [2, 7, 6], [2, 4, 9]):
            self.assertTrue(loop.hard_regressions(
                metrics([15, 15, 15], rules=rules), baseline))

    def test_connectivity_still_uses_mean(self):
        baseline = metrics([21, 20, 20])
        self.assertFalse(loop.hard_regressions(metrics([22, 18, 18]), baseline))
        self.assertTrue(loop.hard_regressions(metrics([21, 21, 20]), baseline))

    def test_compare_each_budget_to_its_own_baseline(self):
        baseline = metrics([21, 20, 20], drc=[0, 2, 3])
        self.assertFalse(loop.hard_regressions(
            metrics([15, 15, 15], drc=[0, 1, 2]), baseline))
        self.assertTrue(loop.hard_regressions(
            metrics([15, 15, 15], drc=[0, 3, 0]), baseline))

    def test_single_run_and_missing_budget(self):
        self.assertFalse(loop.hard_regressions(metrics([15]), metrics([21])))
        self.assertTrue(loop.hard_regressions(metrics([15], drc=[1]), metrics([21])))
        self.assertTrue(loop.hard_regressions(metrics([15]), metrics([21, 20])))

    def test_report_exposes_errors_for_all_budgets(self):
        summary = loop.figures(metrics([21, 20, 20], drc=[0, 1, 0], rules=[0, 0, 3]))
        self.assertEqual(summary["drc_errors_per_rate"], [0, 1, 0])
        self.assertEqual(summary["rule_errors_per_rate"], [0, 0, 3])


if __name__ == "__main__":
    unittest.main()
