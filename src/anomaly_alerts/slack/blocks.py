"""Build Slack Block Kit payloads. Pure functions: no network, easy to test."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC

from ..detectors import DETECTORS, needs_baseline
from ..models import SPIKE, Anomaly, series_name

COLORS = {"critical": "#d1242f", "warning": "#d4a72c", "ok": "#2da44e", "expected": "#8c959f"}
PROVIDER_LABELS = {"aws": "AWS", "azure": "Azure", "gcp": "GCP"}
_BARS = "▁▂▃▄▅▆▇█"


@dataclass(frozen=True)
class Report:
    """A routine report before it is wrapped for Slack: its title, how bad it is, and its body.

    The same parts make the report one cloud posts alone, and that cloud's section when the
    clouds share one message (see shared.py).
    """

    name: str  # "Heartbeat", "Health digest" or "Cost report"
    label: str  # "OK", "DEGRADED", "SPIKE", ...
    level: str  # "ok", "warning" or "critical": picks the colour and the icon
    body: list[dict]  # the blocks under the title
    text: str  # plain-text fallback for notifications
    detail: str = ""  # what it covers, such as the day a cost report is for
    incomplete: bool = False  # some of it could not be fetched, so a later run may fill it in

    @property
    def title(self) -> str:
        return f"{self.name}{f' for {self.detail}' if self.detail else ''}: {self.label}"

    def payload(self, now) -> dict:
        """The message one cloud posts to a webhook on its own."""
        blocks = [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{self.title}*"}},
            *self.body,
        ]
        blocks.append(
            {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Run {when(now)}"}]}
        )
        return {"text": self.text, "attachments": [{"color": COLORS[self.level], "blocks": blocks}]}


def esc(text: str) -> str:
    """Escape the three characters Slack treats as control characters in mrkdwn."""
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt(value: float) -> str:
    if value == 0:
        return "0"
    magnitude = abs(value)
    if magnitude >= 1000:
        return f"{value:,.0f}"
    text = f"{value:.2f}" if magnitude >= 1 else f"{value:.3g}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def sparkline(values: list[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    if hi == lo:
        return _BARS[0] * len(values)
    return "".join(_BARS[min(7, int((v - lo) / (hi - lo) * 8))] for v in values)


def _stamp(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M")


def when(dt) -> str:
    """A time Slack shows in each reader's own time zone, with UTC as the fallback text."""
    return f"<!date^{int(dt.timestamp())}^{{date_short_pretty}} at {{time}}|{_stamp(dt)} UTC>"


def duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h" + (f" {rest} min" if rest else "")


def change_text(
    observed: float, center: float, direction: str, fixed_limit: bool, unit: str = ""
) -> str:
    """How far a value moved, in words people read at a glance: 14× usual, -60% vs usual."""
    gap = observed - center
    if fixed_limit:
        side = "above" if gap > 0 else "below"
        return f"{fmt(abs(gap))}{unit} {side} the limit"
    if center == 0:
        return f"{'+' if gap > 0 else ''}{fmt(gap)}{unit} from 0"
    ratio = observed / center
    if direction == SPIKE and ratio >= 2:
        return f"{ratio:.0f}× usual" if ratio >= 10 else f"{ratio:.1f}× usual"
    return f"{gap / abs(center) * 100:+.0f}% vs usual"


_SEVERITY_ICONS = {"critical": ":red_circle:", "warning": ":large_orange_circle:"}


