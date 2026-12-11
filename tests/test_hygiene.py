import io
import json
import tempfile
import unittest
from pathlib import Path

import yaml
from helpers import NOW, make_spec

from anomaly_alerts import config, routine
from anomaly_alerts.config import Config, HygieneConfig, SlackConfig
from anomaly_alerts.hygiene import INFO, WARNING, Finding, HygienePool, domains
from anomaly_alerts.hygiene.gcp import GcpHygiene


class FakeBigQuery:
    def __init__(self, rows):
        self.rows, self.sql = rows, None

    def query(self, sql, job_config):
        self.sql = sql
        return self

    def result(self):
        return self.rows


def row(project, service, gross, net):
    return {"project": project, "service": service, "gross": gross, "net": net}


class GcpHygieneTests(unittest.TestCase):
    def check(self, rows, **settings):
        fake = FakeBigQuery(rows)
        projects = []
        checker = GcpHygiene(
            client_factory=lambda p: projects.append(p) or fake, job_config=lambda days: None
        )
        found = checker.check(
            {"billing_table": "bill.ds.export", "job_project": "jobs", **settings}, 30, 0.05
        )
        self.assertEqual(projects, ["jobs"])
        self.assertIn("`bill.ds.export`", fake.sql)
        return found

    def test_a_project_with_only_idle_charges_is_flagged(self):
        found = self.check(
            [
                row("skills", "Cloud Key Management Service (KMS)", 0.10, 0.0),
                row("skills", "Cloud Storage", 0.02, 0.0),
            ]
        )
        self.assertEqual(
            [(f.check, f.subject, f.severity) for f in found], [("idle project", "skills", WARNING)]
        )
        self.assertIn("$0.12", found[0].detail)

    def test_running_spend_covered_by_credits_is_noted(self):
        found = self.check(
            [row("app", "Cloud Run", 1.00, 0.0), row("app", "Cloud Storage", 0.10, 0.0)]
        )
        self.assertEqual([(f.check, f.severity) for f in found], [("credit-covered spend", INFO)])

    def test_paid_running_projects_tiny_ones_and_ignored_ones_are_quiet(self):
        found = self.check(
            [
                row("app", "Cloud Run", 5.0, 5.0),
                row("tiny", "Cloud DNS", 0.01, 0.01),
                row("dns", "Cloud DNS", 0.30, 0.30),
            ],
            ignore_projects=["dns"],
        )
        self.assertEqual(found, [])


ORG = "/618554946741/943512507903/"


def billed(project, number, ancestry=ORG):
    return {**row(project, "Cloud Run", 0.0, 0.0), "number": number, "ancestry": ancestry}


class UnmonitoredProjectTests(unittest.TestCase):
    def check(self, rows, scope=None, error=None, **settings):
        asked = []

        def reader(project):
            asked.append(project)
            if error:
                raise error
            return scope or set()

        checker = GcpHygiene(
            client_factory=lambda p: FakeBigQuery(rows),
            job_config=lambda days: None,
            scope_reader=reader,
        )
        found = checker.check({"billing_table": "bill.ds.export", **settings}, 30, 0.05)
        return [f for f in found if f.check == "unmonitored project"], asked

    def test_org_projects_outside_the_scope_are_flagged(self):
        found, asked = self.check(
            [
                billed("scoper", "1"),
                billed("watched", "2"),
                billed("new-project", "3"),
                billed("outside-org", "4", ancestry="/999/"),
                billed("skipped", "5"),
            ],
            scope={"1", "2"},
            scope_project="scoper",
            org_id="618554946741",
            ignore_projects=["skipped"],
        )
        self.assertEqual(asked, ["scoper"])
        self.assertEqual([(f.subject, f.severity) for f in found], [("new-project", WARNING)])
        self.assertIn("not in the metrics scope of scoper", found[0].detail)

    def test_off_without_scope_settings(self):
        found, asked = self.check([billed("new-project", "3")])
        self.assertEqual((found, asked), ([], []))

    def test_a_scope_read_failure_is_one_finding_and_the_rest_still_run(self):
        checker_rows = [billed("new-project", "3"), row("idle", "Cloud DNS", 0.30, 0.30)]
        rows = FakeBigQuery(checker_rows)
        checker = GcpHygiene(
            client_factory=lambda p: rows,
            job_config=lambda days: None,
            scope_reader=lambda p: (_ for _ in ()).throw(PermissionError("denied")),
        )
        found = checker.check(
            {"billing_table": "b.d.t", "scope_project": "scoper", "org_id": "618554946741"},
            30,
            0.05,
        )
        self.assertEqual(
            [(f.check, f.severity) for f in found],
            [("unmonitored project", INFO), ("idle project", WARNING)],
        )
        self.assertIn("PermissionError", found[0].detail)
        self.assertNotIn("denied", found[0].detail)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def rdap(date, asked=None):
    def opener(request, timeout):
        if asked is not None:
            asked.append(request.full_url)
        if request.full_url.endswith("dns.json"):
            return FakeResponse(
                json.dumps(
                    {
                        "services": [
                            [["net"], ["https://n.example/"]],
                            [["com"], ["http://x/", "https://rdap.example/com/v1/"]],
                        ]
                    }
                ).encode()
            )
        return FakeResponse(
            json.dumps(
                {
                    "events": [
                        {"eventAction": "registration", "eventDate": "2020-01-01T00:00:00Z"},
                        {"eventAction": "expiration", "eventDate": date},
                    ]
                }
            ).encode()
        )

    return opener


