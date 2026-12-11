variable "project_id" {
  description = "Project that runs the jobs. Its metrics scope covers the org (terraform/gcp/org)."
  type        = string
  default     = "slack-anomaly-dev"
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "time_zone" {
  description = "Time zone for the routine report schedules."
  type        = string
  default     = "America/New_York"
}

variable "slack_channel_id" {
  description = "Slack channel the routine reports share one message in (the channel ID, not its name)."
  type        = string
  default     = "C0CC5RTC4R0"
}

variable "billing_table" {
  description = "Cloud Billing export table read by the cost report. The billing account's Standard export already goes to shiptrack; terraform/gcp/org grants read access to it."
  type        = string
  default     = "tensile-runway-511902-q9.shiptrack_billing_export.gcp_billing_export_v1_01B37B_E44281_12EC5F"
}

variable "org_id" {
  description = "Organization whose billed projects the hygiene report checks against the metrics scope."
  type        = string
  default     = "618554946741"
}
