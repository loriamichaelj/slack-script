"""One run: fetch, detect, dedup, enrich, post. Cloud-agnostic from the Series onward."""

from __future__ import annotations

import fnmatch
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from . import actions
from .config import Config
from .detectors.guards import evaluate
from .models import CRITICAL, SEVERITY_RANK, Anomaly, MetricSpec, Point, Series, series_name
from .providers import ProviderPool
from .providers.base import transient
from .slack import blocks
from .slack.client import SlackError
from .slack.threads import (
    ACK,
    MUTE,
    RESOLVE_AFTER,
    AlertThreads,
    escalated,
    group_payload,
    resolved_line,
    summary_line,
)
from .state import StateStore

log = logging.getLogger(__name__)

RECENT_POINTS = 12
EVENTS_SHOWN = 5  # audit entries listed in an alert; more are counted, not listed
# A busy or unreachable cloud API fails the run only once the same metric has failed this many
# runs in a row (15 minutes at a 5 minute schedule). One busy moment is not worth an alert.
FAILED_RUNS_BEFORE_ERROR = 3


@dataclass
class RunResult:
    fetched: int = 0
    fetch_errors: int = 0
    fetch_errors_tolerated: int = 0  # transient, and not yet FAILED_RUNS_BEFORE_ERROR in a row
    anomalies: int = 0
    in_cooldown: int = 0
    over_limit: int = 0
    posted: int = 0
    post_errors: int = 0
    resolved: int = 0
    silenced: int = 0

    @property
    def ok(self) -> bool:
        return self.fetch_errors == self.fetch_errors_tolerated and self.post_errors == 0


def floor_ts(dt: datetime, period_seconds: int) -> datetime:
    epoch = dt.timestamp()
    return datetime.fromtimestamp(epoch - epoch % period_seconds, UTC)


def clean_points(
    points: list[Point], spec: MetricSpec, start: datetime, now: datetime
) -> list[Point]:
    """Drop incomplete and out-of-range periods, de-duplicate, and optionally zero-fill gaps."""
    period = timedelta(seconds=spec.period_seconds)
    by_ts: dict[datetime, float] = {}
    for p in points:
        ts = floor_ts(p.ts, spec.period_seconds)
        if ts >= start and ts + period <= now:  # the newest period may still be filling in
            by_ts[ts] = p.value

    if spec.fill_missing == "zero":
        last = floor_ts(now, spec.period_seconds) - period
        count = int((last - start) / period) + 1
        return [Point(start + i * period, by_ts.get(start + i * period, 0.0)) for i in range(count)]
    return [Point(ts, by_ts[ts]) for ts in sorted(by_ts)]


def _detect(
    spec: MetricSpec, series: Series, points: list[Point], start: datetime, now: datetime
) -> Anomaly | None:
    expected = int(
        (floor_ts(now, spec.period_seconds) - start) / timedelta(seconds=spec.period_seconds)
    )
    if spec.fill_missing == "drop" and expected and len(points) < expected / 2:
        log.warning(
            "%s: data gap, only %d of about %d expected points (set fill_missing: zero "
            "if a missing period means zero)",
            series_name(spec, series),
            len(points),
            expected,
        )
    seasonal = seasonal_baseline(points, spec) if spec.baseline == "seasonal" else None
    detection = evaluate([p.value for p in points], spec, seasonal)
    if detection is None:
        return None
    end = len(points) - detection.ago
    window = points[end - spec.sustained_points : end]
    return Anomaly(
        spec=spec,
        series=series,
        detection=detection,
        window_start=window[0].ts,
        window_end=window[-1].ts + timedelta(seconds=spec.period_seconds),
        recent=[p.value for p in points[-RECENT_POINTS:]],
    )


SEASON = timedelta(days=7)
SEASON_SLACK = 6  # periods either side of the same time in an earlier week


def seasonal_baseline(points: list[Point], spec: MetricSpec) -> list[float]:
    """The values at the same time of week as the newest point, in each of the earlier
    `seasons` weeks, give or take SEASON_SLACK periods."""
    if not points:
        return []
    newest = points[-1].ts
    slack = timedelta(seconds=spec.period_seconds * SEASON_SLACK)
    values = []
    for k in range(1, spec.seasons + 1):
        center = newest - k * SEASON
        values += [p.value for p in points if abs(p.ts - center) <= slack]
    return values


@dataclass
class MetricOutcome:
    """What one metric produced in a scan: a series (and maybe an anomaly), or an error."""

    spec: MetricSpec
    series: Series | None = None
    anomaly: Anomaly | None = None
    error: str | None = None
    transient: bool = False  # the error was the cloud being busy or unreachable for a moment
    values: list[float] = field(default_factory=list)  # cleaned, oldest first


