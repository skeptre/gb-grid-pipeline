# 0004. Times are UTC; settlement periods follow UK local days

**Status:** accepted, 13 Dec 2026

## Context

The market numbers half hours from 1 at UK local midnight. When clocks go
forward the day has 46 periods; when they go back, 50.

## Decision

- Every timestamp is stored in UTC (`timestamptz`).
- The API's own `startTime` is kept, and checked against the rule
  "period n starts at local midnight (in UTC) + (n − 1) × 30 min". A row
  that breaks the rule goes to quarantine as `period_time_mismatch`.
- Expected periods per day are computed, not hard-coded: the length of
  the UK local day divided by 30 minutes, in both Python (`timeutil`) and
  SQL (dbt macro `expected_periods`).

## Consequences

- The period-count test is right on clock-change days. It is tested on
  the real responses for 29 Mar 2026 (46) and 25 Oct 2026 (50).
- Requests for settlement dates use UK local dates, so a window that
  crosses midnight in BST asks for the right days.
