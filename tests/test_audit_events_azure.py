import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

from helpers import NOW, make_series, make_spec

from anomaly_alerts.providers.azure import AzureProvider


class FakeLogs:
    def __init__(self, rows, error=None):
        self.rows, self.error, self.calls = rows, error, []

    def _reply(self):
        cols = ["TimeGenerated", "actor_", "action_", "target_"]
        return NS(partial_error=self.error, tables=[NS(columns=cols, rows=self.rows)])

    def query_resource(self, resource, query, timespan):
        self.calls.append(("resource", resource, query, timespan))
        return self._reply()

    def query_workspace(self, workspace, query, timespan):
        self.calls.append(("workspace", workspace, query, timespan))
        return self._reply()


class AzureEventTests(unittest.TestCase):
    def spec(
        self,
        workspace="/subscriptions/s/resourceGroups/rg/providers/Microsoft.OperationalInsights/workspaces/w",
    ):
        return make_spec(
            provider="azure",
            events=True,
            selector={
                "workspace_id": workspace,
                "query": "AzureActivity | where OperationNameValue == 'x'",
            },
        )

    def test_reruns_the_query_keeping_who_what_and_where(self):
        t = datetime(2026, 10, 28, 11, 50, tzinfo=UTC)
        logs = FakeLogs(
            [
                [
                    t,
                    "mike@example.com",
                    "MICROSOFT.AUTHORIZATION/ROLEASSIGNMENTS/WRITE",
                    "/subscriptions/s/x",
                ]
            ]
        )
        found = AzureProvider(client=object(), logs_client=logs).events(
            self.spec(), make_series([1], provider="azure"), NOW - timedelta(minutes=30), NOW, 5
        )

        kind, _workspace, query, timespan = logs.calls[0]
        self.assertEqual(kind, "resource")
        self.assertTrue(
            query.startswith("AzureActivity | where OperationNameValue == 'x'\n| extend actor_")
        )
        self.assertIn('column_ifexists("Caller", "")', query)
        self.assertIn("| top 6 by TimeGenerated desc", query)
        self.assertEqual(timespan, (NOW - timedelta(minutes=30), NOW))
        self.assertEqual(
            (found[0].actor, found[0].action, found[0].target),
            (
                "mike@example.com",
                "MICROSOFT.AUTHORIZATION/ROLEASSIGNMENTS/WRITE",
                "/subscriptions/s/x",
            ),
        )

    def test_a_workspace_guid_uses_the_workspace_query_and_blanks_are_named(self):
        logs = FakeLogs([[datetime(2026, 10, 28, 11, 0), "", "", ""]])
        found = AzureProvider(client=object(), logs_client=logs).events(
            self.spec("1234-guid"), make_series([1], provider="azure"), NOW, NOW, 5
        )
        self.assertEqual(logs.calls[0][0], "workspace")
        self.assertEqual((found[0].actor, found[0].action, found[0].target), ("unknown", "?", ""))
        self.assertEqual(found[0].time.tzinfo, UTC)

    def test_a_query_error_is_raised(self):
        with self.assertRaises(RuntimeError):
            AzureProvider(client=object(), logs_client=FakeLogs([], error="bad")).events(
                self.spec(), make_series([1], provider="azure"), NOW, NOW, 5
            )

    def test_a_platform_metric_has_no_events(self):
        spec = make_spec(provider="azure", selector={"resource_id": "/x", "metric": "y"})
        with self.assertRaises(ValueError):
            AzureProvider(client=object(), logs_client=FakeLogs([])).events(
                spec, make_series([1]), NOW, NOW, 5
            )
