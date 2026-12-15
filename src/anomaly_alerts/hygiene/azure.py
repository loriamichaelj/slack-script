"""Azure hygiene from Resource Graph: empty resource groups, and disks, network interfaces and
public IP addresses attached to nothing. Reading needs only Reader (Monitoring Reader has it).
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request

from . import INFO, WARNING, Finding

log = logging.getLogger(__name__)

API = "https://management.azure.com/providers/Microsoft.ResourceGraph/resources?api-version=2022-10-01"
# Resource Graph throttles per user in windows of a few seconds and names the wait in
# x-ms-user-quota-resets-after (hh:mm:ss). The alert job also lists resources through it on
# every 5 minute run, so the retries stay short: 5, 10 then 20 seconds, at most 60 in all.
MAX_RETRIES = 3
MAX_RETRY_WAIT = 30.0
MAX_TOTAL_WAIT = 60.0
FIRST_BACKOFF = 5.0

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


def _retry_wait(headers, attempt: int) -> float:
    """Seconds to wait before the next try: what Resource Graph says, else a backoff."""
    resets = headers.get("x-ms-user-quota-resets-after") if headers else None
    if resets:
        try:
            h, m, sec = (float(part) for part in resets.split(":"))
            return min(max(h * 3600 + m * 60 + sec, 1.0), MAX_RETRY_WAIT)
        except ValueError:
            pass
    after = headers.get("Retry-After") if headers else None
    if after:
        try:
            return min(max(float(after), 1.0), MAX_RETRY_WAIT)
        except ValueError:
            pass
    return min(FIRST_BACKOFF * 2.0**attempt, MAX_RETRY_WAIT)


def _default_token() -> str:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential().get_token("https://management.azure.com/.default").token


class AzureHygiene:
    def __init__(self, token=_default_token, opener=urllib.request.urlopen, sleep=time.sleep):
        self._token = token
        self._opener = opener
        self._sleep = sleep

    def _query(self, subscription: str, query: str) -> list[dict]:
        body = json.dumps(
            {
                "subscriptions": [subscription],
                "query": query,
                "options": {"resultFormat": "objectArray"},
            }
        ).encode()
        token = self._token()
        waited = 0.0
        for attempt in range(MAX_RETRIES + 1):
            request = urllib.request.Request(
                API,
                data=body,
                method="POST",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            try:
                with self._opener(request, timeout=30) as response:
                    return json.loads(response.read().decode()).get("data") or []
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or exc.code >= 500
                wait = _retry_wait(exc.headers, attempt) if retryable else 0.0
                if not retryable or attempt == MAX_RETRIES or waited + wait > MAX_TOTAL_WAIT:
                    raise
                log.warning(
                    "Resource Graph returned HTTP %d; try %d of %d in %.0fs",
                    exc.code,
                    attempt + 2,
                    MAX_RETRIES + 1,
                    wait,
                )
                self._sleep(wait)
                waited += wait
        raise AssertionError("unreachable")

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
