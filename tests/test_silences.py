import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from helpers import NOW, make_series, make_spec
from test_pipeline_e2e import SPIKE_72, FakeProvider, FakeThreads

from anomaly_alerts import config, pipeline
from anomaly_alerts.config import Config, Silence, SlackConfig
from anomaly_alerts.providers import ProviderPool
from anomaly_alerts.slack import blocks
from anomaly_alerts.state import StateStore

LATER = NOW + timedelta(hours=2)


class SilenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "s.json"
        self.posted = []

    def run_at(self, minutes, silences, values=SPIKE_72, threads=None):
        state = StateStore(self.state, 3600)
        state.load()
        cfg = Config(SlackConfig("X", 3600, 10), self.state, None, [make_spec()], silences=silences)
        return pipeline.run(
            cfg,
            ProviderPool({"aws": FakeProvider({"cpu": make_series(values)})}),
            [],
            state,
            self.posted.append,
            NOW + timedelta(minutes=minutes),
            threads=threads,
        )

    def test_a_matching_silence_holds_the_alert(self):
        result = self.run_at(0, (Silence("CP*", LATER, "maintenance"),))
        self.assertEqual((result.anomalies, result.silenced, result.posted), (1, 1, 0))
        self.assertEqual(self.posted, [])

    def test_an_expired_or_other_silence_does_not(self):
        result = self.run_at(
            0, (Silence("cpu", NOW - timedelta(minutes=1), "over"), Silence("disk*", LATER, "x"))
        )
        self.assertEqual((result.silenced, result.posted), (0, 1))

    def test_an_open_thread_stays_open_while_silenced(self):
        threads = FakeThreads()
        self.run_at(0, (), threads=threads)
        for minutes in (5, 10, 15):
            self.run_at(minutes, (Silence("cpu", LATER, "x"),), threads=threads)
        self.assertEqual([c[0] for c in threads.calls], ["open"])  # never resolved, never repeated


class SilenceConfigTests(unittest.TestCase):
    def load(self, silences):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            metric = {
                "name": "a",
                "provider": "aws",
                "region": "r",
                "namespace": "n",
                "metric": "m",
            }
            path.write_text(yaml.safe_dump({"metrics": [metric], "silences": silences}))
            return config.load(path)

    def test_parses_strings_and_yaml_times(self):
        cfg = self.load(
            [
                {"match": "audit-*", "until": "2026-12-01T09:00:00Z", "reason": "migration"},
                {"match": "x", "until": datetime(2026, 12, 2, tzinfo=UTC), "reason": "y"},
            ]
        )
        self.assertEqual(
            cfg.silences[0], Silence("audit-*", datetime(2026, 12, 1, 9, tzinfo=UTC), "migration")
        )
        self.assertEqual(cfg.silences[1].until, datetime(2026, 12, 2, tzinfo=UTC))

    def test_rejects_open_ended_or_zoneless(self):
        for bad in (
            [{"match": "a", "reason": "r"}],
            [{"match": "a", "until": "2026-12-01T09:00:00", "reason": "r"}],
            [{"match": "a", "until": "soon", "reason": "r"}],
            [{"match": "a", "until": "2026-12-01T09:00:00Z"}],
        ):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)


class HeartbeatSilenceTests(unittest.TestCase):
    def test_lists_active_silences(self):
        report = blocks.build_heartbeat_report(
            NOW,
            checked=1,
            total=1,
            flagged=[],
            failed=[],
            silences=[("audit-*", LATER, "migration")],
        )
        self.assertIn("*Silenced*", str(report.body))
        self.assertIn("`audit-*` until", str(report.body))
        self.assertIn("migration", str(report.body))