def build_payload(anomaly: Anomaly, steps: list[str]) -> dict:
    """One alert: a header that says what and how bad, the numbers in a grid, then what to do.

    The header sits above the coloured attachment, so the severity reads first in the channel
    and in the notification; the colour bar runs down the details.
    """
    det, spec, series = anomaly.detection, anomaly.spec, anomaly.series
    module = DETECTORS[spec.detector]
    fixed_limit = not needs_baseline(spec.detector)
    provider = PROVIDER_LABELS.get(series.provider, series.provider)
    severity = anomaly.severity.upper()
    arrow = "↑" if det.direction == SPIKE else "↓"
    unit = f" {esc(series.unit)}" if series.unit else ""
    period = spec.period_seconds
    name = series_name(spec, series)

    icon = _SEVERITY_ICONS.get(anomaly.severity, ":red_circle:")
    header = f"{icon} {severity} · {name}"
    if anomaly.expected:
        severity = "EXPECTED"
        header = f":information_source: EXPECTED · {name}"
    parts = [provider, series.metric, series.resource]
    if series.scope and series.scope != series.resource:
        parts.append(series.scope)
    where = " · ".join(esc(x) for x in parts if x)
    usual_label = "Limit" if fixed_limit else f"Usual ({module.CENTER_LABEL})"
    lasting = duration(det.breaching * period)
    fields = [
        f"*Now*\n{arrow} {fmt(det.observed)}{unit}",
        f"*{usual_label}*\n{fmt(det.center)}{unit}",
        f"*Change*\n{change_text(det.observed, det.center, det.direction, fixed_limit, unit)}",
        f"*Lasting*\n{lasting}" + (f" ({det.breaching} periods)" if det.breaching > 1 else ""),
        f"*Started*\n{when(anomaly.window_start)}",
        f"*Period*\n{duration(period)}",
    ]
    detail = [
        {"type": "context", "elements": [{"type": "mrkdwn", "text": where}]},
        *(
            [
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": f":information_source: Expected change, by {esc(anomaly.expected)}",
                        }
                    ],
                }
            ]
            if anomaly.expected
            else []
        ),
        {"type": "section", "fields": [{"type": "mrkdwn", "text": f} for f in fields]},
    ]
    if anomaly.recent:
        span = duration(len(anomaly.recent) * period)
        detail.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Last {span}*  `{sparkline(anomaly.recent)}`"},
            }
        )
    if anomaly.events is not None:
        detail.append({"type": "section", "text": {"type": "mrkdwn", "text": events_text(anomaly)}})
    detail.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*What to check*\n"
                + "\n".join(f"{i}. {esc(step)}" for i, step in enumerate(steps, 1)),
            },
        }
    )
    buttons = []
    if series.console_url:
        buttons.append(_button("Open in console", series.console_url))
    if spec.runbook:
        buttons.append(_button("Runbook", spec.runbook))
    if buttons:
        detail.append({"type": "actions", "elements": buttons})
    how = (
        f"Detector: {spec.detector}"
        + (
            ""
            if fixed_limit
            else f" ({module.SCORE_LABEL} {det.score:+.1f}, threshold {fmt(spec.threshold)})"
        )
        + f" · Window {_stamp(anomaly.window_start)} to {_stamp(anomaly.window_end)} UTC"
    )
    detail.append({"type": "context", "elements": [{"type": "mrkdwn", "text": how}]})

    fallback = (
        f"[{severity}] {provider} {name} {series.metric}: "
        f"{fmt(det.observed)} vs {'limit' if fixed_limit else 'baseline'} {fmt(det.center)}"
    )
    return {
        "text": fallback,
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": header[:150], "emoji": True}}
        ],
        "attachments": [
            {
                "color": COLORS["expected"]
                if anomaly.expected
                else COLORS.get(anomaly.severity, COLORS["critical"]),
                "blocks": detail,
            }
        ],
    }


def with_mention(payload: dict, mention: str) -> dict:
    """The payload with a mention under its header, where Slack notifies on it."""
    note = {"type": "section", "text": {"type": "mrkdwn", "text": f"{mention} Critical alert"}}
    blocks_ = list(payload.get("blocks") or [])
    return {
        **payload,
        "text": f"{mention} {payload.get('text', '')}",
        "blocks": blocks_[:1] + [note] + blocks_[1:],
    }


def events_text(anomaly: Anomaly) -> str:
    """The *What happened* section: who did what, from the log entries behind an audit alert."""
    if not anomaly.events:
        return "*What happened*\nNo matching log entries found yet. Entries can take a few minutes to arrive."
    lines = []
    for event in anomaly.events:
        target = f" on `{esc(_short(event.target, 90))}`" if event.target else ""
        lines.append(
            f"`{event.time.astimezone(UTC):%H:%M}` *{esc(event.actor)}* {esc(_short(event.action, 80))}{target}"
        )
    if anomaly.more_events:
        lines.append("_and more in the logs_")
    return ("*What happened* (UTC)\n" + "\n".join(lines))[:2900]


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else "…" + text[-(limit - 1) :]


