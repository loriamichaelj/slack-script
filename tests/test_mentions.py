import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import yaml
from helpers import BASE, NOW, make_series, make_spec
from test_pipeline_e2e import SPIKE_72, FakeProvider, FakeThreads

from anomaly_alerts import config, pipeline
from anomaly_alerts.config import Config, SlackConfig
from anomaly_alerts.providers import ProviderPool
from anomaly_alerts.state import StateStore

WARN_72 = (BASE + [12] * 12)[:69] + [18, 18, 18]  # a smaller step: warning, not critical


class MentionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "s.json"
        self.posted, self.threads = [], FakeThreads()

    def run_at(self, minutes, values, threads=True, mention="<!here>"):
        state = StateStore(self.state, 3600)
        state.load()
        cfg = Config(
            SlackConfig("X", 3600, 10, critical_mention=mention), self.state, None, [make_spec()]
        )
        return pipeline.run(
            cfg,
            ProviderPool({"aws": FakeProvider({"cpu": make_series(values)})}),
            [],
            state,
            self.posted.append,
            NOW + timedelta(minutes=minutes),
            threads=self.threads if threads else None,
        )

    def test_a_new_critical_alert_mentions_under_its_header(self):
        self.run_at(0, SPIKE_72)
        payload = self.threads.opened[0]
        self.assertTrue(payload["text"].startswith("<!here> "))
        self.assertEqual(payload["blocks"][1]["text"]["text"], "<!here> Critical alert")

    def test_a_reminder_of_an_open_critical_does_not_mention_again(self):
        self.run_at(0, SPIKE_72)
        self.run_at(61, SPIKE_72)
        self.assertEqual(self.threads.mentions, [None])

    def test_an_escalation_mentions_in_the_broadcast_reply(self):
        self.run_at(0, WARN_72)
        self.assertNotIn("<!here>", str(self.threads.opened[0]))
        self.run_at(5, SPIKE_72)
        self.assertEqual(self.threads.mentions, ["<!here>"])

    def test_warnings_and_unset_mentions_stay_quiet(self):
        self.run_at(0, WARN_72, threads=False)
        self.run_at(0, SPIKE_72, threads=False, mention=None)
        self.assertNotIn("<!here>", str(self.posted))

    def test_webhook_alerts_mention_too(self):
        self.run_at(0, SPIKE_72, threads=False)
        self.assertTrue(self.posted[0]["text"].startswith("<!here> "))


class MentionConfigTests(unittest.TestCase):
    def load(self, mention):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            metric = {
                "name": "a",
                "provider": "aws",
                "region": "r",
                "namespace": "n",
                "metric": "m",
            }
            path.write_text(
                yaml.safe_dump({"slack": {"critical_mention": mention}, "metrics": [metric]})
            )
            return config.load(path)

    def test_valid_mentions(self):
        for good in ("<!here>", "<!channel>", "<@U0CKD5C9HBL>", "<!subteam^S0123>"):
            self.assertEqual(self.load(good).slack.critical_mention, good)

    def test_invalid_mentions(self):
        for bad in ("@here", "here", "<@mike>"):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)
