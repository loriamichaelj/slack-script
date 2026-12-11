"""AWS hygiene: IAM roles that nothing has used for a while.

IAM keeps each role's last use for about 400 days. Roles AWS manages (service-linked roles and
the IAM Identity Center roles) are left out, and so are roles newer than the period.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from . import WARNING, Finding

_SKIP_PATHS = ("/aws-service-role/", "/aws-reserved/", "/service-role/")


def _default_client():
    import boto3

    return boto3.client("iam")


class AwsHygiene:
    def __init__(self, client_factory=_default_client, now=lambda: datetime.now(UTC)):
        self._factory = client_factory
        self._now = now

    def check(self, settings: dict, days: int, min_amount: float) -> list[Finding]:
        unused_days = int(settings.get("unused_days", 90))
        ignore = set(settings.get("ignore_roles") or [])
        cutoff = self._now() - timedelta(days=unused_days)
        iam = self._factory()
        findings = []
        for page in iam.get_paginator("list_roles").paginate():
            for role in page.get("Roles", []):
                name = role["RoleName"]
                if (
                    name in ignore
                    or role.get("Path", "/").startswith(_SKIP_PATHS)
                    or role["CreateDate"] > cutoff
                ):
                    continue
                last = (iam.get_role(RoleName=name)["Role"].get("RoleLastUsed") or {}).get(
                    "LastUsedDate"
                )
                if last is None or last < cutoff:
                    when = f"last used {last:%Y-%m-%d}" if last else "never used"
                    findings.append(
                        Finding(
                            "aws",
                            "unused role",
                            name,
                            f"{when}, nothing in {unused_days} days: remove it if it is not needed",
                            WARNING,
                        )
                    )
        return findings