def build_overflow_payload(count: int, cap: int) -> dict:
    noun = "anomaly" if count == 1 else "anomalies"
    return {"text": f"{count} more {noun} suppressed (limit of {cap} alerts per run)"}


def _ago(now, then) -> str:
    minutes = max(0, int((now - then).total_seconds() // 60))
    if minutes < 1:
        return "under a minute ago"
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 48 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} days ago"


def _listing(items: list[str], limit: int = 10) -> str:
    shown = items[:limit]
    extra = f" and {len(items) - len(shown)} more" if len(items) > len(shown) else ""
    return ", ".join(shown) + extra


def _alert_job_text(now, last_run, alerted_24h: int) -> str:
    if last_run is None:
        return "no run recorded yet"
    alerted = "anomaly" if alerted_24h == 1 else "anomalies"
    return f"last run *{_ago(now, last_run)}* | *{alerted_24h}* {alerted} alerted in the last 24 h"


def build_heartbeat_payload(now, **kwargs) -> dict:
    return build_heartbeat_report(now, **kwargs).payload(now)


def build_heartbeat_report(
    now,
    *,
    checked: int,
    total: int,
    flagged: list[tuple[str, str, str]],
    failed: list[str],
    clouds: dict[str, tuple[int, int]] | None = None,
    alert_jobs: dict[str | None, tuple] | None = None,
    silences: list[tuple] | None = None,
) -> Report:
    """Routine "still alive" message. Lists metrics by name only, never error text.

    flagged holds (name, provider, severity) for each current anomaly, worst first.
    clouds maps each provider to (fetched, total). alert_jobs maps each cloud to (when its
    alert job last saved its state or None if it never has, anomalies alerted in 24 h). The
    key None means one unnamed job, shown as a single line.
    """
    degraded = bool(failed)
    status = "DEGRADED" if degraded else "OK"
    anomalies = len(flagged)
    noun = "anomaly" if anomalies == 1 else "anomalies"
    errors = f"{len(failed)} fetch error{'' if len(failed) == 1 else 's'}"
    fields = [
        f"*Metrics checked*\n{checked} of {total}",
        f"*Anomalies now*\n{anomalies}",
        f"*Fetch errors*\n{len(failed)}",
    ]
    if clouds:
        fields.append(
            "*By cloud*\n"
            + " · ".join(f"{PROVIDER_LABELS.get(p, p)} {ok}/{n}" for p, (ok, n) in clouds.items())
        )
    body = [_fields(fields)]
    if flagged:
        items = [
            f"{_DIGEST_ICONS.get(sev, '')} `{esc(name)}` ({PROVIDER_LABELS.get(p, p)})".lstrip()
            for name, p, sev in flagged
        ]
        body.append(_section(f"*Anomalies now*\n{_listing(items)}"))
    if failed:
        body.append(
            _section(f"*Could not fetch*\n{_listing([f'`{esc(name)}`' for name in failed])}")
        )
    if silences:
        lines = [
            f":no_bell: `{esc(match)}` until {when(until)} · {esc(reason)}"
            for match, until, reason in silences
        ]
        body.append(_section("*Silenced*\n" + _listing(lines)))
    jobs = alert_jobs or {None: (None, 0)}
    if list(jobs) == [None]:
        body.append(_context(f"Alert job: {_alert_job_text(now, *jobs[None])}"))
    else:
        lines = [
            f"{PROVIDER_LABELS.get(p, p)}: {_alert_job_text(now, *job)}" for p, job in jobs.items()
        ]
        body.append(_section("*Alert jobs*\n" + "\n".join(lines)))

    fallback = (
        f"Heartbeat {status}: {checked}/{total} metrics checked, {anomalies} {noun}, {errors}"
    )
    return Report("Heartbeat", status, "warning" if degraded else "ok", body, fallback)


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}


def _fields(items: list[str]) -> dict:
    """A two-column grid; Slack allows 10 fields of 2,000 characters each."""
    return {"type": "section", "fields": [{"type": "mrkdwn", "text": t[:1900]} for t in items[:10]]}


def _context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:2900]}]}


