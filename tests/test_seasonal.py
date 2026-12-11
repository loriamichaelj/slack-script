import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import yaml
from helpers import NOW, make_spec

from anomaly_alerts import config, pipeline
from anomaly_alerts.models import Point

HOUR = 12  # 5-minute periods per hour


def weekly_series(today_value, busy_hour_value=100.0, quiet_value=10.0, weeks=4):
    """Hourly 5-minute points for `weeks` weeks plus today: busy at this hour on every earlier
    week, quiet otherwise; the newest hour has today_value."""
    period = timedelta(minutes=5)
    start = NOW - timedelta(days=7 * weeks) - timedelta(hours=1)
    points, t = [], start
    while t + period <= NOW:
        same_time = any(
            abs(t - (NOW - timedelta(days=7 * k) - period * 2)) <= timedelta(minutes=30)
            for k in range(1, weeks + 1)
        )
        value = busy_hour_value if same_time else quiet_value
        if t >= NOW - timedelta(minutes=15):
            value = today_value
        points.append(Point(t, value + (hash(t) % 5) * 0.1))
        t += period
    return points


def spec(**overrides):
    fields = {
        "baseline": "seasonal",
        "seasons": 4,
        "lookback_seconds": 29 * 86400,
        "detector": "mad",
        "min_points": 30,
    }
    fields.update(overrides)
    return make_spec(**fields)


class SeasonalTests(unittest.TestCase):
    def detect(self, points, s):
        start = points[0].ts
        return pipeline._detect(s, None, points, start, NOW)

    def test_a_weekly_peak_is_normal_with_a_seasonal_baseline(self):
        points = weekly_series(today_value=100.0)
        self.assertIsNone(self.detect(points, spec()))
        # the rolling baseline (mostly quiet hours) calls the same peak an anomaly
        self.assertIsNotNone(self.detect(points, spec(baseline="rolling")))

    def test_missing_the_weekly_peak_is_an_anomaly(self):
        found = self.detect(weekly_series(today_value=10.0), spec())
        self.assertIsNotNone(found)
        self.assertEqual(found.direction, "drop")

    def test_the_baseline_is_the_same_time_in_earlier_weeks(self):
        points = weekly_series(today_value=50.0)
        values = pipeline.seasonal_baseline(points, spec())
        self.assertEqual(len(values), 4 * (2 * pipeline.SEASON_SLACK + 1))
        self.assertGreater(sum(values) / len(values), 50)


class SeasonalConfigTests(unittest.TestCase):
    def load(self, **metric):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            base = {"name": "a", "provider": "aws", "region": "r", "namespace": "n", "metric": "m"}
            path.write_text(yaml.safe_dump({"metrics": [{**base, **metric}]}))
            return config.load(path)

    def test_parses(self):
        m = self.load(baseline="seasonal", seasons=2, lookback="15d").metrics[0]
        self.assertEqual((m.baseline, m.seasons), ("seasonal", 2))

    def test_needs_enough_lookback_and_a_baseline_detector(self):
        for bad in (
            {"baseline": "seasonal", "lookback": "7d"},
            {
                "baseline": "seasonal",
                "lookback": "29d",
                "detector": "threshold",
                "threshold": 1,
                "direction": "spike",
            },
            {"baseline": "weekly"},
        ):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(**bad)
