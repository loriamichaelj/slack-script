"""GCP hygiene from the Cloud Billing export: spend that only credits cover, and projects
whose only charges come from things that sit idle (keys, storage, DNS) with nothing running.

One query over the last `days` days, run in job_project like the cost report.
"""

from __future__ import annotations

from collections import defaultdict

from ..cost.gcp import MAX_BYTES_BILLED, TABLE_PATTERN
from . import INFO, WARNING, Finding

# Services that bill for something existing rather than running. A project whose only
# charges are these has had nothing running in it.
IDLE_SERVICES = {
    "Cloud Key Management Service (KMS)",
    "Cloud Storage",
    "Cloud DNS",
    "Secret Manager",
    "Artifact Registry",
    "Cloud Domains",
    "BigQuery",
    "Cloud Logging",
    "Cloud Monitoring",
}

_QUERY = """
SELECT
  project.id AS project,
  service.description AS service,
  SUM(cost) AS gross,
  SUM(cost) + SUM(IFNULL((SELECT SUM(c.amount) FROM UNNEST(credits) AS c), 0)) AS net
FROM `{table}`
WHERE usage_start_time >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
  AND DATE(_PARTITIONTIME) >= DATE_SUB(CURRENT_DATE(), INTERVAL @days + 1 DAY)
  AND project.id IS NOT NULL
GROUP BY project, service
"""


def _default_client(project: str):
    from google.cloud import bigquery

    return bigquery.Client(project=project)


def _job_config(days: int):
    from google.cloud import bigquery

    return bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("days", "INT64", days)],
        maximum_bytes_billed=MAX_BYTES_BILLED,
    )


def _money(amount: float) -> str:
    return f"${amount:,.2f}"


class GcpHygiene:
    def __init__(self, client_factory=_default_client, job_config=_job_config):
        self._factory = client_factory
        self._job_config = job_config

    def check(self, settings: dict, days: int, min_amount: float) -> list[Finding]:
        table = str(settings["billing_table"])
        if not TABLE_PATTERN.match(table):
            raise ValueError("billing_table must look like project.dataset.table")
        ignore = set(settings.get("ignore_projects") or [])
        client = self._factory(str(settings.get("job_project") or table.split(".")[0]))
        rows = client.query(_QUERY.format(table=table), job_config=self._job_config(days)).result()

        by_project: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
        for row in rows:
            by_project[row["project"]][row["service"] or "Other"] = (
                float(row["gross"]),
                float(row["net"]),
            )

        findings = []
        for project in sorted(by_project):
            if project in ignore:
                continue
            services = by_project[project]
            gross = sum(g for g, _ in services.values())
            net = sum(n for _, n in services.values())
            if gross < min_amount:
                continue
            charged = sorted(
                (s for s, (g, _) in services.items() if g > 0), key=lambda s: -services[s][0]
            )
            names = ", ".join(charged[:3])
            if charged and all(s in IDLE_SERVICES for s in charged):
                findings.append(
                    Finding(
                        "gcp",
                        "idle project",
                        project,
                        f"{_money(gross)} in {days} days, all from things that sit idle ({names}): nothing ran "
                        "there. Still needed?",
                        WARNING,
                    )
                )
            elif net <= gross * 0.05:
                findings.append(
                    Finding(
                        "gcp",
                        "credit-covered spend",
                        project,
                        f"credits cover {_money(gross)} of spend in {days} days ({names}); it becomes a real bill when "
                        "they run out",
                        INFO,
                    )
                )
        return findings