# Digest rows are routine.DigestRow; only their attributes are used here, so no import.
_DIGEST_ICONS = {
    "critical": ":red_circle:",
    "warning": ":large_orange_circle:",
    "failed": ":warning:",
    "learning": ":hourglass_flowing_sand:",
    "ok": ":large_green_circle:",
}
_DIGEST_COUNT_LABELS = (
    ("critical", "critical"),
    ("warning", "warning"),
    ("failed", "fetch error"),
    ("learning", "learning"),
    ("ok", "ok"),
)
MAX_DIGEST_ROWS = 100
_SECTION_LIMIT = 2900  # Slack rejects section text over 3000 characters


def _digest_line(row) -> str:
    icon = _DIGEST_ICONS[row.status]
    head = f"{icon} *{esc(row.name)}* ({PROVIDER_LABELS.get(row.provider, row.provider)})"
    if row.status == "failed":
        return f"{head}: could not fetch"  # never the error text: it can name ARNs or IDs
    unit = f" {esc(row.unit)}" if row.unit else ""
    latest = "no data" if row.latest is None else f"{fmt(row.latest)}{unit}"
    if row.status == "learning":
        return f"{head}: {latest}, {row.points} of {row.needed} points before a baseline"
    line = f"{head}: {latest} vs {row.center_label} {fmt(row.center)}{unit}"
    if row.recent:
        line += f" `{sparkline(list(row.recent))}`"
    return line


def _chunk(lines: list[str]) -> list[str]:
    chunks, current = [], ""
    for line in lines:
        if current and len(current) + 1 + len(line) > _SECTION_LIMIT:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def build_digest_payload(now, rows) -> dict:
    return build_digest_report(rows).payload(now)


def build_digest_report(rows) -> Report:
    """Routine per-metric health summary, worst first. Rows arrive already sorted."""
    counts = {key: sum(1 for r in rows if r.status == key) for key, _ in _DIGEST_COUNT_LABELS}
    if counts["critical"] or counts["warning"]:
        status, level = "ALERTING", "critical" if counts["critical"] else "warning"
    elif counts["failed"]:
        status, level = "DEGRADED", "warning"
    else:
        status, level = "OK", "ok"

    parts = []
    for key, label in _DIGEST_COUNT_LABELS:
        n = counts[key]
        if n:
            plural = "s" if label == "fetch error" and n != 1 else ""
            parts.append(f"{n} {label}{plural}")
    metric_noun = "metric" if len(rows) == 1 else "metrics"
    summary = f"*{len(rows)}* {metric_noun}" + "".join(f" | {part}" for part in parts)

    # A quiet limit check (an audit counter at zero) says nothing a count cannot, so those fold
    # into one line and the lines left are the ones worth reading.
    quiet = [r for r in rows if r.status == "ok" and getattr(r, "fixed_limit", False)]
    listed = [r for r in rows if r not in quiet]
    shown = listed[:MAX_DIGEST_ROWS]
    lines = [_digest_line(r) for r in shown]
    if len(listed) > len(shown):
        lines.append(f"_and {len(listed) - len(shown)} more_")

    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": summary}}]
    blocks += [{"type": "section", "text": {"type": "mrkdwn", "text": c}} for c in _chunk(lines)]
    if quiet:
        names = _listing([f"`{esc(r.name)}`" for r in quiet], limit=8)
        noun = "limit check" if len(quiet) == 1 else "limit checks"
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": f":white_check_mark: {len(quiet)} {noun} quiet: {names}"[:2900],
                    }
                ],
            }
        )
    fallback = f"Health digest {status}: {len(rows)} {metric_noun}" + "".join(
        f", {p}" for p in parts
    )
    return Report("Health digest", status, level, blocks, fallback)


def money(amount: float, currency: str) -> str:
    return f"{amount:,.2f} {esc(currency)}"


def _pct_text(pct: float | None) -> str:
    return "" if pct is None else f" ({pct:+.0f}%)"


