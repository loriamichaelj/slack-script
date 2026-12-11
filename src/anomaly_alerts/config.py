"""Load and validate the YAML config. Every error names the entry it came from."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from . import azureblob
from .cost.gcp import TABLE_PATTERN as _BILLING_TABLE
from .cost.report import CostSettings
from .detectors import DETECTORS, needs_baseline
from .models import BOTH, CRITICAL, DROP, SPIKE, WARNING, CostSpec, MetricSpec


class ConfigError(Exception):
    pass


_TOP_KEYS = {
    "slack",
    "state",
    "actions_file",
    "defaults",
    "metrics",
    "cost",
    "run_every",
    "audit",
    "silences",
    "hygiene",
}
_SLACK_KEYS = {
    "webhook_env",
    "routine_webhook_env",
    "cooldown_minutes",
    "max_alerts_per_run",
    "shared_message",
    "alert_threads",
    "critical_mention",
}
_THREAD_KEYS = {"channel", "bot_token_env"}
_SHARED_KEYS = {"cloud", "clouds", "channel", "bot_token_env", "time_zone"}

# Keys that belong to MetricSpec itself; everything else on a metric is a cloud selector.
_TUNING_KEYS = {
    "category",
    "direction",
    "lookback",
    "period",
    "detector",
    "threshold",
    "min_points",
    "sustained_points",
    "min_abs_change",
    "alpha",
    "fill_missing",
    "runbook",
    "severity",
    "every",
    "within",
    "events",
    "baseline",
    "seasons",
}
_METRIC_KEYS = _TUNING_KEYS | {"name", "provider"}

_SELECTORS = {
    "aws": ({"region", "namespace", "metric"}, {"dimensions", "stat", "group_by"}),
    "azure": (
        {"metric"},
        {"resource_id", "resource_type", "scope", "aggregation", "namespace", "filter"},
    ),
    "gcp": ({"project", "metric_type"}, {"filter", "aligner", "reducer", "group_by"}),
}
# A metric with one of these keys counts log rows instead of reading a cloud metric.
_LOG_SELECTORS = {
    "azure": ({"workspace_id", "query"}, set()),
}

_COST_KEYS = {
    "lag_days",
    "baseline_days",
    "alert_pct",
    "min_abs_change",
    "top_services",
    "budget_warn_pct",
    "accounts",
}
# Required and optional selector keys per cloud for cost accounts.
_COST_SELECTORS = {
    "aws": (set(), {"linked_account"}),
    "azure": ({"scope"}, set()),
    "gcp": ({"billing_table"}, {"project", "job_project"}),
}

_DURATION = re.compile(r"^(\d+)\s*([smhd])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


@dataclass(frozen=True)
class SharedMessage:
    """Settings for one routine message that every cloud's job fills in (see slack/shared.py)."""

    cloud: str  # the cloud this job's config is for: its section in the message
    clouds: tuple[str, ...]  # every cloud that should report, in the order shown
    channel: str  # channel ID the message lives in
    bot_token_env: str = "SLACK_BOT_TOKEN"
    time_zone: str = "America/New_York"  # the zone the schedules are written in


@dataclass(frozen=True)
class AlertThreads:
    """Post alerts with the bot token, so each is a thread that is followed up and resolved."""

    channel: str  # channel ID the alerts go to
    bot_token_env: str = "SLACK_BOT_TOKEN"


@dataclass(frozen=True)
class ExpectedActor:
    """Someone whose changes are expected, such as a CI identity (ADR 9)."""

    match: str  # a pattern on the actor, * as a wildcard, case-insensitive
    label: str  # how the alert names them, such as "Terraform (SEED)"


@dataclass(frozen=True)
class Silence:
    """Hold matching alerts until a set time, such as during planned maintenance (ADR 11)."""

    match: str  # a pattern on the alert name, such as audit-* or site-up [example.com]; * is a wildcard
    until: datetime  # timezone-aware
    reason: str


@dataclass(frozen=True)
class HygieneConfig:
    """The weekly hygiene report (ADR 13): which clouds to check and how."""

    clouds: dict  # cloud -> its checker's settings
    days: int = 30  # look back this far
    min_amount: float = 0.05  # ignore projects that spent less than this in the period
    domains: tuple[str, ...] = ()  # domain names to check for expiry
    domain_warn_days: int = 30


