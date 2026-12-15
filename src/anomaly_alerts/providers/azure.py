"""Azure Monitor via azure-monitor-query, version 1.x.

A metric with resource_id reads a platform metric (MetricsQueryClient). A metric with
workspace_id counts the rows a KQL query returns from a Log Analytics workspace, per period
(LogsQueryClient), which is how Activity Log events such as a role assignment become a number.
workspace_id is the workspace's customer ID (a GUID) or its full Azure resource ID.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from ..models import AuditEvent, MetricSpec, Point, Series

# Azure Monitor sheds load with HTTP 529 ("ServerBusy") for a few seconds at a time. The SDK
# retries it, but by default only 3 times within about 5 seconds, which is not enough. These
# waits are 0, 4, 8, 16 then 30 seconds: a busy minute is ridden out, and a run still ends well
# inside the 5 minute job timeout.
RETRY_SETTINGS = {"retry_status": 5, "retry_backoff_factor": 2.0, "retry_backoff_max": 30}

# Config value -> (name the API expects, attribute on each returned data point)
_AGGREGATIONS = {
    "average": ("Average", "average"),
    "total": ("Total", "total"),
    "maximum": ("Maximum", "maximum"),
    "minimum": ("Minimum", "minimum"),
    "count": ("Count", "count"),
}


def _default_client(kind: str = "metrics"):
    try:
        from azure.identity import DefaultAzureCredential
        from azure.monitor.query import LogsQueryClient, MetricsQueryClient
    except ImportError as exc:
        raise RuntimeError(
            "azure-monitor-query and azure-identity are not installed; "
            "run: pip install 'anomaly-alerts[azure]'"
        ) from exc
    client = LogsQueryClient if kind == "logs" else MetricsQueryClient
    return client(DefaultAzureCredential(), **RETRY_SETTINGS)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


class AzureProvider:
    def __init__(self, client=None, logs_client=None, lister=None):
        self._client = client
        self._logs_client = logs_client
        self._lister = lister  # (resource_type, scope) -> resource IDs; Resource Graph by default

    def fetch(self, spec: MetricSpec, start: datetime, end: datetime) -> Series | list[Series]:
        if "workspace_id" in spec.selector:
            return self._fetch_logs(spec, start, end)
        if "resource_type" in spec.selector:
            return self._fetch_each(spec, start, end)
        return self._fetch_one(spec, spec.selector["resource_id"], start, end)

    def _fetch_each(self, spec: MetricSpec, start: datetime, end: datetime) -> list[Series]:
        """The metric for every resource of a type under the scope, listed on each run through
        Resource Graph, so a new resource is watched without a config change (ADR 14)."""
        sel = spec.selector
        ids = self._list(sel["resource_type"], sel["scope"])
        if not ids:
            return [Series("azure", sel["resource_type"], sel["metric"], "", "azure", [], None)]
        result = []
        for resource_id in ids:
            series = self._fetch_one(spec, resource_id, start, end)
            series.group = series.resource
            result.append(series)
        return result

    def _list(self, resource_type: str, scope: str) -> list[str]:
        if self._lister is None:
            from ..hygiene.azure import AzureHygiene

            graph = AzureHygiene()
            subscription = scope.split("/")[2]

            def lister(rtype: str, rscope: str) -> list[str]:
                query = (
                    f"Resources | where type =~ '{rtype}' and id startswith '{rscope}' "
                    "| project id | order by id asc"
                )
                return [row["id"] for row in graph._query(subscription, query)]

            self._lister = lister
        return sorted(self._lister(resource_type, scope))

    def _fetch_one(
        self, spec: MetricSpec, resource_id: str, start: datetime, end: datetime
    ) -> Series:
        if self._client is None:
            self._client = _default_client()
        sel = spec.selector
        api_name, attribute = _AGGREGATIONS[str(sel.get("aggregation", "average")).lower()]

        kwargs = {
            "metric_names": [sel["metric"]],
            "timespan": (start, end),
            "granularity": timedelta(seconds=spec.period_seconds),
            "aggregations": [api_name],
        }
        if sel.get("namespace"):
            kwargs["metric_namespace"] = sel["namespace"]
        if sel.get("filter"):
            # A dimension filter, such as state eq 'Failed'. It leaves one series to read.
            kwargs["filter"] = sel["filter"]
        response = self._client.query_resource(resource_id, **kwargs)

        points: list[Point] = []
        unit = ""
        for metric in response.metrics:
            unit = str(getattr(metric, "unit", "") or "")
            for timeseries in metric.timeseries[:1]:  # no dimension split, so one series
                for item in timeseries.data:
                    value = getattr(item, attribute, None)
                    if value is None:
                        continue  # gap
                    points.append(Point(_aware(item.timestamp), float(value)))
        points.sort(key=lambda p: p.ts)

        subscription = re.search(r"/subscriptions/([^/]+)", resource_id, re.IGNORECASE)
        return Series(
            provider="azure",
            resource=resource_id.rstrip("/").rsplit("/", 1)[-1],
            metric=sel["metric"],
            unit="" if unit.lower() == "unspecified" else unit,
            scope=subscription.group(1) if subscription else "azure",
            points=points,
            console_url=f"https://portal.azure.com/#@/resource{resource_id}/metrics",
        )

    def events(
        self, spec: MetricSpec, series: Series, start: datetime, end: datetime, limit: int
    ) -> list[AuditEvent]:
        """The rows a log-query metric counted between start and end, newest first. The same
        query, keeping who, what and which resource (Activity Log column names; a table
        without them gives empty values)."""
        sel = spec.selector
        if "workspace_id" not in sel:
            raise ValueError(f"{spec.name} is not a log query")
        if self._logs_client is None:
            self._logs_client = _default_client("logs")
        query = (
            f"{sel['query'].strip()}\n"
            '| extend actor_ = tostring(column_ifexists("Caller", "")), '
            'action_ = tostring(column_ifexists("OperationNameValue", "")), '
            'target_ = tostring(column_ifexists("_ResourceId", ""))\n'
            f"| top {int(limit) + 1} by TimeGenerated desc\n"
            "| project TimeGenerated, actor_, action_, target_"
        )
        response = self._query(sel["workspace_id"], query, start, end)
        events = []
        for table in response.tables[:1]:
            columns = [getattr(c, "name", c) for c in table.columns]
            at = {
                name: columns.index(name)
                for name in ("TimeGenerated", "actor_", "action_", "target_")
            }
            for row in table.rows:
                events.append(
                    AuditEvent(
                        time=_aware(row[at["TimeGenerated"]]),
                        actor=str(row[at["actor_"]] or "unknown"),
                        action=str(row[at["action_"]] or "?"),
                        target=str(row[at["target_"]] or ""),
                    )
                )
        return events

    def _query(self, workspace: str, query: str, start: datetime, end: datetime):
        if workspace.startswith("/"):
            # A full resource ID: known before the workspace exists, so the config never waits on it.
            response = self._logs_client.query_resource(workspace, query, timespan=(start, end))
        else:
            response = self._logs_client.query_workspace(workspace, query, timespan=(start, end))
        if getattr(response, "partial_error", None) is not None or not hasattr(response, "tables"):
            raise RuntimeError(
                f"log query returned an error: {getattr(response, 'partial_error', response)}"
            )
        return response

    def _fetch_logs(self, spec: MetricSpec, start: datetime, end: datetime) -> Series:
        if self._logs_client is None:
            self._logs_client = _default_client("logs")
        sel = spec.selector
        # The config gives the rows to count; the count per period is added here, so every
        # query returns the same two columns.
        query = (
            f"{sel['query'].strip()}\n"
            f"| summarize value = count() by bin(TimeGenerated, {spec.period_seconds}s)"
        )
        workspace = sel["workspace_id"]
        response = self._query(workspace, query, start, end)

        points: list[Point] = []
        for table in response.tables[:1]:
            columns = [getattr(c, "name", c) for c in table.columns]
            ts_at, value_at = columns.index("TimeGenerated"), columns.index("value")
            for row in table.rows:
                points.append(Point(_aware(row[ts_at]), float(row[value_at])))
        points.sort(key=lambda p: p.ts)
        subscription = re.search(r"/subscriptions/([^/]+)", workspace, re.IGNORECASE)
        return Series(
            provider="azure",
            resource=spec.name,
            metric="log query",
            unit="events",
            scope=subscription.group(1) if subscription else workspace,
            points=points,
            console_url=None,
        )
