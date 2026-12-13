// Optional monthly budget alert for the GB grid resource group.
//
// Kept apart from main.bicep because some subscription types (for example a
// new free trial) refuse budgets. deploy.ps1 deploys this only when you pass
// -BudgetEmail, and a failure here only prints a warning.
//
// A budget sends emails. It does not stop spending.

targetScope = 'resourceGroup'

@description('Email that receives the budget alerts.')
param budgetContactEmail string

@description('Monthly budget in the subscription currency.')
param budgetAmount int = 5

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
      actualOver50Percent: {
        enabled: true
        operator: 'GreaterThan'
        threshold: 50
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