_HYGIENE_CLOUDS = {
    "gcp": ({"billing_table"}, {"job_project", "ignore_projects", "scope_project", "org_id"}),
    "aws": (set(), {"unused_days", "ignore_roles"}),
    "azure": ({"subscription_id"}, {"ignore_resource_groups"}),
}


@dataclass(frozen=True)
class SlackConfig:
    webhook_env: str = "SLACK_WEBHOOK_URL"
    cooldown_seconds: int = 3600
    max_alerts_per_run: int = 10
    routine_webhook_env: str | None = None  # routine reports use webhook_env when unset
    shared_message: SharedMessage | None = None  # routine reports share one message when set
    alert_threads: AlertThreads | None = None  # alerts are threads when set
    critical_mention: str | None = (
        None  # such as <!here> or <@U0123>: added when an alert turns critical
    )


@dataclass(frozen=True)
class CostConfig:
    settings: CostSettings
    accounts: list[CostSpec]


@dataclass(frozen=True)
class Config:
    slack: SlackConfig
    state_path: Path | str  # a str only for s3://bucket/key or an Azure blob URL
    actions_path: Path | None
    metrics: list[MetricSpec]
    cost: CostConfig | None = None  # only routine cost reports need it
    run_every_seconds: int = 300  # how often the alert job runs: metrics with `every` use it
    expected_actors: tuple[
        ExpectedActor, ...
    ] = ()  # audit alerts from only these are labelled expected
    silences: tuple[Silence, ...] = ()
    hygiene: HygieneConfig | None = None  # only the hygiene report needs it


def parse_duration(value, label: str) -> int:
    match = _DURATION.match(str(value).strip().lower())
    if not match or int(match[1]) == 0:
        raise ConfigError(f"{label}: expected a duration like 30s, 5m, 24h or 7d, got {value!r}")
    return int(match[1]) * _UNIT_SECONDS[match[2]]


def _number(
    source: dict, key: str, default, label: str, *, integer=False, minimum=None, maximum=None
):
    raw = source.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{label}: {key} must be a number, got {raw!r}")
    if integer and raw != int(raw):
        raise ConfigError(f"{label}: {key} must be a whole number, got {raw!r}")
    value = int(raw) if integer else float(raw)
    if minimum is not None and value < minimum:
        raise ConfigError(f"{label}: {key} must be at least {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{label}: {key} must be at most {maximum}, got {value}")
    return value


def _choice(source: dict, key: str, default, options, label: str) -> str:
    value = source.get(key, default)
    if value not in options:
        raise ConfigError(f"{label}: {key} must be one of {sorted(options)}, got {value!r}")
    return value


def _optional_str(source: dict, key: str, label: str) -> str | None:
    value = source.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label}: {key} must be a non-empty string, got {value!r}")
    return value.strip()


