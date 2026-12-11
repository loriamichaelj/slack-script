# A monthly cost budget for the whole subscription. Azure emails everyone with the Owner role
# on it when actual spend passes 80% of the limit and when the month is forecast to pass it, so
# no address is needed. Budgets are free. It is a backstop that works even when the alert job
# does not; the daily cost report warns against the same limit.
resource "azurerm_consumption_budget_subscription" "monthly" {
  name            = "platform-monthly"
  subscription_id = data.azurerm_subscription.current.id
  amount          = var.monthly_budget
  time_grain      = "Monthly"

  time_period {
    start_date = "2026-12-01T00:00:00Z" # must be the first of a month; changing it replaces the budget
  }

  notification {
    enabled        = true
    threshold      = 80
    operator       = "GreaterThan"
    threshold_type = "Actual"
    contact_roles  = ["Owner"]
  }

  notification {
    enabled        = true
    threshold      = 100
    operator       = "GreaterThan"
    threshold_type = "Forecasted"
    contact_roles  = ["Owner"]
  }
}
