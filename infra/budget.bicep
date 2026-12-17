// Optional monthly budget alert for the GB grid resource group.
//
// Kept apart from main.bicep because some subscription types (for example a
// new free trial) refuse budgets. deploy.ps1 deploys this only when you pass
// -BudgetEmail, and a failure here only prints a warning.
//
// A budget sends emails. It does not stop spending.
//
// RULE: every alert line (amount x threshold) must sit above the normal monthly bill,
// so that only an unusual month sends an email.
//   Free year   amount 5,  actualThreshold 50  -> alerts at 2.50 (actual) and 5 (forecast).
//               The normal bill is 0, so any real spend alerts.
//   From month 13 (paid):  amount 16, actualThreshold 100 -> 16 and 16.
//               The expected bill is about 14 (an estimate, plus or minus 1), so a normal month
//               stays silent. Set the amount from the first paid month's real bill
//               (docs/RUNBOOK.md, "Month 13 budget"). The command:
//   az deployment group create -g rg-gb-grid -n gb-grid-budget -f infra/budget.bicep \
//     -p budgetContactEmail=<email> budgetAmount=16 actualThreshold=100
// Running deploy.ps1 with -BudgetEmail again puts back amount 5 / 50 (its defaults).

targetScope = 'resourceGroup'

@description('Email that receives the budget alerts.')
param budgetContactEmail string

@description('Monthly budget in the subscription currency.')
param budgetAmount int = 5

@description('Email when the actual cost passes this percent of the amount. See the rule above.')
param actualThreshold int = 50

@description('First day of the current month. Budgets must start on the 1st.')
param budgetStartDate string = utcNow('yyyy-MM-01')

resource budget 'Microsoft.Consumption/budgets@2023-05-01' = {
  name: 'gb-grid-monthly-budget'
  properties: {
    category: 'Cost'
    amount: budgetAmount
    timeGrain: 'Monthly'
    timePeriod: { startDate: budgetStartDate }
    notifications: {
      actualOverThreshold: {
        enabled: true
        operator: 'GreaterThan'
        threshold: actualThreshold
        thresholdType: 'Actual'
        contactEmails: [ budgetContactEmail ]
      }
      forecastOver100Percent: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 100
        thresholdType: 'Forecasted'
        contactEmails: [ budgetContactEmail ]
      }
    }
  }
}