def due(spec: MetricSpec, now: datetime, run_every_seconds: int) -> bool:
    """Whether an alert run reads this metric now: every run, or with `every`, only the first
    run after each boundary. Reading less often is what saves money where reads are billed."""
    if not spec.every_seconds:
        return True
    since = (now - floor_ts(now, spec.every_seconds)).total_seconds()
    return since < run_every_seconds


def scan(
    config: Config,
    pool: ProviderPool,
    now: datetime,
    only: str | None = None,
    *,
    due_only: bool = False,
) -> list[MetricOutcome]:
    """Fetch and test every configured metric. Shared by anomaly runs and routine reports;
    alert runs pass due_only to skip the metrics that are read less often."""
    outcomes = []
    for spec in config.metrics:
        if only and spec.provider != only:
            continue
        if due_only and not due(spec, now, config.run_every_seconds):
            continue
        start = floor_ts(now - timedelta(seconds=spec.lookback_seconds), spec.period_seconds)
        try:
            fetched = pool.get(spec.provider).fetch(spec, start, now)
        except Exception as exc:  # one bad metric must not stop the others
            busy = transient(exc)
            log.log(
                logging.WARNING if busy else logging.ERROR,
                "%s: fetch failed%s: %s: %s",
                spec.name,
                " (cloud busy or unreachable)" if busy else "",
                type(exc).__name__,
                exc,
            )
            outcomes.append(
                MetricOutcome(spec, error=f"{type(exc).__name__}: {exc}", transient=busy)
            )
            continue
        # A metric split by group_by comes back as several series, each tested on its own.
        for series in fetched if isinstance(fetched, list) else [fetched]:
            log.debug("%s: fetched %d points", series_name(spec, series), len(series.points))
            points = clean_points(series.points, spec, start, now)
            outcomes.append(
                MetricOutcome(
                    spec,
                    series=series,
                    anomaly=_detect(spec, series, points, start, now),
                    values=[p.value for p in points],
                )
            )
    return outcomes


def run(
    config: Config,
    pool: ProviderPool,
    rules: list[actions.Rule],
    state: StateStore,
    post: Callable[[dict], None],
    now: datetime | None = None,
    *,
    dry_run: bool = False,
    only: str | None = None,
    threads: AlertThreads | None = None,
) -> RunResult:
    """One alert pass. With threads (the bot token), each alert is a thread that is followed up
    and resolved; without, each alert is a new webhook message."""
    now = now or datetime.now(UTC)
    result = RunResult()
    found: list[Anomaly] = []
    scanned: set[str] = set()  # series fetched this run, by fingerprint without the direction

    for outcome in scan(config, pool, now, only, due_only=True):
        if outcome.series is None:
            result.fetch_errors += 1
            streak = state.fetch_failed(outcome.spec.name, now)
            if outcome.transient and streak < FAILED_RUNS_BEFORE_ERROR:
                result.fetch_errors_tolerated += 1
            elif outcome.transient:
                log.error("%s: fetch failed %d runs in a row", outcome.spec.name, streak)
            continue
        state.fetch_ok(outcome.spec.name)
        result.fetched += 1
        s = outcome.series
        scanned.add(f"{s.provider}|{s.scope}|{s.resource}|{s.metric}")
        if outcome.anomaly:
            found.append(outcome.anomaly)
    result.anomalies = len(found)
    firing = {a.fingerprint for a in found}
    for anomaly in found:
        state.still_firing(anomaly.fingerprint)  # an open thread stays open while it fires

    if threads is not None and not dry_run:
        _read_reactions(threads, state, now)
    held = [
        a
        for a in found
        if silenced_by(series_name(a.spec, a.series), config.silences, now)
        or state.muted(a.fingerprint, now)
    ]
    result.silenced = len(held)
    for anomaly in held:
        log.info("%s: silenced", series_name(anomaly.spec, anomaly.series))
    found = [a for a in found if a not in held]

    fresh = []
    for anomaly in found:
        if state.allow(anomaly.fingerprint, anomaly.severity, now):
            fresh.append(anomaly)
        else:
            result.in_cooldown += 1
    fresh.sort(key=lambda a: (-SEVERITY_RANK[a.severity], -abs(a.detection.score)))

    cap = config.slack.max_alerts_per_run
    to_send, held_back = fresh[:cap], fresh[cap:]
    result.over_limit = len(held_back)

    for anomaly in to_send:
        if anomaly.spec.events:
            _attach_events(pool, anomaly)
            anomaly.expected = expected_by(anomaly, config.expected_actors)

    threaded = threads is not None and not dry_run
    payloads = {
        a.fingerprint: blocks.build_payload(a, actions.steps_for(a, rules)) for a in to_send
    }
    mention = config.slack.critical_mention
    if mention:
        for a in to_send:
            # A new critical alert mentions; an open thread mentions only when it escalates.
            if (
                a.severity == CRITICAL
                and not a.expected
                and not (threaded and state.thread(a.fingerprint))
            ):
                payloads[a.fingerprint] = blocks.with_mention(payloads[a.fingerprint], mention)
    # New alerts that fire together usually share a cause, so two or more go out as one group.
    new = [a for a in to_send if threaded and state.thread(a.fingerprint) is None]
    grouped = new if len(new) >= 2 else []
    sent = _send_group(threads, state, grouped, payloads, post, now) if grouped else {}

    for anomaly in to_send:
        payload = payloads[anomaly.fingerprint]
        name = series_name(anomaly.spec, anomaly.series)
        try:
            if anomaly in grouped:
                if not sent[anomaly.fingerprint]:  # sent above; a failure was logged there
                    raise SlackError("bot and webhook both failed")
            elif threaded:
                _send_threaded(threads, state, anomaly, payload, post, now, mention)
            else:
                post(payload)
        except SlackError as exc:
            log.error("%s: could not post alert: %s", name, exc)
            result.post_errors += 1
            continue
        result.posted += 1
        if not dry_run:
            state.record(anomaly.fingerprint, anomaly.severity, now, name)

    if threads is not None and not dry_run:
        result.resolved = _resolve_quiet(threads, state, firing, scanned, now)

    if held_back:
        try:
            post(blocks.build_overflow_payload(len(held_back), cap))
        except SlackError as exc:
            log.error("could not post the suppressed-alerts notice: %s", exc)
            result.post_errors += 1

    if not dry_run:
        state.save(now)
    return result


