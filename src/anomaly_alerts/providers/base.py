"""The one interface every cloud implements."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from ..models import AuditEvent, MetricSpec, Series


class Provider(Protocol):
    def fetch(self, spec: MetricSpec, start: datetime, end: datetime) -> Series | list[Series]:
        """Return the metric between start and end as a Series, or a list of them when
        the metric is split into groups (GCP group_by). Each is detected on its own.

        Points are (period start, value), oldest first, with missing periods left out.
        Timestamps must be timezone-aware.
        """
        ...


class EventSource(Protocol):
    """Optional: a provider whose audit metrics can name the log entries behind an alert."""

    def events(
        self, spec: MetricSpec, series: Series, start: datetime, end: datetime, limit: int
    ) -> list[AuditEvent]:
        """Up to limit + 1 entries that the metric counted between start and end, newest
        first, so the caller can tell whether there were more than it shows."""
        ...
