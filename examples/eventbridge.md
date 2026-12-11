# Run on AWS with EventBridge Scheduler

Run the tool as one Lambda function, started by one EventBridge Scheduler schedule per job. This is what [`terraform/aws/dev`](../terraform/aws/dev/README.md) builds; the steps below do the same by hand.

## Image

Build the `lambda` target of the repo's [Dockerfile](../Dockerfile) and push it to ECR. Build for `x86_64` (a Mac builds `arm64` by default):

```bash
REPO=123456789012.dkr.ecr.us-east-1.amazonaws.com/anomaly-alerts
docker build --target lambda --build-arg EXTRAS=aws --platform linux/amd64 --provenance=false -t "$REPO:latest" .
docker push "$REPO:latest"
```

## Config, state and secrets

The Lambda keeps nothing between runs, so everything lives outside it:

- **Config:** upload it to S3 and set `ANOMALY_CONFIG=s3://my-anomaly-app/config.yaml` on the function. A config change is then one upload, with no deploy.
- **State:** point `state.path` in the config at the same bucket, so the cooldown and threads last across runs:

  ```yaml
  state:
    path: s3://my-anomaly-app/state/alerts.json
  ```

- **Secrets:** keep the webhooks and bot token in SSM Parameter Store as SecureStrings (free), and name each one with a `<NAME>_SECRET_ID` variable. The function reads them when it starts:

  ```text
  SLACK_WEBHOOK_URL_SECRET_ID=ssm:/anomaly-alerts/slack-webhook
  SLACK_ROUTINE_WEBHOOK_URL_SECRET_ID=ssm:/anomaly-alerts/slack-routine-webhook
  SLACK_BOT_TOKEN_SECRET_ID=ssm:/anomaly-alerts/slack-bot-token
  ```

## Function

```bash
aws lambda create-function \
  --function-name anomaly-alerts \
  --package-type Image \
  --code ImageUri="$REPO:latest" \
  --role arn:aws:iam::123456789012:role/anomaly-runtime \
  --memory-size 256 --timeout 300 \
  --environment 'Variables={ANOMALY_CONFIG=s3://my-anomaly-app/config.yaml,SLACK_WEBHOOK_URL_SECRET_ID=ssm:/anomaly-alerts/slack-webhook}'

# A retry could post the same alert twice; the next schedule picks up what was missed.
aws lambda put-function-event-invoke-config --function-name anomaly-alerts --maximum-retry-attempts 0
```

## Schedules

The event picks the job: `{"command": "run"}` for alerts, or `{"command": "routine", "kind": "..."}` for a report.

```bash
aws scheduler create-schedule \
  --name anomaly-run \
  --schedule-expression "cron(0/5 * * * ? *)" \
  --schedule-expression-timezone America/New_York \
  --flexible-time-window Mode=OFF \
  --target '{
    "Arn": "arn:aws:lambda:us-east-1:123456789012:function:anomaly-alerts",
    "RoleArn": "arn:aws:iam::123456789012:role/anomaly-scheduler",
    "Input": "{\"command\": \"run\"}",
    "RetryPolicy": {"MaximumRetryAttempts": 0}
  }'
```

| Schedule | Expression | Input |
| --- | --- | --- |
| `anomaly-run` | `cron(0/5 * * * ? *)` | `{"command": "run"}` |
| `routine-heartbeat` | `cron(0 0/6 * * ? *)` | `{"command": "routine", "kind": "heartbeat"}` |
| `routine-digest` | `cron(0 9 * * ? *)` | `{"command": "routine", "kind": "digest"}` |
| `routine-cost` | `cron(30 9 * * ? *)` | `{"command": "routine", "kind": "cost"}` |
| `routine-hygiene` | `cron(45 9 ? * MON *)` | `{"command": "routine", "kind": "hygiene"}` |
| `routine-weekly` | `cron(55 9 ? * MON *)` | `{"command": "routine", "kind": "weekly"}` |

The scheduler role needs only `lambda:InvokeFunction` on the function.

## Permissions

The function's role (`anomaly-runtime`) needs:

- `cloudwatch:GetMetricData` and `cloudwatch:ListMetrics` (`ListMetrics` for metrics with `group_by`)
- `s3:GetObject` and `s3:PutObject` on the app bucket, and `s3:ListBucket` on it
- `ssm:GetParameter` on `/anomaly-alerts/*`
- for the cost and weekly reports: `ce:GetCostAndUsage`
- for the hygiene report: `iam:ListRoles` and `iam:GetRole`
- for audit alerts with `events: true`: `logs:DescribeMetricFilters` and `logs:FilterLogEvents` on the trail's log group

To watch Azure or GCP from AWS as well, add workload identity federation for that cloud and build the image with `EXTRAS=all`.

## ECS Fargate instead

The `cli` target of the same Dockerfile runs as a scheduled Fargate task. Pass the command as a container override, such as `["routine", "--kind", "digest", "--config", "s3://my-anomaly-app/config.yaml"]`, and keep the state in S3 as above.