def _build_spec(entry, defaults: dict, index: int) -> MetricSpec:
    if not isinstance(entry, dict):
        raise ConfigError(f"metrics[{index}]: must be a mapping")
    name = entry.get("name")
    if not name or not isinstance(name, str):
        raise ConfigError(f"metrics[{index}]: name is required")
    label = f"metric {name!r}"

    provider = entry.get("provider")
    if provider not in _SELECTORS:
        raise ConfigError(
            f"{label}: provider must be one of {sorted(_SELECTORS)}, got {provider!r}"
        )
    logs = provider in _LOG_SELECTORS and "workspace_id" in entry
    selector = _selector(
        entry, _METRIC_KEYS, _LOG_SELECTORS if logs else _SELECTORS, provider, label
    )
    if logs and (not isinstance(selector["query"], str) or not selector["query"].strip()):
        raise ConfigError(f"{label}: query must be a non-empty KQL query")
    if provider == "azure" and not logs:
        # One resource by ID, or every resource of a type found under a scope on each run (ADR 14).
        by_type = {"resource_type", "scope"} & set(selector)
        if ("resource_id" in selector) == bool(by_type) or (
            by_type and by_type != {"resource_type", "scope"}
        ):
            raise ConfigError(f"{label}: give either resource_id, or resource_type and scope")
        if by_type and not re.match(
            r"^[A-Za-z0-9.]+/[A-Za-z0-9./]+$", str(selector["resource_type"])
        ):
            raise ConfigError(f"{label}: resource_type must look like Microsoft.App/jobs")
        if by_type and not re.match(
            r"^/subscriptions/[0-9a-fA-F-]{36}(/resourceGroups/[\w.()-]+)?$", str(selector["scope"])
        ):
            raise ConfigError(
                f"{label}: scope must be /subscriptions/<id> or a resource group under it"
            )
    group_by = selector.get("group_by")
    if group_by is not None and (
        not isinstance(group_by, list)
        or not group_by
        or not all(isinstance(f, str) and f.strip() for f in group_by)
    ):
        raise ConfigError(f"{label}: group_by must be a list of label names, got {group_by!r}")

    merged = {**defaults, **{k: v for k, v in entry.items() if k in _TUNING_KEYS}}
    detector = _choice(merged, "detector", "mad", DETECTORS, label)
    baseline = needs_baseline(detector)
    direction = _choice(merged, "direction", BOTH, {SPIKE, DROP, BOTH}, label)
    if baseline:
        threshold = _number(
            merged, "threshold", DETECTORS[detector].DEFAULT_THRESHOLD, label, minimum=0.1
        )
    else:
        # The threshold is the limit itself, so any number goes, and one side must be chosen.
        if "threshold" not in merged:
            raise ConfigError(
                f"{label}: detector {detector} needs threshold, the limit to alert past"
            )
        threshold = _number(merged, "threshold", 0, label)
        if direction == BOTH:
            raise ConfigError(
                f"{label}: detector {detector} needs direction spike (above) or drop (below)"
            )
    lookback = parse_duration(merged.get("lookback", "24h"), f"{label}: lookback")
    period = parse_duration(merged.get("period", "5m"), f"{label}: period")
    # A fixed limit needs no history, so min_points does not apply to it.
    min_points = (
        _number(merged, "min_points", 30, label, integer=True, minimum=5) if baseline else 0
    )
    sustained = _number(merged, "sustained_points", 3, label, integer=True, minimum=1)
    if lookback // period < min_points + sustained:
        raise ConfigError(
            f"{label}: lookback {lookback}s at period {period}s gives {lookback // period} points, "
            f"but min_points + sustained_points needs {min_points + sustained}"
        )
    every = (
        parse_duration(merged["every"], f"{label}: every")
        if merged.get("every") is not None
        else None
    )
    if every is not None and every % period:
        raise ConfigError(
            f"{label}: every must be a whole number of periods ({period}s), got {every}s"
        )
    within = _number(merged, "within", 1, label, integer=True, minimum=1)
    if within > 1 and baseline:
        raise ConfigError(
            f"{label}: within needs the threshold detector, which compares each period to a limit"
        )
    if lookback // period < min_points + sustained + within - 1:
        raise ConfigError(
            f"{label}: lookback {lookback}s at period {period}s is too short for within {within}"
        )
    baseline_kind = _choice(merged, "baseline", "rolling", {"rolling", "seasonal"}, label)
    seasons = _number(merged, "seasons", 4, label, integer=True, minimum=1, maximum=8)
    if baseline_kind == "seasonal":
        if not baseline:
            raise ConfigError(
                f"{label}: baseline seasonal needs a detector with a baseline, not {detector}"
            )
        if lookback < seasons * 7 * 86400 + 3600:
            raise ConfigError(
                f"{label}: baseline seasonal with {seasons} seasons needs lookback of at least {seasons * 7}d plus "
                f"an hour, such as {seasons * 7 + 1}d"
            )
    events = merged.get("events", False)
    if not isinstance(events, bool):
        raise ConfigError(f"{label}: events must be true or false, got {events!r}")
    if events and not (
        logs
        or str(selector.get("metric_type", "")).startswith("logging.googleapis.com/user/")
        or provider == "aws"
    ):
        raise ConfigError(
            f"{label}: events needs a log-based metric (GCP logging.googleapis.com/user/..., "
            "an AWS metric filter, or an Azure log query)"
        )
    runbook = merged.get("runbook")
    if runbook is not None and urlparse(str(runbook)).scheme not in ("http", "https"):
        raise ConfigError(f"{label}: runbook must be an http(s) URL, got {runbook!r}")

    return MetricSpec(
        name=name,
        provider=provider,
        selector=selector,
        category=str(merged.get("category", "generic")),
        direction=direction,
        lookback_seconds=lookback,
        period_seconds=period,
        detector=detector,
        threshold=threshold,
        min_points=min_points,
        sustained_points=sustained,
        min_abs_change=_number(merged, "min_abs_change", 0.0, label, minimum=0),
        alpha=_number(merged, "alpha", 0.3, label, minimum=0.01, maximum=1),
        fill_missing=_choice(merged, "fill_missing", "drop", {"drop", "zero"}, label),
        runbook=runbook,
        every_seconds=every,
        within=within,
        events=events,
        baseline=baseline_kind,
        seasons=seasons,
        severity=(
            _choice(merged, "severity", None, {WARNING, CRITICAL}, label)
            if merged.get("severity") is not None
            else None
        ),
    )


