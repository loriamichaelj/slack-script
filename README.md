# Multi-Cloud Anomaly Alerts

## Overview

Watches AWS, Azure and GCP and posts to Slack when something needs attention. It reads metrics and audit logs from each cloud's own monitoring, so it covers both how the services behave and what changes on the platform.

It runs on a schedule, checks each signal against what is normal or against a fixed limit, and alerts with the numbers and suggested next steps. Alerts follow up in a thread and close when the problem clears.

Scheduled reports sum up health and cost every day. Everything is deployed with Terraform and GitHub Actions, and kept within each cloud's free tiers as far as possible.

## Architecture

```mermaid
flowchart LR
    subgraph sources["Each cloud's own monitoring"]
        direction TB
        cw["AWS<br/>CloudWatch, CloudTrail metrics,<br/>Cost Explorer"]
        az["Azure<br/>Azure Monitor, Activity Log (KQL),<br/>Cost Management"]
        gm["GCP<br/>Cloud Monitoring (org metrics scope),<br/>billing export in BigQuery"]
    end

    subgraph app["anomaly-alerts (one image)"]
        direction TB
        prov["providers/<br/>cost/ hygiene/"]
        det["detectors/<br/>mad, zscore, ewma, iqr, threshold<br/>+ guards"]
        pipe["pipeline.py (run)<br/>routine.py (reports)"]
        act["actions.yaml<br/>next steps"]
        prov --> pipe
        pipe <--> det
        act --> pipe
    end

    subgraph hosts["Scheduled hosts (dev)"]
        direction TB
        lam["AWS Lambda<br/>EventBridge Scheduler"]
        aca["Azure Container Apps jobs"]
        crj["GCP Cloud Run jobs<br/>Cloud Scheduler"]
    end

    state[("state<br/>S3 / Blob / bucket mount<br/>cooldowns, threads, mutes")]
    slack["Slack<br/>alerts channel (webhook or threads)<br/>routine channel (one shared message)"]
    hc["healthchecks.io<br/>dead-man's switch"]

    hosts -- "starts on a schedule" --> app
    sources -- "read-only" --> prov
    pipe <--> state
    pipe -- "alerts, reports" --> slack
    slack -- "👀 ack / 🔕 mute reactions" --> pipe
    pipe -- "ping after each run" --> hc
```

```mermaid
flowchart LR
    pr["Pull request"] --> ci["ci tests · ci security · tf plan"]
    ci --> merge["Merge to dev"]
    merge --> apply["tf apply<br/>(changed roots; seed/org wait for approval)"]
    merge --> deploy["deploy aws/azure/gcp dev<br/>(build image, point jobs at it)"]
    apply --> deploy
    tag["Tag v*.*.*"] --> release["release publish<br/>(wheel, sdist, SHA256SUMS)"]
```

Each run is a short, stateless job. The cloud hosts it, starts it on a schedule and hands it the config and secrets. The job does the following:

1. **Fetch** every metric that is due from AWS, Azure or GCP. One failure doesn't stop the others.
2. **Detect** anomalies against a learned baseline (the hours just before, or the same time in past weeks) or against a fixed limit. Guards need a minimum number of points, a minimum absolute change and a breach that lasts.
3. **Deduplicate** against the saved state. A cooldown stops repeats, silences hold planned maintenance, and expected actors turn known changes grey.
4. **Enrich** each alert with its recent values, suggested actions, a runbook link and, for audit metrics, the log entries behind it.
5. **Post** to Slack, then save the state and ping the watchdog.

## Repository layout

| Path | What it holds |
| --- | --- |
| `src/anomaly_alerts/` | The app: `cli.py` (entry point), `pipeline.py` (alert run), `routine.py` (reports), `config.py`, `state.py` |
| `src/anomaly_alerts/providers/` | Metric readers for CloudWatch, Azure Monitor and Cloud Monitoring |
| `src/anomaly_alerts/detectors/` | `mad`, `zscore`, `ewma`, `iqr`, `threshold`, and the shared guards |
| `src/anomaly_alerts/cost/` | Spend per account for the cost and weekly reports |
| `src/anomaly_alerts/hygiene/` | Read-only checks for waste and risk, and domain expiry over RDAP |
| `src/anomaly_alerts/slack/` | Message blocks, webhook client, bot-token threads, shared routine message |
| `config/` | `config.example.yaml` (every option, commented) and `actions.yaml` (next steps per category) |
| `terraform/<cloud>/{seed,org,dev}` | Bootstrap, platform-wide audit and monitoring, and the running app, per cloud |
| `.github/` | Workflows, the Terraform root registry and the CI scripts. See [`.github/CICD.md`](.github/CICD.md) |
| `examples/` | Running from cron, Cloud Scheduler or EventBridge, and creating the Slack app |
| `tests/` | `pytest` suite. No cloud credentials needed |

