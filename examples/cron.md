# Run from cron

The simplest setup: a laptop or VM with read-only cloud credentials.

## Install

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[all]"      # or just .[aws], .[azure], .[gcp]
cp config/config.example.yaml config/config.yaml
echo "SLACK_WEBHOOK_URL=<your Slack webhook URL>" > .env
```

## Try it first

```bash
.venv/bin/anomaly-alerts --config config/config.yaml --dry-run --verbose
```

`--dry-run` prints the exact Slack payloads and does not post or write state.

## Schedule

Every 5 minutes, matching the default `period`:

```cron
*/5 * * * * cd /opt/slack-script && .venv/bin/anomaly-alerts --config config/config.yaml >> /var/log/anomaly-alerts.log 2>&1
```

- The job reads `.env` from the working directory, so `cd` into the project first.
- The state file (`.state/alerts.json` by default) is relative to the working directory. Keep it on a disk that survives reboots so the cooldown holds, or set `state.path` to an `s3://bucket/key` or Azure blob URL.
- Exit codes: `0` ok, `1` a fetch or Slack post failed, `2` bad config or setup.
- Optional: set `HEALTHCHECK_URL` in `.env` to a dead-man's-switch check (such as healthchecks.io). Each run pings it, so you hear about it when the machine or cron stops.

## Routine reports

Add these next to the anomaly job so a quiet channel still shows the tool is alive:

```cron
0 */6 * * *  cd /opt/slack-script && .venv/bin/anomaly-alerts routine --kind heartbeat --config config/config.yaml >> /var/log/anomaly-alerts.log 2>&1
0 9 * * *    cd /opt/slack-script && .venv/bin/anomaly-alerts routine --kind digest --config config/config.yaml >> /var/log/anomaly-alerts.log 2>&1
30 9 * * *   cd /opt/slack-script && .venv/bin/anomaly-alerts routine --kind cost --config config/config.yaml >> /var/log/anomaly-alerts.log 2>&1
45 9 * * 1   cd /opt/slack-script && .venv/bin/anomaly-alerts routine --kind hygiene --config config/config.yaml >> /var/log/anomaly-alerts.log 2>&1
55 9 * * 1   cd /opt/slack-script && .venv/bin/anomaly-alerts routine --kind weekly --config config/config.yaml >> /var/log/anomaly-alerts.log 2>&1
```

- Heartbeat every 6 hours, digest and cost once a day, hygiene and weekly on Mondays. Cron uses the machine's local time zone.
- Set `SLACK_ROUTINE_WEBHOOK_URL` in `.env` to send them to their own channel.
- The cost and weekly reports need a `cost` section in the config, and the hygiene report a `hygiene` section, plus the read access each one names (see the README).
- The weekly report reads the alert job's state, so give both the same `state.path`.

## Slack threads and reactions

With only a webhook, every alert is a new message. Add a bot token to make each alert a thread that follows up and resolves, and to read the :eyes: and :no_bell: reactions. Create the app with [slack-app.md](slack-app.md), then:

```bash
echo "SLACK_BOT_TOKEN=<xoxb-...>" >> .env
```

and set `slack.alert_threads` in the config (channel ID and `bot_token_env: SLACK_BOT_TOKEN`).
