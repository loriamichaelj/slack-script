import tempfile
import unittest
from pathlib import Path

import yaml
from helpers import NOW
from test_audit_events import FakeAudit, audit_spec, event

from anomaly_alerts import config, pipeline
from anomaly_alerts.config import Config, ExpectedActor, SlackConfig
from anomaly_alerts.providers import ProviderPool
from anomaly_alerts.state import StateStore

CI = (
    ExpectedActor("seed-admin@*", "Terraform (SEED)"),
    ExpectedActor("assumed-role/dev-deployer/*", "Terraform (DEV)"),
)


class ExpectedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "s.json"
        self.posted = []

    def run_once(self, events, actors=CI):
        state = StateStore(self.state, 3600)
        state.load()
        cfg = Config(
            SlackConfig("X", 3600, 10), self.state, None, [audit_spec()], expected_actors=actors
        )
        pipeline.run(
            cfg, ProviderPool({"aws": FakeAudit(events)}), [], state, self.posted.append, NOW
        )
        return self.posted[0]

    def test_all_known_actors_label_the_alert_expected(self):
        payload = self.run_once([event(57), event(58, "ASSUMED-ROLE/dev-deployer/GitHubActions")])
        self.assertTrue(payload["text"].startswith("[EXPECTED]"))
        self.assertIn(":information_source: EXPECTED", payload["blocks"][0]["text"]["text"])
        self.assertIn("Expected change, by Terraform (SEED), Terraform (DEV)", str(payload))
        self.assertEqual(payload["attachments"][0]["color"], "#8c959f")

    def test_one_unknown_actor_keeps_a_normal_alert(self):
        payload = self.run_once([event(57), event(58, "someone@else.com")])
        self.assertNotIn("EXPECTED", str(payload))

    def test_no_events_or_no_actors_keep_a_normal_alert(self):
        self.assertNotIn("EXPECTED", str(self.run_once([])))
        self.posted.clear()
        self.state.unlink(missing_ok=True)
        self.assertNotIn("EXPECTED", str(self.run_once([event(57)], actors=())))

    def test_more_events_than_shown_keep_a_normal_alert(self):
        events = [event(59 - i) for i in range(pipeline.EVENTS_SHOWN + 1)]
        self.assertNotIn("EXPECTED", str(self.run_once(events)))


class ExpectedConfigTests(unittest.TestCase):
    def load(self, audit):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            metric = {
                "name": "a",
                "provider": "aws",
                "region": "r",
                "namespace": "n",
                "metric": "m",
            }
            path.write_text(yaml.safe_dump({"metrics": [metric], "audit": audit}))
            return config.load(path)

    def test_parses(self):
        cfg = self.load({"expected_actors": [{"match": "seed-admin@*", "label": "Terraform"}]})
        self.assertEqual(cfg.expected_actors, (ExpectedActor("seed-admin@*", "Terraform"),))

    def test_rejects_bad_entries(self):
        for bad in (
            {"expected_actors": [{"match": "*", "label": "all"}]},
            {"expected_actors": [{"match": "x"}]},
            {"other": []},
        ):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)