def _cost_blocks(summary, show_day: bool = False) -> list[dict]:
    """One account: a line saying how it is, a grid of the numbers, and the top services."""
    provider = PROVIDER_LABELS.get(summary.provider, summary.provider)
    name = f"*{esc(summary.spec.name)}* ({provider})"
    if show_day:
        name += f" on {summary.day}"
    link = f" · <{summary.billing_url}|Billing console>" if summary.billing_url else ""
    if summary.total is None:
        return [
            _section(f":hourglass_flowing_sand: {name}: no cost data for {summary.day} yet{link}")
        ]
    icon = {"over": ":rotating_light:", "warn": ":warning:"}.get(summary.budget_state) or (
        ":chart_with_upwards_trend:"
        if summary.spike or summary.service_spikes
        else ":large_green_circle:"
    )
    cur = summary.currency
    fields = [f"*Day*\n*{money(summary.total, cur)}*{_pct_text(summary.change_pct)}"]
    if summary.baseline is not None:
        fields.append(f"*Daily average*\n{money(summary.baseline, cur)}")
    fields.append(f"*Month to date*\n{money(summary.month_to_date, cur)}")
    if summary.budget:
        budget = f"*Budget*\n{summary.budget_used_pct:.0f}% of {money(summary.budget, cur)}"
        if summary.projected is not None:
            budget += f", on pace for {money(summary.projected, cur)}"
        fields.append(budget)
    out = [_section(f"{icon} {name}{link}"), _fields(fields)]
    if summary.service_spikes:
        out.append(
            _section(
                ":chart_with_upwards_trend: *Jumped:* "
                + " · ".join(
                    f"{esc(x.service)} {money(x.amount, cur)}{_pct_text(x.change_pct)}"
                    for x in summary.service_spikes
                )
            )
        )
    small = []
    if summary.accounts:
        small.append(
            "Accounts: "
            + " · ".join(
                f"{esc(a.account)} {money(a.amount, cur)}{_pct_text(a.change_pct)}"
                for a in summary.accounts
            )
        )
    if summary.services:
        small.append(
            "Top services: "
            + " · ".join(
                f"{esc(x.service)} {money(x.amount, cur)}{_pct_text(x.change_pct)}"
                for x in summary.services
            )
        )
    if small:
        out.append(_context("\n".join(small)))
    return out


def build_cost_payload(now, summaries, failed) -> dict:
    return build_cost_report(summaries, failed).payload(now)


def build_cost_report(summaries, failed) -> Report:
    """Routine spend report. Failed accounts are named only, never with error text.

    Each account is reported for its own day, because billing data arrives later on some
    clouds. The day goes in the title when they all agree, and on each account when not.
    """
    days = sorted({s.day for s in summaries})
    when = f" for {days[0]}" if len(days) == 1 else ""
    detail = str(days[0]) if len(days) == 1 else ""
    spikes = sum(1 for s in summaries if s.spike or s.service_spikes)
    over = sum(1 for s in summaries if s.budget_state == "over")
    near = sum(1 for s in summaries if s.budget_state == "warn")
    if over:
        status, level = "OVER BUDGET", "critical"
    elif spikes:
        status, level = "SPIKE", "warning"
    elif near:
        status, level = "BUDGET WARNING", "warning"
    elif failed:
        status, level = "DEGRADED", "warning"
    else:
        status, level = "OK", "ok"

    blocks = []
    currencies = {s.currency for s in summaries if s.total is not None}
    if len(currencies) == 1 and len(summaries) > 1:
        total = sum(s.total for s in summaries if s.total is not None)
        own_days = " (each account on its own report day)" if len(days) > 1 else ""
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": f"Total: *{money(total, currencies.pop())}*{own_days}",
                },
            }
        )
    for summary in sorted(summaries, key=lambda s: (not s.flagged, s.spec.name)):
        blocks += _cost_blocks(summary, len(days) > 1)
    if failed:
        blocks.append(
            _section(
                "\n".join(
                    f":warning: *{esc(spec.name)}* ({PROVIDER_LABELS.get(spec.provider, spec.provider)}): could not fetch costs"
                    for spec in failed
                )
            )
        )
    parts = [
        f"{len(summaries) + len(failed)} account{'s' if len(summaries) + len(failed) != 1 else ''}"
    ]
    if over:
        parts.append(f"{over} over budget")
    if near:
        parts.append(f"{near} near budget")
    if spikes:
        parts.append(f"{spikes} spike{'s' if spikes != 1 else ''}")
    if failed:
        parts.append(f"{len(failed)} fetch error{'s' if len(failed) != 1 else ''}")
    fallback = f"Cost report{when} {status}: " + ", ".join(parts)
    return Report("Cost report", status, level, blocks, fallback, detail)


