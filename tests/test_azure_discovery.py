import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import yaml
from helpers import NOW, make_spec

from anomaly_alerts import config
from anomaly_alerts.providers.azure import AzureProvider

SUB = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg"


class FakeMetrics:
    def __init__(self):
        self.asked = []

    def query_resource(self, resource_id, **kwargs):
        self.asked.append(resource_id)
        data = [NS(timestamp=NOW - timedelta(minutes=30), maximum=1.0)]
        return NS(metrics=[NS(unit="Count", timeseries=[NS(data=data)])])


class AzureDiscoveryTests(unittest.TestCase):
    def spec(self):
        return make_spec(
            provider="azure",
            selector={
                "resource_type": "Microsoft.App/jobs",
                "scope": SUB,
                "metric": "Executions",
                "aggregation": "maximum",
            },
        )

    def test_reads_every_resource_found(self):
        metrics, listed = FakeMetrics(), []
        lister = lambda t, s: (
            listed.append((t, s)) or [f"{SUB}/providers/Microsoft.App/jobs/{n}" for n in ("b", "a")]
        )
        series = AzureProvider(client=metrics, lister=lister).fetch(
            self.spec(), NOW - timedelta(hours=3), NOW
        )
        self.assertEqual(listed, [("Microsoft.App/jobs", SUB)])
        self.assertEqual([s.group for s in series], ["a", "b"])
        self.assertEqual(len(metrics.asked), 2)

    def test_nothing_found_is_one_empty_series(self):
        series = AzureProvider(client=FakeMetrics(), lister=lambda t, s: []).fetch(
            self.spec(), NOW, NOW
        )
        self.assertEqual((len(series), series[0].points), (1, []))


class AzureDiscoveryConfigTests(unittest.TestCase):
    def load(self, **selector):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            metric = {"name": "a", "provider": "azure", "metric": "Executions", **selector}
            path.write_text(yaml.safe_dump({"metrics": [metric]}))
            return config.load(path)

    def test_by_type_or_by_id(self):
        self.assertEqual(
            self.load(resource_type="Microsoft.App/jobs", scope=SUB).metrics[0].selector["scope"],
            SUB,
        )
        self.assertEqual(self.load(resource_id="/x").metrics[0].selector["resource_id"], "/x")

    def test_rejects_both_neither_or_odd_values(self):
        for bad in (
            {},
            {"resource_id": "/x", "resource_type": "Microsoft.App/jobs", "scope": SUB},
            {"resource_type": "Microsoft.App/jobs"},
            {"resource_type": "x' or 1==1", "scope": SUB},
            {"resource_type": "Microsoft.App/jobs", "scope": "/subscriptions/x'"},
        ):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(**bad)
