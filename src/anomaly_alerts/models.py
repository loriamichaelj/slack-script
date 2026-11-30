"""Data types shared by every stage of the pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

SPIKE, DROP, BOTH = "spike", "drop", "both"
WARNING, CRITICAL = "warning", "critical"
SEVERITY_RANK = {WARNING: 1, CRITICAL: 2}


@dataclass(frozen=True)
class MetricSpec:
    """One metric from the config, with defaults already merged in."""

    name: str
    provider: str
    selector: dict  # cloud-specific keys, validated in config.py
    category: str = "generic"
    direction: str = BOTH
    lookback_seconds: int = 86400
    period_seconds: int = 300
    detector: str = "mad"
    threshold: float = 3.5
    min_points: int = 30
    sustained_points: int = 3
    min_abs_change: float = 0.0
    alpha: float = 0.3  # EWMA smoothing factor
    fill_missing: str = "drop"  # "drop" or "zero"
    runbook: str | None = None
    severity: str | None = None  # fixed severity; None derives it from how far the values went
    every_seconds: int | None = None  # alert runs read it once per this long; None reads every run
    within: int = 1  # fixed limit only: alert when any of the last this many periods breached
    events: bool = False  # an audit metric: look up the log entries behind an alert (ADR 8)
    baseline: str = "rolling"  # rolling (the lookback before the window) or seasonal (ADR 12)
    seasons: int = 4  # seasonal: how many earlier weeks make the baseline


@dataclass(frozen=True)
class Point:
    ts: datetime  # start of the period the value covers
    value: float


@dataclass
class Series:
    provider: str
    resource: str
    metric: str
    unit: str
    scope: str  # region, subscription or project: part of the dedup fingerprint
    points: list[Point]  # oldest first
    console_url: str | None = None
    group: str | None = None  # which group this is, when one metric is split by group_by


def series_name(spec: MetricSpec, series: Series | None) -> str:
    """The metric's name, with its group when the metric is split by group_by."""
    if series is not None and series.group:
        return f"{spec.name} [{series.group}]"
    return spec.name


@dataclass(frozen=True)
class AuditEvent:
    """One log entry behind an audit alert: who did what to which resource."""

    time: datetime
    actor: str
    action: str
    target: str


@dataclass(frozen=True)
class Scored:
    """A detector's verdict on a window, as signed scores (positive = above baseline)."""

    center: float
    spread: float
    scores: list[float] | None  # None when the baseline has no spread


@dataclass(frozen=True)
class Detection:
    direction: str
    severity: str
    score: float  # the weakest score in the breaching window
    observed: float  # latest value
    center: float
    spread: float
    breaching: int  # consecutive breaching points
    ago: int = 0  # how many periods before the newest the breach ended (with `within`)


@dataclass
class Anomaly:
    spec: MetricSpec
    series: Series
    detection: Detection
    window_start: datetime
    window_end: datetime
    recent: list[float] = field(default_factory=list)
    # The log entries behind an audit alert, newest first; None when they were not looked up.
    events: list[AuditEvent] | None = None
    more_events: bool = False  # more matched than are listed
    expected: str | None = None  # who made the change, when every event came from expected actors

    @property
    def severity(self) -> str:
        return self.detection.severity

    @property
    def direction(self) -> str:
        return self.detection.direction

    @property
    def fingerprint(self) -> str:
        s = self.series
        return "|".join((s.provider, s.scope, s.resource, s.metric, self.direction))


@dataclass(frozen=True)
class CostSpec:
    """One billing account, subscription or project to report spend for."""

    name: str
    provider: str
    selector: dict  # cloud-specific keys, validated in config.py
    budget: float | None = None  # monthly spend limit in the account's currency
    lag_days: int | None = None  # this account's own lag; None uses the cost section's


@dataclass(frozen=True)
class DailyCost:
    day: date
    service: str
    amount: float
    account: str = ""  # member account or project the spend belongs to; "" if the cloud has none


@dataclass
class CostData:
    provider: str
    scope: str  # account, subscription or billing table, for display
    currency: str
    rows: list[DailyCost]  # any order; days with no spend may be missing
