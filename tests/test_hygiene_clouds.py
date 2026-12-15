import io
import json
import unittest
import urllib.error
from datetime import timedelta
from email.message import Message

from helpers import NOW

from anomaly_alerts.hygiene import INFO, WARNING
from anomaly_alerts.hygiene import azure as azure_hygiene
from anomaly_alerts.hygiene.aws import AwsHygiene
from anomaly_alerts.hygiene.azure import AzureHygiene

OLD = NOW - timedelta(days=400)


class FakeIam:
    def __init__(self, roles, last_used):
        self.roles, self.last_used = roles, last_used

    def get_paginator(self, name):
        roles = self.roles

        class Pager:
            def paginate(self):
                return [{"Roles": roles}]

        return Pager()

    def get_role(self, RoleName):
        last = self.last_used.get(RoleName)
        return {"Role": {"RoleLastUsed": {"LastUsedDate": last} if last else {}}}


def role(name, created=OLD, path="/"):
    return {"RoleName": name, "CreateDate": created, "Path": path}


class AwsHygieneTests(unittest.TestCase):
    def test_flags_roles_unused_for_the_period(self):
        iam = FakeIam(
            [
                role("old-unused"),
                role("never"),
                role("busy"),
                role("new", created=NOW - timedelta(days=5)),
                role("AWSServiceRoleForX", path="/aws-service-role/x/"),
                role("sso", path="/aws-reserved/sso.amazonaws.com/"),
                role("skip-me"),
            ],
            {"old-unused": NOW - timedelta(days=200), "busy": NOW - timedelta(days=1)},
        )
        found = AwsHygiene(client_factory=lambda: iam, now=lambda: NOW).check(
            {"ignore_roles": ["skip-me"]}, 30, 0
        )
        self.assertEqual(
            [(f.subject, f.severity) for f in found], [("old-unused", WARNING), ("never", WARNING)]
        )
        self.assertIn("never used", found[1].detail)


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code, headers=None):
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError("https://x", code, "err", msg, io.BytesIO(b"{}"))


class AzureHygieneTests(unittest.TestCase):
    def test_empty_groups_and_orphans(self):
        sent = []

        def opener(request, timeout):
            body = json.loads(request.data)
            sent.append((request.get_header("Authorization"), body))
            if "ResourceContainers" in body["query"]:
                data = [{"name": "rg-empty"}, {"name": "rg-kept"}]
            else:
                data = [
                    {"name": "disk1", "type": "Microsoft.Compute/disks", "resourceGroup": "rg-a"},
                    {
                        "name": "ip1",
                        "type": "microsoft.network/publicipaddresses",
                        "resourceGroup": "rg-kept",
                    },
                ]
            return FakeResponse(json.dumps({"data": data}).encode())

        found = AzureHygiene(token=lambda: "tok", opener=opener).check(
            {
                "subscription_id": "/subscriptions/ac5afdaa-a721-46ee-8575-7ed2e682cb11",
                "ignore_resource_groups": ["RG-KEPT"],
            },
            30,
            0,
        )
        self.assertEqual(sent[0][0], "Bearer tok")
        self.assertEqual(sent[0][1]["subscriptions"], ["ac5afdaa-a721-46ee-8575-7ed2e682cb11"])
        self.assertEqual(
            [(f.check, f.subject, f.severity) for f in found],
            [
                ("empty resource group", "rg-empty", INFO),
                ("unattached disk", "rg-a/disk1", WARNING),
            ],
        )

    def query(self, outcomes):
        outcomes = list(outcomes)
        calls, waits = [], []

        def opener(request, timeout):
            calls.append(request)
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return FakeResponse(json.dumps({"data": outcome}).encode())

        hygiene = AzureHygiene(token=lambda: "tok", opener=opener, sleep=waits.append)
        return hygiene._query("sub", "Resources"), calls, waits

    def test_retries_throttling_for_as_long_as_resource_graph_says(self):
        throttled = http_error(429, {"x-ms-user-quota-resets-after": "00:00:03"})
        with self.assertLogs("anomaly_alerts.hygiene.azure", "WARNING") as logs:
            rows, calls, waits = self.query([throttled, [{"id": "a"}]])
        self.assertEqual((rows, len(calls), waits), ([{"id": "a"}], 2, [3.0]))
        self.assertIn("HTTP 429; try 2 of 4 in 3s", logs.output[0])

    def test_backs_off_5_10_20_without_a_header(self):
        outcomes = [http_error(503)] * 3 + [[]]
        rows, calls, waits = self.query(outcomes)
        self.assertEqual((rows, len(calls), waits), ([], 4, [5.0, 10.0, 20.0]))

    def test_retry_after_is_used_and_capped(self):
        _, _, waits = self.query([http_error(429, {"Retry-After": "600"}), []])
        self.assertEqual(waits, [azure_hygiene.MAX_RETRY_WAIT])

    def test_gives_up_after_the_retries(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.query([http_error(429)] * (azure_hygiene.MAX_RETRIES + 1))
        self.assertEqual(ctx.exception.code, 429)

    def test_client_error_is_not_retried(self):
        waits = []

        def opener(request, timeout):
            raise http_error(403)

        with self.assertRaises(urllib.error.HTTPError):
            AzureHygiene(token=lambda: "t", opener=opener, sleep=waits.append)._query("s", "q")
        self.assertEqual(waits, [])

    def test_needs_a_subscription(self):
        with self.assertRaises(ValueError):
            AzureHygiene(token=lambda: "t", opener=None).check({"subscription_id": "nope"}, 30, 0)
