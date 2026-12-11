import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from helpers import NOW, make_spec

from anomaly_alerts import routine
from anomaly_alerts.config import Config, CostConfig, SlackConfig
from anomaly_alerts.cost import CostProviderPool
from anomaly_alerts.cost.report import CostSettings
from anomaly_alerts.models import CostData, CostSpec, DailyCost
from anomaly_alerts.state import StateStore


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "s.json"

    def test_records_sends_and_incidents_and_keeps_about_a_week(self):
        state = StateStore(self.path, 3600)
        old = NOW - timedelta(days=9)
        state.record("fp", "warning", old, "cpu")
        state.record("fp", "warning", NOW - timedelta(days=2), "cpu")
        state.record(
            "fp", "warning", NOW - timedelta(days=2), "cpu"
        )  # the same send twice counts once
        state.open_thread("fp", "ts1", {}, NOW - timedelta(days=2))
        state.close_thread("fp", None, NOW - timedelta(days=1))
        state.record("fp", "critical", NOW, "cpu")
        history = state.history(NOW - timedelta(days=7))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["name"], "cpu")
        self.assertEqual(len(history[0]["sent"]), 2)  # the 9-day-old one dropped
        self.assertEqual(
            history[0]["incidents"], [(NOW - timedelta(days=2), NOW - timedelta(days=1))]
        )


class FakeCost:
    def fetch(self, spec, start, end):
        rows = [
            DailyCost(start + timedelta(days=i), "Run", 1.0 if i < 7 else 2.0)
            for i in range((end - start).days)
        ]
        return CostData("gcp", "acct", "USD", rows)


class WeeklyReportTests(unittest.TestCase):
    def test_summary_of_alerts_and_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "s.json"
            state = StateStore(path, 3600)
            for d in (1, 2, 3):
                state.record("a", "warning", NOW - timedelta(days=d), "audit-iam-changes [org]")
            state.record("b", "critical", NOW - timedelta(days=1), "site-up")
            state.open_thread("b", "t", {}, NOW - timedelta(days=1))
            state.save(NOW)
            cost = CostConfig(
                CostSettings(lag_days=1),
                [CostSpec("gcp-billing", "gcp", {"billing_table": "a.b.c"})],
            )
            cfg = Config(SlackConfig("X", 3600, 10), path, None, [make_spec()], cost=cost)
            posted = []
            result = routine.run(
                "weekly", cfg, CostProviderPool({"gcp": FakeCost()}), posted.append, NOW
            )
        text = json.dumps(posted[0], ensure_ascii=False)
        self.assertEqual(result.anomalies, 4)
        self.assertIn("Weekly summary: OK", text)
        self.assertIn("*Alerts sent*\\n4", text)
        self.assertIn("*Still open*\\n1", text)
        self.assertIn("`audit-iam-changes [org]` × 3", text)
        self.assertIn("14.00 USD this week, 7.00 USD the week before (+100%)", text)