def _attach_events(pool: ProviderPool, anomaly: Anomaly) -> None:
    """Look up the log entries behind an audit alert. A failed lookup only leaves them out:
    the alert still goes out."""
    name = series_name(anomaly.spec, anomaly.series)
    try:
        provider = pool.get(anomaly.spec.provider)
        found = provider.events(
            anomaly.spec, anomaly.series, anomaly.window_start, anomaly.window_end, EVENTS_SHOWN
        )
    except Exception as exc:
        log.warning("%s: could not look up its log entries: %s: %s", name, type(exc).__name__, exc)
        return
    anomaly.events = list(found)[:EVENTS_SHOWN]
    anomaly.more_events = len(found) > EVENTS_SHOWN
    log.info("%s: %d log entries found", name, len(anomaly.events))


MUTE_FOR = timedelta(hours=24)


def _read_reactions(threads: AlertThreads, state: StateStore, now: datetime) -> None:
    """Act on :eyes: (acknowledge) and :no_bell: (mute for 24 h) on open alerts. Reactions on
    a group's summary count for every alert in it. A Slack error, such as a missing
    reactions:read scope, skips this for the run; alerts are unaffected."""
    seen: dict[str, dict[str, list[str]]] = {}
    for fp, entry in list(state.open_threads().items()):
        found: dict[str, list[str]] = {}
        for ts in filter(None, (entry.get("ts"), entry.get("group"))):
            if ts not in seen:
                try:
                    seen[ts] = threads.reactions(ts)
                except SlackError as exc:
                    log.warning("could not read reactions, skipping them this run: %s", exc)
                    return
            for name, users in seen[ts].items():
                found.setdefault(name, []).extend(users)
        where = entry.get("group") or entry["ts"]
        try:
            if found.get(ACK) and not state.acked_by(fp):
                state.acknowledge(fp, found[ACK][0])
                threads.note(
                    where,
                    f":eyes: Acknowledged by <@{found[ACK][0]}>: no more reminders until it "
                    "resolves. An escalation to critical still posts.",
                )
            if found.get(MUTE) and not state.mute_applied(fp):
                state.mute(fp, now + MUTE_FOR, found[MUTE][0])
                threads.note(
                    where,
                    f":no_bell: Muted by <@{found[MUTE][0]}> for 24 h: nothing more posts about it until "
                    f"{blocks.when(now + MUTE_FOR)}.",
                )
        except SlackError as exc:
            log.warning("%s: could not note a reaction: %s", fp, exc)


def silenced_by(name: str, silences, now: datetime):
    """The silence that holds this alert now, if any."""
    lowered = name.lower()
    return next(
        (s for s in silences if s.until > now and fnmatch.fnmatchcase(lowered, s.match.lower())),
        None,
    )


