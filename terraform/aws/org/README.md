# AWS account audit trail

Turns on CloudTrail for the whole account and turns the events that matter into CloudWatch metrics, so the alert job can watch the platform, not only its own function.

- **Trail:** `platform-audit`, multi-region, with log file validation. Files go to the `platform-audit-trail-<account>` bucket (kept 365 days) and to the `/aws/cloudtrail/platform-audit` log group (kept 90 days).
- **Audit metrics** (`audit.tf`), in the `PlatformAudit` namespace: root use or a sign-in without MFA, IAM or Organizations changes, access keys created, the trail or its log group changed, something opened to the public, changes outside the home region, and KMS keys disabled or scheduled for deletion. `terraform/aws/dev` reads each one and alerts on any count above zero.

The first copy of management events is free. The 7 metrics fit in the free 10 custom metrics, and log ingestion is a few cents a month at this account's volume.

`.github/workflows/tf-apply.yml` applies it when a push to `dev` changes this directory, as `seed-admin` in the `SEED` environment, so each apply waits for your approval. Pull requests get a read-only plan. To apply by hand instead:

```bash
cd terraform/aws/org
aws sso login --profile YOUR_PROFILE
export AWS_PROFILE=YOUR_PROFILE
terraform init -backend-config="bucket=slack-anomaly-dev-seed-tfstate"
terraform apply
```

Apply SEED first, because the state lives in its bucket.

## Budget

`budget.tf` sets a monthly cost budget of $5 (`monthly_budget`) for the account, which covers every member account too. It emails when actual spend passes 80% and when the month is forecast to pass the limit, even if the alert job is down. Budgets without actions are free.

The address is kept out of this public repo: it comes from the `AWS_BUDGET_EMAIL` GitHub secret, which the plan and apply workflows pass in as `TF_VAR_budget_email` (marked sensitive, so plans show it redacted). No budget is created until the secret is set:

```bash
gh secret set AWS_BUDGET_EMAIL   # paste the address, press Enter
```

Then run `tf apply` for `aws/org` and approve it in `SEED`.