## Quick start (local)

You need Python 3.11 or later, a Slack [incoming webhook](https://api.slack.com/messaging/webhooks), and read-only credentials for each cloud you watch.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[all,dev]"        # or .[aws], .[azure], .[gcp]
cp config/config.example.yaml config/config.yaml
echo "SLACK_WEBHOOK_URL=<your webhook URL>" > .env
```

Edit `config/config.yaml` so it lists your own metrics, then try it without posting:

```bash
.venv/bin/anomaly-alerts --config config/config.yaml --dry-run --verbose
```

`--dry-run` prints the Slack payloads and saves no state. Take it off to post for real. `.env` and `.state/` are git-ignored.

Credentials come from each SDK's usual chain:
- **AWS:** `AWS_PROFILE`, or `aws sso login`.
- **Azure:** `az login`, or a managed identity.
- **GCP:** `gcloud auth application-default login`, or the job's service account.

## Usage

```text
anomaly-alerts [run | routine] --config PATH [--kind KIND] [--only aws|azure|gcp]
               [--local-hours H,H,...] [--unless-done] [--dry-run] [--verbose]
```

| Command | What it does | Typical schedule |
| --- | --- | --- |
| `run` (default) | Checks every metric that is due and alerts on anomalies. Follows up on open alerts and resolves quiet ones | every 5 minutes (10 on GCP) |
| `routine --kind heartbeat` | Shows that the jobs are alive: metrics read per cloud, anything flagged now, when the alert job last ran and its alerts in the last 24 hours, active silences | every 6 hours |
| `routine --kind digest` | One row per metric, worst first: critical, warning, failed, learning, ok | daily |
| `routine --kind cost` | Yesterday's spend per account against its baseline, top services, month to date against the budget | daily |
| `routine --kind hygiene` | Read-only findings: idle projects, GCP projects outside the metrics scope, unused IAM roles, orphaned Azure resources, expiring domains | weekly |
| `routine --kind weekly` | The week in alerts, and spend week over week | weekly |

The other options:
- `--only` limits a run to one cloud.
- `--local-hours` exits quietly unless the hour in `slack.shared_message.time_zone` is one of the listed hours. Use it on hosts whose cron runs in UTC only.
- `--unless-done` (routine only) exits quietly when this cloud's section of the shared message is already in and complete. Schedule the report a second or third time with it, and the later runs fill in a section an API was too busy to answer. They never replace a complete section with an incomplete one.

Exit codes:
- **0:** the run succeeded.
- **1:** a fetch or Slack post failed. A routine report returns 1 only when its post failed.
  A cloud API that is busy or unreachable (HTTP 429, 5xx or Azure's 529, or a timeout) is skipped for that run and fails it only once the same metric has failed 3 runs in a row.
- **2:** the config or setup is wrong.

### Configuration

Everything is set in one YAML file. [`config/config.example.yaml`](config/config.example.yaml) documents every option. The main parts are:

- **`slack`:** the webhook variables, the cooldown, the most alerts per run and the critical mention. Two optional settings use a bot token:
  - `alert_threads` makes each alert a thread.
  - `shared_message` makes the clouds fill in one routine message together.
- **`defaults` and `metrics`:**
  - Each metric names its provider and query, plus a `category`, a `direction` and a `detector`.
  - Optional settings are `group_by`, `baseline: seasonal`, `every`, `events: true`, `severity` and `runbook`.
- **`audit.expected_actors`:** audit alerts caused entirely by these actors post as EXPECTED (grey).
- **`silences`:** hold alerts that match a name pattern until a set time.
- **`cost`** and **`hygiene`:** needed by those reports.

The config can be a local path, `s3://bucket/key`, an Azure blob URL, or `inline`. With `inline`, it is read from `ANOMALY_CONFIG_B64`.

### Environment

| Variable | Purpose |
| --- | --- |
| `SLACK_WEBHOOK_URL` | Alert channel webhook (the name is set by `slack.webhook_env`) |
| `SLACK_ROUTINE_WEBHOOK_URL` | Routine report webhook. If unset, routine reports go to the alert webhook |
| `SLACK_BOT_TOKEN` | Optional. Needed for alert threads, reactions and the shared routine message |
| `HEALTHCHECK_URL` | Optional dead-man's-switch ping URL (such as healthchecks.io). A failed run pings `<url>/fail` |
| `<NAME>_SECRET_ID` | Loads `<NAME>` from AWS SSM (`ssm:/path`) or Secrets Manager at start-up |
| `ANOMALY_CONFIG` | Config location for the Lambda handler |
| `LOG_LEVEL` | `DEBUG`, `INFO` (the default), `WARNING` or `ERROR` |

### Working with alerts in Slack

With `alert_threads` and a bot token:
- **Threads:** each alert opens a thread. Reminders after the cooldown go in the thread and update the top message, and an escalation to critical also shows in the channel.
- **Grouping:** alerts that fire together arrive as one summary, with each alert's details in its own thread.
- **Reactions:**
  - :eyes: on an alert acknowledges it.
  - :no_bell: mutes it for 24 hours.
- **Resolving:** after two quiet runs the alert turns green and says how long it lasted.

## Deployment

Each cloud has three Terraform roots. Apply them in this order:

| Root | What it creates | How it is applied |
| --- | --- | --- |
| `terraform/<cloud>/seed` | State storage, keyless GitHub OIDC sign-in, the identities (`tf-planner`, `seed-admin`, `dev-deployer`, `anomaly-runtime`), and the secret stores (no values) | By hand the first time, then by `tf apply` with approval |
| `terraform/<cloud>/org` | Platform-wide signals: the GCP org metrics scope, AWS CloudTrail with audit metric filters, the Azure Activity Log sent to Log Analytics, and monthly cost budgets on AWS and Azure that email even when the app is down | `tf apply` in `SEED`, with approval |
| `terraform/<cloud>/dev` | The running app and its schedules, the app bucket or storage account for state, and the rendered config | `tf apply` in `DEV`, on merge to `dev` |

To set up a cloud:

1. **Bootstrap seed** from your machine. The first apply uses local state, then moves it into the bucket it just created. Each seed README has the exact commands: [GCP](terraform/gcp/seed/README.md), [AWS](terraform/aws/seed/README.md), [Azure](terraform/azure/seed/README.md).
2. **Set the repository variables** that turn that cloud's workflows on. Workflows skip a cloud until they are set.
   - GCP: `GCP_WORKLOAD_IDENTITY_PROVIDER`
   - AWS: `AWS_ACCOUNT_ID`
   - Azure: `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` and one `AZURE_CLIENT_ID_*` per identity
3. **Add the secret values** from your own terminal, so no value ever lands in Terraform state. The secrets are `slack-webhook`, `slack-routine-webhook` and `slack-bot-token`.
   - GCP: Secret Manager
   - AWS: SSM Parameter Store under `/anomaly-alerts`
   - Azure: Key Vault
4. **Create the Slack app** for threads and the shared message: [examples/slack-app.md](examples/slack-app.md).
5. **Merge to `dev`.**
   - `tf apply` applies `org` and `dev`.
   - `deploy <cloud> dev` builds the image from the [`Dockerfile`](Dockerfile) and points the jobs at it:
     - `lambda` target for AWS, pushed to ECR
     - `cli` target for Azure, pushed to GHCR
     - `cli` target for GCP, pushed to Artifact Registry

The jobs run on the same New York schedule on every cloud, except that the GCP alert job runs half as often to stay in the free tier:

| Job | When |
| --- | --- |
| `run` | every 5 minutes on AWS and Azure, every 10 on GCP |
| heartbeat | 00:00, 06:00, 12:00 and 18:00 |
| digest | 07:00 daily |
| cost | 07:30 daily |
| hygiene and weekly | Mondays |

The clouds' routine jobs start a few minutes apart, so they fill in one shared Slack message. Each `dev` README covers that root's own schedule, cost and teardown.

Destroys never run on their own: `tf destroy` is a manual workflow that needs a typed confirmation and an approval. To run somewhere else without Terraform, see [cron](examples/cron.md), [Cloud Scheduler](examples/cloud-scheduler.md) or [EventBridge](examples/eventbridge.md).

## Development

```bash
.venv/bin/pip install -e ".[all,dev]"
.venv/bin/ruff check src tests && .venv/bin/ruff format --check src tests
.venv/bin/pytest
```

`ruff format src tests` fixes the formatting. The ruff version is pinned in `pyproject.toml`, so CI and your machine agree.

The tests use fakes for every cloud and for Slack, so they need no credentials.

- **Branches and pull requests:** branch from `dev` and open the pull request into `dev`.
- **CI:** runs ruff and `pytest` on Python 3.11 and 3.12, Trivy and Checkov, and a read-only plan of every Terraform root.
- **Drift:** `tf drift` plans every root each Monday and reports any that changed outside Terraform, such as a new project in the GCP org. To get the report in Slack as well as from GitHub, add the routine webhook as the `SLACK_ROUTINE_WEBHOOK_URL` repository secret.
- **Releases:** to cut one, bump `version` in `pyproject.toml`, merge, and push a `vX.Y.Z` tag. `release publish` then attaches the wheel, sdist and checksums.

See [`.github/CICD.md`](.github/CICD.md) for the workflows, identities and safety defaults.
