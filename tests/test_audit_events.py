import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from anomaly_alerts import config, pipeline
from anomaly_alerts.config import Config, SlackConfig
from anomaly_alerts.models import AuditEvent
from anomaly_alerts.providers import ProviderPool
from anomaly_alerts.providers.gcp import GcpProvider
from anomaly_alerts.slack import blocks
from anomaly_alerts.state import StateStore
from helpers import NOW, make_series, make_spec

# One audit event in the newest period: a fixed limit of 0 breached.
AUDIT = [0] * 11 + [1]


def audit_spec(**overrides):
    fields = dict(
        name="audit-iam-changes", provider="aws", detector="threshold", threshold=0, direction="spike",
        min_points=0, sustained_points=1, lookback_seconds=3600, events=True,
    )
    fields.update(overrides)
    return make_spec(**fields)


class FakeAudit:
    def __init__(self, events=None, error=None):
        self.events_found, self.error, self.calls = events or [], error, []

    def fetch(self, spec, start, end):
        return make_series(AUDIT)

    def events(self, spec, series, start, end, limit):
        self.calls.append((spec.name, start, end, limit))
        if self.error:
            raise self.error
        return self.events_found


def event(minute, actor="seed-admin@p.iam.gserviceaccount.com"):
    return AuditEvent(datetime(2026, 10, 28, 11, minute, tzinfo=UTC), actor, "SetIamPolicy", "projects/p")


class PipelineEventTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "s.json"
        self.posted = []

    def run_once(self, provider, spec):
        state = StateStore(self.state, 3600)
        state.load()
        cfg = Config(SlackConfig("X", 3600, 10), self.state, None, [spec])
        return pipeline.run(cfg, ProviderPool({"aws": provider}), [], state, self.posted.append, NOW)

    def text(self):
        return str(self.posted[0])

    def test_an_audit_alert_lists_who_did_what(self):
        provider = FakeAudit([event(57), event(56, "mike@example.com")])
        result = self.run_once(provider, audit_spec())
        self.assertEqual(result.posted, 1)
        self.assertIn("What happened", self.text())
        self.assertIn("seed-admin@p.iam.gserviceaccount.com", self.text())
        self.assertIn("mike@example.com", self.text())
        name, start, end, limit = provider.calls[0]
        self.assertEqual((end - start, limit), (timedelta(minutes=5), pipeline.EVENTS_SHOWN))

    def test_more_than_shown_says_so(self):
        provider = FakeAudit([event(59 - i) for i in range(pipeline.EVENTS_SHOWN + 1)])
        self.run_once(provider, audit_spec())
        self.assertIn("and more in the logs", self.text())
        self.assertEqual(self.text().count("SetIamPolicy"), pipeline.EVENTS_SHOWN)

    def test_no_entries_yet_is_said(self):
        self.run_once(FakeAudit([]), audit_spec())
        self.assertIn("No matching log entries found yet", self.text())

    def test_a_failed_lookup_still_alerts(self):
        result = self.run_once(FakeAudit(error=RuntimeError("403")), audit_spec())
        self.assertEqual((result.posted, result.post_errors), (1, 0))
        self.assertNotIn("What happened", self.text())

    def test_metrics_without_events_are_not_looked_up(self):
        provider = FakeAudit([event(57)])
        self.run_once(provider, audit_spec(events=False))
        self.assertEqual(provider.calls, [])
        self.assertNotIn("What happened", self.text())


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeSession:
    def __init__(self, metric, entries):
        self.metric, self.entries, self.gets, self.posts = metric, entries, [], []

    def get(self, url, timeout):
        self.gets.append(url)
        return FakeResponse(self.metric)

    def post(self, url, json, timeout):
        self.posts.append((url, json))
        return FakeResponse({"entries": self.entries})


