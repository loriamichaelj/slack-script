# A monthly cost budget for the account, which as the Organizations management account covers
# every member account too. It emails when actual spend passes 80% of the limit and when the
# month is forecast to pass it. Budgets without actions are free. It is a backstop that works
# even when the alert job does not; the daily cost report warns against the same limit.
#
# The address comes from the AWS_BUDGET_EMAIL GitHub secret (as TF_VAR_budget_email), so it is
# never in this public repo. Until that secret is set, no budget is created.
resource "aws_budgets_budget" "monthly" {
  count = nonsensitive(var.budget_email != "") ? 1 : 0

  name         = "platform-monthly"
  budget_type  = "COST"
  limit_amount = format("%.2f", var.monthly_budget)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_email]
  }
}
