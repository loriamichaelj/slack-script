"""Hygiene checks (ADR 13): read-only findings about waste and risk, reported weekly.

Each cloud's checker lists findings; nothing is ever changed. Like the metric providers, the
cloud SDKs are imported only when a checker is used.
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass

INFO, WARNING = "info", "warning"


@dataclass(frozen=True)
class Finding:
    provider: str  # aws, azure, gcp, or "web" for checks outside any cloud
    check: str  # short name of the check, such as "idle project"
    subject: str  # what it is about, such as a project ID or a domain
    detail: str  # one line saying what was found and why it matters
    severity: str = INFO  # info or warning


_CHECKERS = {
    "aws": ("anomaly_alerts.hygiene.aws", "AwsHygiene"),
    "azure": ("anomaly_alerts.hygiene.azure", "AzureHygiene"),
    "gcp": ("anomaly_alerts.hygiene.gcp", "GcpHygiene"),
}


class HygienePool:
    """Creates each cloud's checker once per run."""

    def __init__(self, overrides: dict | None = None):
        self._instances = dict(overrides or {})

    def get(self, name: str):
        if name not in self._instances:
            if name not in _CHECKERS:
                raise RuntimeError(f"hygiene checks for {name} are not supported yet")
            module_name, class_name = _CHECKERS[name]
            self._instances[name] = getattr(importlib.import_module(module_name), class_name)()
        return self._instances[name]