class DomainTests(unittest.TestCase):
    def test_close_expiry_warns(self):
        found = domains.check(["example.com"], 30, NOW, opener=rdap("2026-11-20T00:00:00Z"))
        self.assertEqual((found[0].check, found[0].severity), ("domain expiry", WARNING))
        self.assertIn("22 days", found[0].detail)

    def test_asks_the_registry_named_in_the_bootstrap(self):
        asked = []
        domains.check(["example.com"], 30, NOW, opener=rdap("2027-10-08T00:36:52Z", asked))
        self.assertEqual(
            asked,
            [
                "https://data.iana.org/rdap/dns.json",
                "https://rdap.example/com/v1/domain/example.com",
            ],
        )

    def test_far_expiry_is_quiet(self):
        self.assertEqual(
            domains.check(["example.com"], 30, NOW, opener=rdap("2027-10-08T00:36:52Z")), []
        )

    def test_bad_names_are_refused(self):
        with self.assertRaises(ValueError):
            domains.expiry("not a domain/../x", opener=rdap("2027-01-01T00:00:00Z"))


class FakeChecker:
    def __init__(self, findings=None, error=None):
        self.findings, self.error = findings or [], error

    def check(self, settings, days, min_amount):
        if self.error:
            raise self.error
        return self.findings


class RoutineHygieneTests(unittest.TestCase):
    def run_report(self, checkers, clouds, domains_=()):
        cfg = Config(
            SlackConfig("X", 3600, 10),
            Path("s.json"),
            None,
            [make_spec()],
            hygiene=HygieneConfig(clouds=clouds, domains=domains_),
        )
        posted = []
        result = routine.run("hygiene", cfg, HygienePool(checkers), posted.append, NOW)
        return result, json.dumps(posted[0])

    def test_findings_are_listed_warnings_first(self):
        result, text = self.run_report(
            {
                "gcp": FakeChecker(
                    [
                        Finding("gcp", "credit-covered spend", "app", "x", INFO),
                        Finding("gcp", "idle project", "skills", "y", WARNING),
                    ]
                )
            },
            {"gcp": {"billing_table": "a.b.c"}},
        )
        self.assertEqual(result.anomalies, 2)
        self.assertIn("Hygiene report: 1 TO REVIEW", text)
        self.assertLess(text.index("idle project"), text.index("credit-covered spend"))

    def test_a_failed_cloud_is_named_and_the_rest_still_reported(self):
        result, text = self.run_report(
            {"gcp": FakeChecker(error=RuntimeError("403")), "aws": FakeChecker()},
            {"gcp": {"billing_table": "a.b.c"}, "aws": {}},
        )
        self.assertEqual((result.fetch_errors, result.ok), (1, True))
        self.assertIn("could not check: GCP", text)
        self.assertNotIn("403", text)

    def test_nothing_found(self):
        _, text = self.run_report({"aws": FakeChecker()}, {"aws": {}})
        self.assertIn("Nothing to clean up", text)


class HygieneConfigTests(unittest.TestCase):
    def load(self, hygiene):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.yaml"
            metric = {
                "name": "a",
                "provider": "aws",
                "region": "r",
                "namespace": "n",
                "metric": "m",
            }
            path.write_text(yaml.safe_dump({"metrics": [metric], "hygiene": hygiene}))
            return config.load(path)

    def test_parses(self):
        cfg = self.load(
            {
                "gcp": {"billing_table": "a.b.c", "ignore_projects": ["dns"]},
                "domains": ["Example.com"],
            }
        )
        self.assertEqual(cfg.hygiene.clouds["gcp"]["ignore_projects"], ["dns"])
        self.assertEqual(cfg.hygiene.domains, ("example.com",))
        cfg = self.load(
            {"gcp": {"billing_table": "a.b.c", "scope_project": "p", "org_id": "618554946741"}}
        )
        self.assertEqual(cfg.hygiene.clouds["gcp"]["org_id"], "618554946741")

    def test_rejects(self):
        for bad in (
            {},
            {"gcp": {}},
            {"gcp": {"billing_table": "bad"}},
            {"gcp": {"billing_table": "a.b.c", "scope_project": "p"}},
            {"gcp": {"billing_table": "a.b.c", "org_id": "1"}},
            {"oracle": {}},
            {"domains": "x.com"},
        ):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                self.load(bad)
