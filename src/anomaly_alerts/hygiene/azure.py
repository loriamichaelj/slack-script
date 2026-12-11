"""Azure hygiene from Resource Graph: empty resource groups, and disks, network interfaces and
public IP addresses attached to nothing. Reading needs only Reader (Monitoring Reader has it).
"""

from __future__ import annotations

import json
import re
import urllib.request

from . import INFO, WARNING, Finding

API = "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"

EMPTY_GROUPS = (
    "ResourceContainers | where type =~ 'microsoft.resources/subscriptions/resourcegroups' "
    "| extend rg = tolower(name) "
    "| join kind=leftouter (Resources | summarize n = count() by rg = tolower(resourceGroup)) on rg "
    "| where isnull(n) or n == 0 | project name"
)
ORPHANS = (
    "Resources | where (type =~ 'microsoft.compute/disks' and isempty(managedBy) "
    "and tostring(properties.diskState) =~ 'Unattached') "
    "or (type =~ 'microsoft.network/networkinterfaces' and isnull(properties.virtualMachine) "
    "and isnull(properties.privateEndpoint)) "
    "or (type =~ 'microsoft.network/publicipaddresses' and isnull(properties.ipConfiguration) "
    "and isnull(properties.natGateway)) "
    "| project name, type, resourceGroup"
)
_KINDS = {
    "microsoft.compute/disks": "unattached disk",
    "microsoft.network/networkinterfaces": "unattached network interface",
    "microsoft.network/publicipaddresses": "unused public IP",
}
_GUID = re.compile(r"[0-9a-fA-F-]{36}")


def _default_token() -> str:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential().get_token("https://management.azure.com/.default").token


class AzureHygiene:
    def __init__(self, token=_default_token, opener=urllib.request.urlopen):
        self._token = token
        self._opener = opener

    def _query(self, subscription: str, query: str) -> list[dict]:
        body = json.dumps(
            {
                "subscriptions": [subscription],
                "query": query,
                "options": {"resultFormat": "objectArray"},
            }
        ).encode()
        request = urllib.request.Request(
            API,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": "application/json",
            },
        )
        with self._opener(request, timeout=30) as response:
            return json.loads(response.read().decode()).get("data") or []

    def check(self, settings: dict, days: int, min_amount: float) -> list[Finding]:
        match = _GUID.search(str(settings["subscription_id"]))
        if not match:
            raise ValueError("subscription_id must hold a subscription GUID")
        subscription = match.group(0)
        ignore = {g.lower() for g in settings.get("ignore_resource_groups") or []}
        findings = []
        for row in self._query(subscription, EMPTY_GROUPS):
            if row["name"].lower() not in ignore:
                findings.append(
                    Finding(
                        "azure",
                        "empty resource group",
                        row["name"],
                        "holds nothing: delete it if it is not waiting for something",
                        INFO,
                    )
                )
        for row in self._query(subscription, ORPHANS):
            if str(row.get("resourceGroup", "")).lower() in ignore:
                continue
            kind = _KINDS.get(str(row.get("type", "")).lower(), "unattached resource")
            findings.append(
                Finding(
                    "azure",
                    kind,
                    f"{row.get('resourceGroup')}/{row['name']}",
                    "attached to nothing, and still billed or still a way in",
                    WARNING,
                )
            )
        return findings