def _selector(entry: dict, reserved: set, selectors: dict, provider: str, label: str) -> dict:
    required, optional = selectors[provider]
    selector = {k: v for k, v in entry.items() if k not in reserved}
    unknown = set(selector) - required - optional
    if unknown:
        raise ConfigError(f"{label}: unknown key(s) {sorted(unknown)} for provider {provider}")
    missing = required - set(selector)
    if missing:
        raise ConfigError(
            f"{label}: missing required key(s) {sorted(missing)} for provider {provider}"
        )
    return selector


def _build_cost(raw) -> CostConfig:
    if not isinstance(raw, dict):
        raise ConfigError("cost: must be a mapping")
    unknown = set(raw) - _COST_KEYS
    if unknown:
        raise ConfigError(f"cost: unknown key(s) {sorted(unknown)}")
    settings = CostSettings(
        lag_days=_number(raw, "lag_days", 1, "cost", integer=True, minimum=0, maximum=7),
        baseline_days=_number(raw, "baseline_days", 7, "cost", integer=True, minimum=1, maximum=28),
        alert_pct=_number(raw, "alert_pct", 25, "cost", minimum=1),
        min_abs_change=_number(raw, "min_abs_change", 1, "cost", minimum=0),
        top_services=_number(raw, "top_services", 5, "cost", integer=True, minimum=1, maximum=20),
        budget_warn_pct=_number(raw, "budget_warn_pct", 80, "cost", minimum=1, maximum=100),
    )
    entries = raw.get("accounts")
    if not isinstance(entries, list) or not entries:
        raise ConfigError("cost: accounts must list at least one account")
    accounts = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ConfigError(f"cost.accounts[{index}]: must be a mapping")
        name = entry.get("name")
        if not name or not isinstance(name, str):
            raise ConfigError(f"cost.accounts[{index}]: name is required")
        label = f"cost account {name!r}"
        provider = entry.get("provider")
        if provider not in _COST_SELECTORS:
            raise ConfigError(
                f"{label}: provider must be one of {sorted(_COST_SELECTORS)}, got {provider!r}"
            )
        selector = _selector(
            entry, {"name", "provider", "budget", "lag_days"}, _COST_SELECTORS, provider, label
        )
        lag_days = (
            _number(entry, "lag_days", 1, label, integer=True, minimum=0, maximum=7)
            if "lag_days" in entry
            else None
        )
        budget = None
        if "budget" in entry:
            budget = _number(entry, "budget", 0, label, minimum=0)
            if budget == 0:
                raise ConfigError(f"{label}: budget must be more than 0")
        table = selector.get("billing_table")
        if table is not None and not _BILLING_TABLE.match(str(table)):
            raise ConfigError(
                f"{label}: billing_table must look like project.dataset.table, got {table!r}"
            )
        accounts.append(
            CostSpec(
                name=name, provider=provider, selector=selector, budget=budget, lag_days=lag_days
            )
        )
    names = [a.name for a in accounts]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ConfigError(f"cost: duplicate account name(s) {dupes}")
    return CostConfig(settings, accounts)


def _state_location(value) -> Path | str:
    text = str(value)
    return text if text.startswith("s3://") or azureblob.is_blob_url(text) else Path(text)


