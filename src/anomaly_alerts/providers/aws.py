"""AWS CloudWatch via boto3 get_metric_data.

Audit metrics come from CloudWatch Logs metric filters on the trail's log group. For an alert
on one, `events` reads the filter (its pattern and log group) and runs the same pattern with
FilterLogEvents, so the pattern is never written twice.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from ..models import AuditEvent, MetricSpec, Point, Series

MAX_SCANNED = 500  # log events read for one alert, at most


def _default_factory(region: str, service: str = "cloudwatch"):
    try:
        import boto3
    except ImportError as exc:
        raise RuntimeError("boto3 is not installed; run: pip install 'anomaly-alerts[aws]'") from exc
    return boto3.client(service, region_name=region)


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


# Request fields that name what a call acted on, most specific first.
_TARGET_KEYS = (
    "roleName", "userName", "groupName", "policyArn", "keyId", "bucketName", "groupId", "trailName",
    "name", "logGroupName", "accountId", "targetId",
)


def _actor(identity: dict) -> str:
    if identity.get("type") == "Root":
        return "root"
    arn = identity.get("arn") or ""
    if arn:
        # arn:aws:sts::123:assumed-role/seed-admin/GitHubActions -> assumed-role/seed-admin/GitHubActions
        return arn.split(":", 5)[-1]
    return identity.get("principalId") or identity.get("invokedBy") or "unknown"


def _event(record: dict, fallback: datetime) -> AuditEvent:
    try:
        when = datetime.fromisoformat(str(record.get("eventTime", "")).replace("Z", "+00:00"))
    except ValueError:
        when = fallback
    params = record.get("requestParameters") or {}
    target = next((str(params[k]) for k in _TARGET_KEYS if params.get(k)), "")
    if not target and record.get("resources"):
        target = str(record["resources"][0].get("ARN", ""))
    service = str(record.get("eventSource", "")).split(".", 1)[0]
    return AuditEvent(
        time=when,
        actor=_actor(record.get("userIdentity") or {}),
        action=f"{service}:{record.get('eventName', '?')}" if service else str(record.get("eventName", "?")),
        target=target,
    )


class AwsProvider:
    def __init__(self, client_factory=_default_factory, logs_factory=None):
        self._factory = client_factory
        self._logs_factory = logs_factory or (lambda region: _default_factory(region, "logs"))
        self._clients: dict[str, object] = {}
        self._logs_clients: dict[str, object] = {}

    def events(self, spec: MetricSpec, series: Series, start: datetime, end: datetime, limit: int) -> list[AuditEvent]:
        """The trail entries a metric filter counted between start and end, newest first."""
        sel = spec.selector
        region = sel["region"]
        if region not in self._logs_clients:
            self._logs_clients[region] = self._logs_factory(region)
        logs = self._logs_clients[region]
        filters = logs.describe_metric_filters(
            metricName=sel["metric"], metricNamespace=sel["namespace"]
        ).get("metricFilters") or []
        if not filters:
            raise ValueError(f"no metric filter makes {sel['namespace']}/{sel['metric']}")
        found = []
        kwargs = {
            "logGroupName": filters[0]["logGroupName"],
            "filterPattern": filters[0].get("filterPattern", ""),
            "startTime": _ms(start),
            "endTime": _ms(end),
        }
        while len(found) < MAX_SCANNED:
            page = logs.filter_log_events(**kwargs)
            found.extend(page.get("events") or [])
            if not page.get("nextToken"):
                break
            kwargs["nextToken"] = page["nextToken"]
        found.sort(key=lambda e: e.get("timestamp", 0), reverse=True)
        result = []
        for item in found[: limit + 1]:
            fallback = datetime.fromtimestamp(item.get("timestamp", 0) / 1000, UTC)
            try:
                record = json.loads(item.get("message") or "{}")
            except json.JSONDecodeError:
                record = {}
            result.append(_event(record if isinstance(record, dict) else {}, fallback))
        return result

    def _client(self, region: str):
        if region not in self._clients:
            self._clients[region] = self._factory(region)
        return self._clients[region]

    def fetch(self, spec: MetricSpec, start: datetime, end: datetime) -> Series:
        sel = spec.selector
        region = sel["region"]
        dimensions = [
            {"Name": name, "Value": str(value)} for name, value in (sel.get("dimensions") or {}).items()
        ]
        query = {
            "Id": "m0",
            "MetricStat": {
                "Metric": {
                    "Namespace": sel["namespace"],
                    "MetricName": sel["metric"],
                    "Dimensions": dimensions,
                },
                "Period": spec.period_seconds,
                "Stat": sel.get("stat", "Average"),
            },
            "ReturnData": True,
        }
        paginator = self._client(region).get_paginator("get_metric_data")
        points: list[Point] = []
        # Ascending order, because CloudWatch returns newest first by default.
        for page in paginator.paginate(
            MetricDataQueries=[query], StartTime=start, EndTime=end, ScanBy="TimestampAscending"
        ):
            for result in page.get("MetricDataResults", []):
                points.extend(
                    Point(ts, float(value)) for ts, value in zip(result["Timestamps"], result["Values"])
                )
        points.sort(key=lambda p: p.ts)
        return Series(
            provider="aws",
            resource=",".join(d["Value"] for d in dimensions) or sel["namespace"],
            metric=sel["metric"],
            unit="",
            scope=region,
            points=points,
            console_url=f"https://{region}.console.aws.amazon.com/cloudwatch/home?region={region}#metricsV2:",
        )