def build_weekly_report(history: list[dict], costs, failed: list[str], now) -> Report:
    """The last seven days: alerts sent, incidents and how long they stayed open, the noisiest
    alerts, and spend against the week before."""
    import statistics

    sent = sum(len(h["sent"]) for h in history)
    opened = [o for h in history for o, _ in h["incidents"] if (now - o).days < 7]
    lasted = [(r - o).total_seconds() for h in history for o, r in h["incidents"] if r is not None]
    still_open = sum(1 for h in history for _, r in h["incidents"] if r is None)
    fields = [
        f"*Alerts sent*\n{sent}",
        f"*Incidents opened*\n{len(opened)}",
        f"*Resolved*\n{len(lasted)}"
        + (f" (median {duration(statistics.median(lasted))})" if lasted else ""),
        f"*Still open*\n{still_open}",
    ]
    body = [_fields(fields)]
    noisy = sorted((h for h in history if h["sent"]), key=lambda h: (-len(h["sent"]), h["name"]))[
        :5
    ]
    if noisy:
        body.append(
            _section(
                "*Noisiest*\n" + "\n".join(f"`{esc(h['name'])}` × {len(h['sent'])}" for h in noisy)
            )
        )
    if costs:
        lines = []
        for c in costs:
            change = _pct_text(
                (c.this_week - c.last_week) / c.last_week * 100 if c.last_week else None
            )
            label = PROVIDER_LABELS.get(c.provider, c.provider)
            lines.append(
                f"*{esc(c.name)}* ({label}): {money(c.this_week, c.currency)} this week, "
                f"{money(c.last_week, c.currency)} the week before{change}"
            )
        body.append(_section("*Spend*\n" + "\n".join(lines)))
    if failed:
        body.append(_context("Could not fetch costs for: " + ", ".join(esc(n) for n in failed)))
    status = "DEGRADED" if failed else "OK"
    fallback = (
        f"Weekly summary: {sent} alert{'s' if sent != 1 else ''}, {len(opened)} incidents opened"
    )
    return Report("Weekly summary", status, "warning" if failed else "ok", body, fallback)


_HYGIENE_ICONS = {"warning": ":warning:", "info": ":information_source:"}
_HYGIENE_LABELS = {"aws": "AWS", "azure": "Azure", "gcp": "GCP", "domains": "domains"}


def build_hygiene_report(findings, checked: list[str], failed: list[str], days: int) -> Report:
    """Weekly hygiene findings, warnings first. Failed checks are named only."""
    warnings = sum(1 for f in findings if f.severity == "warning")
    if warnings:
        status, level = f"{warnings} TO REVIEW", "warning"
    elif failed:
        status, level = "DEGRADED", "warning"
    else:
        status, level = "OK", "ok"
    body = []
    ordered = sorted(findings, key=lambda f: (f.severity != "warning", f.check, f.subject))
    if ordered:
        lines = [
            f"{_HYGIENE_ICONS.get(f.severity, '')} *{esc(f.check)}* `{esc(f.subject)}`: {esc(f.detail)}"
            for f in ordered
        ]
        body += [_section(chunk) for chunk in _chunk(lines)[:10]]
    else:
        body.append(_section(":white_check_mark: Nothing to clean up."))
    done = ", ".join(_HYGIENE_LABELS.get(c, c) for c in checked) or "none"
    note = f"Checked: {done} · last {days} days · read-only, nothing is changed"
    if failed:
        note += " · could not check: " + ", ".join(_HYGIENE_LABELS.get(c, c) for c in failed)
    body.append(_context(note))
    fallback = (
        f"Hygiene report {status}: {len(findings)} finding{'s' if len(findings) != 1 else ''}"
    )
    return Report("Hygiene report", status, level, body, fallback)


def _button(label: str, url: str) -> dict:
    return {"type": "button", "text": {"type": "plain_text", "text": label}, "url": url}