def _build_shared_message(raw) -> SharedMessage:
    label = "slack.shared_message"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: must be a mapping")
    unknown = set(raw) - _SHARED_KEYS
    if unknown:
        raise ConfigError(f"{label}: unknown key(s) {sorted(unknown)}")
    cloud = raw.get("cloud")
    if cloud not in _SELECTORS:
        raise ConfigError(f"{label}: cloud must be one of {sorted(_SELECTORS)}, got {cloud!r}")
    clouds = raw.get("clouds", [cloud])
    if not isinstance(clouds, list) or not clouds or any(c not in _SELECTORS for c in clouds):
        raise ConfigError(f"{label}: clouds must list some of {sorted(_SELECTORS)}, got {clouds!r}")
    if cloud not in clouds or len(set(clouds)) != len(clouds):
        raise ConfigError(f"{label}: clouds must list each cloud once, including {cloud}")
    channel = _optional_str(raw, "channel", label)
    if channel is None:
        raise ConfigError(f"{label}: channel is required (the channel ID, such as C0123456789)")
    zone = _optional_str(raw, "time_zone", label) or "America/New_York"
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ConfigError(f"{label}: time_zone {zone!r} is not a known time zone") from None
    return SharedMessage(
        cloud=cloud,
        clouds=tuple(clouds),
        channel=channel,
        bot_token_env=_optional_str(raw, "bot_token_env", label) or "SLACK_BOT_TOKEN",
        time_zone=zone,
    )


_MENTION = re.compile(r"^<(?:!here|!channel|@[UW][A-Z0-9]+|!subteam\^[A-Z0-9]+)>$")


def _mention(raw: dict) -> str | None:
    mention = _optional_str(raw, "critical_mention", "slack")
    if mention is not None and not _MENTION.match(mention):
        raise ConfigError(
            f"slack: critical_mention must be <!here>, <!channel>, <@MEMBER_ID> or <!subteam^ID>, got {mention!r}"
        )
    return mention


def _build_alert_threads(raw) -> AlertThreads:
    label = "slack.alert_threads"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: must be a mapping")
    unknown = set(raw) - _THREAD_KEYS
    if unknown:
        raise ConfigError(f"{label}: unknown key(s) {sorted(unknown)}")
    channel = _optional_str(raw, "channel", label)
    if channel is None:
        raise ConfigError(f"{label}: channel is required (the channel ID, such as C0123456789)")
    return AlertThreads(
        channel=channel,
        bot_token_env=_optional_str(raw, "bot_token_env", label) or "SLACK_BOT_TOKEN",
    )


def _build_audit(raw) -> tuple[ExpectedActor, ...]:
    if not isinstance(raw, dict) or set(raw) - {"expected_actors"}:
        raise ConfigError("audit: must be a mapping with expected_actors")
    entries = raw.get("expected_actors") or []
    if not isinstance(entries, list):
        raise ConfigError("audit.expected_actors: must be a list")
    actors = []
    for index, entry in enumerate(entries):
        label = f"audit.expected_actors[{index}]"
        if not isinstance(entry, dict) or set(entry) != {"match", "label"}:
            raise ConfigError(f"{label}: needs exactly match and label")
        match, name = _optional_str(entry, "match", label), _optional_str(entry, "label", label)
        if match is None or name is None:
            raise ConfigError(f"{label}: match and label must be non-empty")
        if match.strip("*") == "":
            raise ConfigError(f"{label}: match {match!r} would expect everyone")
        actors.append(ExpectedActor(match=match, label=name))
    return tuple(actors)


def _build_silences(raw) -> tuple[Silence, ...]:
    if not isinstance(raw, list):
        raise ConfigError("silences: must be a list")
    silences = []
    for index, entry in enumerate(raw):
        label = f"silences[{index}]"
        if not isinstance(entry, dict) or set(entry) != {"match", "until", "reason"}:
            raise ConfigError(f"{label}: needs exactly match, until and reason")
        match, reason = _optional_str(entry, "match", label), _optional_str(entry, "reason", label)
        if match is None or reason is None:
            raise ConfigError(f"{label}: match and reason must be non-empty")
        until = entry["until"]
        if isinstance(until, str):
            try:
                until = datetime.fromisoformat(until)
            except ValueError:
                raise ConfigError(
                    f"{label}: until must be a time like 2026-12-01T09:00:00Z, got {until!r}"
                ) from None
        if not isinstance(until, datetime) or until.tzinfo is None:
            raise ConfigError(
                f"{label}: until must be a time with its zone, like 2026-12-01T09:00:00Z"
            )
        silences.append(Silence(match=match, until=until, reason=reason))
    return tuple(silences)


