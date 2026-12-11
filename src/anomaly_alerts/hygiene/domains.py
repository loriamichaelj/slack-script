"""Domain expiry from public RDAP (no key, no account). IANA's bootstrap file names each top-level
domain's registry RDAP server, which is asked directly: redirectors such as rdap.org refuse
requests from cloud IP ranges."""

from __future__ import annotations

import json
import re
import urllib.request
from datetime import UTC, datetime

from . import WARNING, Finding

BOOTSTRAP = "https://data.iana.org/rdap/dns.json"
HEADERS = {"Accept": "application/rdap+json", "User-Agent": "anomaly-alerts"}
_DOMAIN = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")


def _get(url: str, opener) -> dict:
    with opener(urllib.request.Request(url, headers=HEADERS), timeout=15) as response:
        return json.loads(response.read().decode())


def registry(domain: str, opener=urllib.request.urlopen, bootstrap: dict | None = None) -> str:
    """The RDAP base URL of the registry for this domain's top-level domain."""
    tld = domain.rsplit(".", 1)[-1]
    for tlds, urls in (bootstrap or _get(BOOTSTRAP, opener)).get("services", []):
        if tld in tlds and urls:
            https = [u for u in urls if u.startswith("https://")]
            return (https or urls)[0].rstrip("/") + "/"
    raise ValueError(f"no RDAP server is listed for .{tld}")


def expiry(
    domain: str, opener=urllib.request.urlopen, bootstrap: dict | None = None
) -> datetime | None:
    if not _DOMAIN.match(domain):
        raise ValueError(f"not a domain name: {domain!r}")
    data = _get(registry(domain, opener, bootstrap) + "domain/" + domain, opener)
    for event in data.get("events") or []:
        if event.get("eventAction") == "expiration":
            return datetime.fromisoformat(str(event["eventDate"]))
    return None


def check(domains, warn_days: int, now: datetime, opener=urllib.request.urlopen) -> list[Finding]:
    findings = []
    bootstrap = _get(BOOTSTRAP, opener)
    for domain in domains:
        expires = expiry(domain, opener, bootstrap)
        if expires is None:
            findings.append(
                Finding("web", "domain expiry", domain, "the registry does not say when it expires")
            )
            continue
        left = (expires.astimezone(UTC) - now).days
        if left <= warn_days:
            findings.append(
                Finding(
                    "web",
                    "domain expiry",
                    domain,
                    f"registration expires in {left} days ({expires:%Y-%m-%d}); renew it or turn on auto-renew",
                    WARNING,
                )
            )
    return findings
