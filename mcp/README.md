# Raven Ledger MCP

This package is a local Model Context Protocol server for Raven Ledger. It runs
over STDIO on the same computer as the MCP host and calls an existing Raven
Ledger instance through its HTTPS API. Sixteen financial tools are always
read-only. The 25 edit tools remain disabled unless the operator supplies both a Raven read/write key and `RAVEN_ALLOW_WRITES=true`.

All edit tools remain visible but fail closed unless both controls are present.
They change or delete stored records and are marked destructive. In particular,
setting a transaction category teaches Raven's merchant memory and
automatically categorizes future matching transactions. Clearing a category
deletes that merchant's remembered category.

Transaction reads distinguish the immutable `posted_date`, the nullable manual
`budget_month` override, and the derived `effective_budget_month` used by a
budget. Spending reports default to an explicitly labeled posted-date basis;
callers can request an effective-budget-month basis for budget actuals.
Recurring cadence is labeled as an observed transaction pattern and never as
the configured budget-income cadence.

Budget income is adaptive upward without changing configured pay or cadence.
Explicit paycheck mappings add only the amount above the earner's per-check
amount; other settled categorized income adds to expected income after
reserving unmapped recurring pay and explicit one-time income against double
counting. Pending and transfer deposits do not raise a budget. Unclassified
deposits contribute only when explicitly mapped as payroll. The annualized
monthly average excludes these additions. `get_budget_status` returns the
joined category plan and effective-budget-month actuals with labeled totals.

Explicit planned obligations, bounded read-only monthly forecasting,
account-level net-worth explanations, recurring-pattern trust metadata, and a
focused transaction review queue are exposed as read tools. Forecast scenario
inputs use a read-only POST but cannot save or change any Raven record.
`forecast_budget` preserves its `monthly_plan` default and adds an explicit
`remaining_from_today` basis with dated current-month events, completed-flow
deductions, and a once-only card reserve. Its notice explains that the selected
account's balance is combined with the whole household plan, not reconciled
account-level cash flow. Budget saves accept `expected_revision` for stale-edit
protection; pass the revision from a fresh read (or `"absent"` for creation).

It does not open a port, connect to PostgreSQL, or add a service to the Raven
Ledger deployment. See [`../docs/MCP.md`](../docs/MCP.md) for installation,
configuration, and revocation instructions.