def _build_hygiene(raw) -> HygieneConfig:
    label = "hygiene"
    if not isinstance(raw, dict):
        raise ConfigError(f"{label}: must be a mapping")
    unknown = (
        set(raw) - {"days", "min_amount", "domains", "domain_warn_days"} - set(_HYGIENE_CLOUDS)
    )
    if unknown:
        raise ConfigError(f"{label}: unknown key(s) {sorted(unknown)}")
    clouds = {}
    for cloud, (required, optional) in _HYGIENE_CLOUDS.items():
        if raw.get(cloud) is None:
            continue
        settings = raw[cloud]
        if not isinstance(settings, dict):
            raise ConfigError(f"{label}.{cloud}: must be a mapping")
        bad = set(settings) - required - optional
        missing = required - set(settings)
        if bad or missing:
            raise ConfigError(
                f"{label}.{cloud}: unknown {sorted(bad)} or missing {sorted(missing)} key(s)"
            )
        if ("scope_project" in settings) != ("org_id" in settings):
            raise ConfigError(f"{label}.{cloud}: scope_project and org_id go together")
        table = settings.get("billing_table")
        if table is not None and not _BILLING_TABLE.match(str(table)):
            raise ConfigError(
                f"{label}.gcp: billing_table must look like project.dataset.table, got {table!r}"
            )
        clouds[cloud] = dict(settings)
    domains = raw.get("domains") or []
    if not isinstance(domains, list) or not all(isinstance(d, str) and "." in d for d in domains):
        raise ConfigError(f"{label}: domains must be a list of domain names")
    if not clouds and not domains:
        raise ConfigError(f"{label}: name at least one cloud or domain to check")
    return HygieneConfig(
        clouds=clouds,
        days=_number(raw, "days", 30, label, integer=True, minimum=7, maximum=90),
        min_amount=_number(raw, "min_amount", 0.05, label, minimum=0),
        domains=tuple(d.lower().strip() for d in domains),
        domain_warn_days=_number(raw, "domain_warn_days", 30, label, integer=True, minimum=1),
    )


def load(path: str | Path) -> Config:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text())
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top level must be a mapping")
    unknown = set(raw) - _TOP_KEYS
    if unknown:
        raise ConfigError(f"unknown top-level key(s) {sorted(unknown)}")

    slack_raw = raw.get("slack") or {}
    unknown = set(slack_raw) - _SLACK_KEYS
    if unknown:
        raise ConfigError(f"slack: unknown key(s) {sorted(unknown)}")
    slack = SlackConfig(
        webhook_env=str(slack_raw.get("webhook_env", "SLACK_WEBHOOK_URL")),
        cooldown_seconds=int(_number(slack_raw, "cooldown_minutes", 60, "slack", minimum=0) * 60),
        max_alerts_per_run=_number(
            slack_raw, "max_alerts_per_run", 10, "slack", integer=True, minimum=1
        ),
        routine_webhook_env=_optional_str(slack_raw, "routine_webhook_env", "slack"),
        shared_message=(
            _build_shared_message(slack_raw["shared_message"])
            if slack_raw.get("shared_message") is not None
            else None
        ),
        critical_mention=_mention(slack_raw),
        alert_threads=(
            _build_alert_threads(slack_raw["alert_threads"])
            if slack_raw.get("alert_threads") is not None
            else None
        ),
    )

    defaults = raw.get("defaults") or {}
    bad = set(defaults) - _TUNING_KEYS
    if bad:
        raise ConfigError(f"defaults: unknown key(s) {sorted(bad)}")

    entries = raw.get("metrics")
    if not isinstance(entries, list) or not entries:
        raise ConfigError("metrics: at least one metric is required")
    metrics = [_build_spec(e, defaults, i) for i, e in enumerate(entries)]
    names = [m.name for m in metrics]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise ConfigError(f"metrics: duplicate name(s) {dupes}")

    actions_file = raw.get("actions_file")
    return Config(
        slack=slack,
        state_path=_state_location((raw.get("state") or {}).get("path", ".state/alerts.json")),
        actions_path=(path.parent / actions_file) if actions_file else None,
        metrics=metrics,
        cost=_build_cost(raw["cost"]) if raw.get("cost") is not None else None,
        run_every_seconds=parse_duration(raw.get("run_every", "5m"), "run_every"),
        expected_actors=_build_audit(raw["audit"]) if raw.get("audit") is not None else (),
        silences=_build_silences(raw["silences"]) if raw.get("silences") is not None else (),
        hygiene=_build_hygiene(raw["hygiene"]) if raw.get("hygiene") is not None else None,
    )