class GcpEventTests(unittest.TestCase):
    def spec(self, **selector):
        base = {"project": "scope-proj", "metric_type": "logging.googleapis.com/user/audit-iam-changes",
                "group_by": ["metric.labels.source"]}
        base.update(selector)
        return make_spec(provider="gcp", selector=base, events=True)

    def test_reads_the_metric_then_lists_its_entries_in_the_bucket(self):
        session = FakeSession(
            {"filter": 'protoPayload.methodName="SetIamPolicy"',
             "bucketName": "projects/scope-proj/locations/global/buckets/org-logs"},
            [{"timestamp": "2026-10-28T11:57:03.5Z", "logName": "organizations/1/logs/x",
              "protoPayload": {"authenticationInfo": {"principalEmail": "a@b.com"},
                               "methodName": "SetIamPolicy", "resourceName": "organizations/1"}}],
        )
        series = make_series([1], provider="gcp", group="skills-mjl-27850")
        found = GcpProvider(client=object(), session=session).events(
            self.spec(), series, NOW - timedelta(minutes=30), NOW, 5)

        self.assertEqual(session.gets, ["https://logging.googleapis.com/v2/projects/scope-proj/metrics/audit-iam-changes"])
        url, body = session.posts[0]
        self.assertEqual(url, "https://logging.googleapis.com/v2/entries:list")
        self.assertEqual(body["resourceNames"], ["projects/scope-proj/locations/global/buckets/org-logs/views/_AllLogs"])
        self.assertEqual(body["pageSize"], 6)
        self.assertIn('(protoPayload.methodName="SetIamPolicy")', body["filter"])
        self.assertIn('timestamp>="2026-10-28T11:30:00Z"', body["filter"])
        self.assertIn('timestamp<"2026-10-28T12:00:00Z"', body["filter"])
        self.assertIn('logName=~"^(projects|folders|organizations)/skills-mjl-27850/"', body["filter"])
        self.assertEqual(found, [AuditEvent(datetime(2026, 10, 28, 11, 57, 3, 500000, tzinfo=UTC),
                                            "a@b.com", "SetIamPolicy", "organizations/1")])

    def test_a_metric_in_the_default_bucket_reads_the_project(self):
        session = FakeSession({"filter": "x"}, [])
        GcpProvider(client=object(), session=session).events(
            self.spec(group_by=None), make_series([1], provider="gcp"), NOW - timedelta(minutes=5), NOW, 5)
        self.assertEqual(session.posts[0][1]["resourceNames"], ["projects/scope-proj"])
        self.assertNotIn("logName", session.posts[0][1]["filter"])

    def test_an_odd_source_is_refused(self):
        session = FakeSession({"filter": "x"}, [])
        with self.assertRaises(ValueError):
            GcpProvider(client=object(), session=session).events(
                self.spec(), make_series([1], provider="gcp", group='x" OR true'), NOW, NOW, 5)

    def test_not_a_log_metric(self):
        with self.assertRaises(ValueError):
            GcpProvider(client=object(), session=object()).events(
                self.spec(metric_type="compute.googleapis.com/x"), make_series([1]), NOW, NOW, 5)


class ConfigEventTests(unittest.TestCase):
    def load(self, metric):
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            path.write_text(yaml.safe_dump({"metrics": [metric]}))
            return config.load(path)

    BASE = {"name": "a", "provider": "gcp", "project": "p", "metric_type": "logging.googleapis.com/user/a",
            "detector": "threshold", "threshold": 0, "direction": "spike", "sustained_points": 1}

    def test_events_on_a_log_metric(self):
        self.assertTrue(self.load({**self.BASE, "events": True}).metrics[0].events)
        self.assertFalse(self.load(self.BASE).metrics[0].events)

    def test_events_needs_a_log_metric(self):
        with self.assertRaises(config.ConfigError):
            self.load({**self.BASE, "metric_type": "run.googleapis.com/x", "events": True})

    def test_events_must_be_a_bool(self):
        with self.assertRaises(config.ConfigError):
            self.load({**self.BASE, "events": "yes"})


class BlocksEventTests(unittest.TestCase):
    def test_long_targets_keep_their_end(self):
        self.assertEqual(blocks._short("a" * 10, 5), "…aaaa")
