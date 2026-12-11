# Run on GCP with Cloud Scheduler

Run the tool as Cloud Run jobs, each started by Cloud Scheduler. This is what [`terraform/gcp/dev`](../terraform/gcp/dev/README.md) builds; the steps below do the same by hand.

## Image

Build the `cli` target of the repo's [Dockerfile](../Dockerfile) with the GCP libraries, and push it to Artifact Registry:

```bash
IMAGE=us-central1-docker.pkg.dev/my-project/anomaly-alerts/anomaly-alerts:latest
docker build --target cli --build-arg EXTRAS=gcp --platform linux/amd64 -t "$IMAGE" .
docker push "$IMAGE"
```

The image holds no config and no secrets: both arrive when the job starts.

## Config and state

A Cloud Run job has no lasting disk, so mount a Cloud Storage bucket (a Cloud Storage FUSE volume) and keep the config and the state there:

```yaml
state:
  path: /mnt/app/state/alerts.json
```

Upload the config to the bucket as `config.yaml`, and the jobs read it from `/mnt/app/config.yaml`.

## Alert job

```bash
gcloud run jobs deploy anomaly-run \
  --image "$IMAGE" \
  --region us-central1 \
  --service-account anomaly-runtime@my-project.iam.gserviceaccount.com \
  --set-secrets SLACK_WEBHOOK_URL=slack-webhook:latest,SLACK_BOT_TOKEN=slack-bot-token:latest \
  --add-volume name=app,type=cloud-storage,bucket=my-project-anomaly-app \
  --add-volume-mount volume=app,mount-path=/mnt/app \
  --args="--config,/mnt/app/config.yaml"

gcloud scheduler jobs create http anomaly-run \
  --location us-central1 \
  --schedule "*/10 * * * *" \
  --time-zone America/New_York \
  --uri "https://run.googleapis.com/v2/projects/my-project/locations/us-central1/jobs/anomaly-run:run" \
  --http-method POST \
  --oauth-service-account-email scheduler@my-project.iam.gserviceaccount.com
```

- The scheduler's service account needs `roles/run.invoker` on the job.
- Every 10 minutes, not 5: each run pays about a minute of Cloud Run start-up whatever it does, so the number of runs is the cost, and half as many keep the CPU inside the free tier.
- `SLACK_BOT_TOKEN` is optional. With it, and `slack.alert_threads` in the config, each alert is a thread (see [slack-app.md](slack-app.md)).

## Routine reports

One more job per report, from the same image, changing only the arguments and the schedule:

```bash
gcloud run jobs deploy routine-digest \
  --image "$IMAGE" \
  --region us-central1 \
  --service-account anomaly-runtime@my-project.iam.gserviceaccount.com \
  --set-secrets SLACK_WEBHOOK_URL=slack-webhook:latest,SLACK_ROUTINE_WEBHOOK_URL=slack-routine-webhook:latest,SLACK_BOT_TOKEN=slack-bot-token:latest \
  --add-volume name=app,type=cloud-storage,bucket=my-project-anomaly-app \
  --add-volume-mount volume=app,mount-path=/mnt/app \
  --args="routine,--kind,digest,--config,/mnt/app/config.yaml"
```

| Job | Schedule | `--kind` |
| --- | --- | --- |
| `routine-heartbeat` | `2 */6 * * *` | `heartbeat` |
| `routine-digest` | `2 9 * * *` | `digest` |
| `routine-cost` | `32 9 * * *` | `cost` |
| `routine-hygiene` | `47 9 * * 1` | `hygiene` |
| `routine-weekly` | `57 9 * * 1` | `weekly` |

The minutes are two after AWS so that, with `slack.shared_message`, the clouds fill in one message in turn. The GCP billing export runs a day behind, so set `lag_days: 2` on a GCP cost account.

## Permissions

The job's service account (`anomaly-runtime`) needs:

- `roles/monitoring.viewer` on the scoping project, which covers every project in its metrics scope
- `roles/secretmanager.secretAccessor` on each secret it mounts
- object read and write on the app bucket
- for the cost, weekly and hygiene reports: `roles/bigquery.jobUser` where the query runs and `roles/bigquery.dataViewer` on the billing export dataset
- for audit alerts with `events: true`: `roles/logging.viewer`, and `roles/logging.viewAccessor` on the log view the metrics read

Credentials come from the job's service account, so no key files are needed.

## Azure

The Azure equivalent is a Container Apps job per command on a cron trigger, with a managed identity: see [`terraform/azure/dev`](../terraform/azure/dev/README.md). Container Apps cron is in UTC only, so routine jobs are scheduled at both UTC hours their local hour can fall on and run with `--local-hours`.
