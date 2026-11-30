"""Domain expiry from public RDAP (no key, no account). rdap.org redirects to the registry."""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import UTC, datetime

from . import WARNING, Finding

RDAP = "https://rdap.org/domain/"
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")


def expiry(domain: str, opener=urllib.request.urlopen) -> datetime | None:
    if not _DOMAIN.match(domain):
        raise ValueError(f"not a domain name: {domain!r}")
    request = urllib.request.Request(RDAP + domain, headers={"Accept": "application/rdap+json"})
    with opener(request, timeout=15) as response:
        data = json.loads(response.read().decode())
    for event in data.get("events") or []:
        if event.get("eventAction") == "expiration":
            return datetime.fromisoformat(str(event["eventDate"]).replace("Z", "+00:00"))
    return None


def check(domains, warn_days: int, now: datetime, opener=urllib.request.urlopen) -> list[Finding]:
    findings = []
    for domain in domains:
        expires = expiry(domain, opener)
        if expires is None:
            findings.append(Finding("web", "domain expiry", domain, "the registry does not say when it expires"))
            continue
        left = (expires.astimezone(UTC) - now).days
        if left <= warn_days:
            findings.append(Finding(
                "web", "domain expiry", domain,
                f"registration expires in {left} days ({expires:%Y-%m-%d}); renew it or turn on auto-renew",
                WARNING,
            ))
    return findings
