import io
import json
import unittest
from datetime import timedelta

from helpers import NOW

from anomaly_alerts.hygiene import INFO, WARNING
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

    def test_needs_a_subscription(self):
        with self.assertRaises(ValueError):
            AzureHygiene(token=lambda: "t", opener=None).check({"subscription_id": "nope"}, 30, 0)