def expected_by(anomaly: Anomaly, actors) -> str | None:
    """The labels of the expected actors, when every event behind the alert came from one of
    them. Unknown, unlisted or unread events keep the alert a normal one (ADR 9)."""
    if not actors or not anomaly.events or anomaly.more_events:
        return None
    labels = []
    for event in anomaly.events:
        who = event.actor.lower()
        label = next((a.label for a in actors if fnmatch.fnmatchcase(who, a.match.lower())), None)
        if label is None:
            return None
        if label not in labels:
            labels.append(label)
    return ", ".join(labels)


def _send_threaded(
    threads: AlertThreads,
    state: StateStore,
    anomaly: Anomaly,
    payload: dict,
    post: Callable[[dict], None],
    now: datetime,
    mention: str | None = None,
) -> None:
    """Open a thread, or follow up in the open one. If the bot fails, the webhook still alerts."""
    fp = anomaly.fingerprint
    open_thread = state.thread(fp)
    try:
        if open_thread is None:
            ts = threads.open(fp, payload)
            state.open_thread(fp, ts, payload, now)
        else:
            opened = datetime.fromisoformat(open_thread["opened"])
            was = open_thread.get("severity")
            group = open_thread.get("group")
            up = escalated(was, anomaly.severity) and not anomaly.expected
            threads.follow_up(
                fp,
                open_thread["ts"],
                anomaly,
                payload,
                opened,
                now,
                up,
                group,
                mention if up else None,
                quiet=bool(open_thread.get("acked_by")) and not up,
            )
            state.update_thread(fp, payload, line=summary_line(anomaly))
            if group:
                state.record(fp, anomaly.severity, now)  # the summary shows the new severity
                _refresh_group(threads, state, group)
    except SlackError as exc:
        log.warning(
            "%s: bot post failed (%s); posting to the webhook instead",
            series_name(anomaly.spec, anomaly.series),
            exc,
        )
        post(payload)


def _send_group(
    threads: AlertThreads,
    state: StateStore,
    anomalies: list[Anomaly],
    payloads: dict[str, dict],
    post: Callable[[dict], None],
    now: datetime,
) -> dict[str, bool]:
    """A summary in the channel, then each alert's details in its thread. If the bot fails,
    each alert still goes to the webhook on its own. Returns whether each alert got out."""
    lines = {a.fingerprint: summary_line(a) for a in anomalies}
    members = [
        {"ts": "new", "line": lines[a.fingerprint], "severity": a.severity} for a in anomalies
    ]
    sent: dict[str, bool] = {}

    def webhook(anomaly: Anomaly) -> bool:
        try:
            post(payloads[anomaly.fingerprint])
            return True
        except SlackError as exc:
            log.error(
                "%s: could not post alert: %s", series_name(anomaly.spec, anomaly.series), exc
            )
            return False

    try:
        group = threads.open_group(group_payload(members))
    except SlackError as exc:
        log.warning("could not post the group summary (%s); posting each alert to the webhook", exc)
        return {a.fingerprint: webhook(a) for a in anomalies}
    for anomaly in anomalies:
        fp = anomaly.fingerprint
        try:
            ts = threads.add_to_group(group, payloads[fp])
        except SlackError as exc:
            log.warning(
                "%s: could not add to its group (%s); posting to the webhook",
                series_name(anomaly.spec, anomaly.series),
                exc,
            )
            sent[fp] = webhook(anomaly)
            continue
        state.open_thread(fp, ts, payloads[fp], now, group=group, line=lines[fp])
        state.record(fp, anomaly.severity, now, series_name(anomaly.spec, anomaly.series))
        sent[fp] = True
    return sent


def _refresh_group(threads: AlertThreads, state: StateStore, group: str) -> None:
    try:
        threads.update_group(group, group_payload(state.group_members(group)))
    except SlackError as exc:
        log.warning("could not update a group summary: %s", exc)


def _resolve_quiet(
    threads: AlertThreads, state: StateStore, firing: set[str], scanned: set[str], now: datetime
) -> int:
    """Close the threads whose metric was read this run and has been quiet long enough. A
    metric that could not be read says nothing either way, so its thread stays open."""
    resolved = 0
    for fp, entry in list(state.open_threads().items()):
        if fp in firing or fp.rsplit("|", 1)[0] not in scanned:
            continue
        if state.quiet_run(fp) < RESOLVE_AFTER:
            continue
        group = entry.get("group")
        try:
            opened = datetime.fromisoformat(entry["opened"])
            threads.resolve(fp, entry["ts"], entry.get("payload") or {}, opened, now, group)
        except (SlackError, KeyError, ValueError) as exc:
            log.warning("%s: could not mark resolved: %s", fp, exc)
            continue
        state.close_thread(
            fp, resolved_line(entry.get("line", ""), opened, now) if group else None, now
        )
        if group:
            _refresh_group(threads, state, group)
        resolved += 1
    return resolved
