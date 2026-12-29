# Connect Raven Ledger to an MCP host

Raven Ledger includes an optional **local MCP server**. It can remain strictly
read-only, or an operator can explicitly unlock edit tools covering the
household's financial records: transactions, accounts, budgets, categories,
goals, income, planned bills, rules and assistant memories.

The MCP process runs on your computer over STDIO. It calls the same HTTPS API
as the Raven web app, so you do not need another TrueNAS container, public
port, database credential, or Cloudflare route.

## Security model

- Create a dedicated Raven API key named `Codex MCP` for read-only use. If
  edits are required, create a separate `Codex MCP (write)` key with **Read and
  write** scope.
- The key belongs only to one household and can be revoked without changing
  your Raven password or bank connections.
- Raven API keys are confined to financial-data routes. They cannot act as a
  browser identity or reach authentication, profile, household administration,
  Plaid administration, backups, or server-operator routes.
- Fifteen tools make GET requests only. `forecast_budget` is a bounded,
  read-only scenario POST that cannot persist data. The 25 edit tools cannot
  call arbitrary API routes and are marked as destructive. `delete_item`
  removes one record at a time and has no undo. Saving a budget replaces that month's
  entire plan, including removing any omitted lines.
- Every write requires two independent controls: a Raven read/write key and
  the local `RAVEN_ALLOW_WRITES=true` setting. The setting defaults to false.
- Redirects are never followed, preventing the key from being forwarded to a
  different host.
- Raven responses and errors are size-limited; remote response bodies and the
  configured key are never included in errors.
- Raven Ledger fields are treated as untrusted data, not agent instructions.
- Setting a transaction category teaches Raven's merchant memory and
  automatically categorizes future matching transactions. Clearing a category
  deletes that merchant's remembered category.

The MCP host can still read sensitive household finances returned by these
tools. Only add the connector to a host and computer you trust.

## 1. Create the Raven key

1. Sign in to Raven Ledger as the household owner.
2. Open **Settings**, then find **API keys**.
3. Enter `Codex MCP` and choose **Read only**. If you intentionally want edits,
   instead create a separate key named `Codex MCP (write)` and choose **Read
   and write**.
4. Copy the key when Raven shows it. Raven displays it only once.

Do not paste the key into chat, commit it to Git, put it in a screenshot, or
reuse a general-purpose key.

## 2. Install the local package

Install [uv](https://docs.astral.sh/uv/), then install straight from GitHub:

```bash
uv tool install "raven-ledger-mcp @ git+https://github.com/MntDew1031/raven-ledger.git#subdirectory=mcp"
```

`which raven-ledger-mcp` prints the path to give your app. From a clone, use
`uv tool install ./mcp` instead.

### Update it

```bash
uv tool upgrade raven-ledger-mcp
```

Then restart each app that uses it. An app keeps running the old version until
it restarts. Keys and settings stay in the app and are not touched.

## 3. Add it to Codex desktop

1. Open **Codex → Settings → MCP servers**.
2. Choose **Add server**, then select **STDIO**.
3. Set the command to the absolute path that `which raven-ledger-mcp` prints.
4. Add `RAVEN_BASE_URL`, `RAVEN_API_KEY`, and `RAVEN_ALLOW_WRITES` in the
   server's environment fields. Start with `RAVEN_ALLOW_WRITES=false`.
5. Save the server and restart Codex.

Use Raven's public HTTPS origin for `RAVEN_BASE_URL`, without `/api/v1`, a
query string, or a trailing path. Plain HTTP is rejected except for
`localhost`, `127.0.0.1`, and `::1` development instances.

Never paste the Raven key into a Codex chat, screenshot, shell history, or
repository. Enter it only in the local MCP server environment field.

## 4. Configure Codex with `config.toml`

If you manage Codex through `~/.codex/config.toml`, add the server and its
environment directly. Replace the command and placeholder values with your
absolute local path, Raven URL, and dedicated key:

```toml
[mcp_servers.raven-ledger]
command = "/ABSOLUTE/PATH/raven-ledger-mcp"
startup_timeout_sec = 30

[mcp_servers.raven-ledger.env]
RAVEN_BASE_URL = "https://ledger.example.com"
RAVEN_API_KEY = "YOUR_DEDICATED_RAVEN_KEY"
RAVEN_ALLOW_WRITES = "false"
```

Restart Codex after saving the file. This file now contains a credential: keep
it out of Git, do not share it, and restrict it to your user (`chmod 600
~/.codex/config.toml`). The Codex Settings flow above is preferred when you do
not want to edit the configuration file directly.

## Other MCP hosts (non-Codex example)

Add a local STDIO server with this shape, replacing all placeholders locally:

```json
{
  "mcpServers": {
    "raven-ledger": {
      "command": "/absolute/path/to/raven-ledger-mcp",
      "env": {
        "RAVEN_BASE_URL": "https://ledger.example.com",
        "RAVEN_API_KEY": "PASTE_YOUR_DEDICATED_KEY_HERE",
        "RAVEN_ALLOW_WRITES": "false"
      }
    }
  }
}
```

Your MCP host controls where its configuration is stored. Protect that file as
you would a password and follow the host's current local-server instructions.

For edit access, use the dedicated `Codex MCP (write)` **Read and write** key
and change `RAVEN_ALLOW_WRITES` to the exact string `true`. Both are required: a
read-only key receives HTTP 403 from Raven, while a missing or false local flag
stops the request before it reaches Raven. Set the flag back to `false` when
you no longer need edits.

The edit tools remain visible to the MCP host even while writes are
disabled. Calls fail closed before making an HTTP request, which makes the
missing local opt-in diagnosable without silently changing the advertised tool
set.

## Open WebUI in a cluster (Streamable HTTP)

Open WebUI speaks MCP over Streamable HTTP, not STDIO. `mcp/Dockerfile`
(published as `ghcr.io/mntdew1031/raven-ledger-mcp:0.5.0`) runs
`raven-ledger-mcp-http`, which serves `/mcp` on port 8000 and refuses every
request without `Authorization: Bearer $RAVEN_MCP_TOKEN`. That token is a
separate random secret of at least 32 characters, unrelated to the Raven key.

Run it as its own pod with `RAVEN_BASE_URL`, `RAVEN_API_KEY`,
`RAVEN_ALLOW_WRITES` and `RAVEN_MCP_TOKEN` from a secret. Start with a read-only
key and `RAVEN_ALLOW_WRITES=false`. Allow ingress
from Open WebUI only, and never publish it through a tunnel or ingress. In
Open WebUI, add an external tool server of type **MCP (Streamable HTTP)** at
`http://<service>:8000/mcp` with Bearer auth set to the same token.

## Available tools

| Tool | Reads or changes |
| --- | --- |
| `get_financial_overview` | Dashboard totals for a selected month |
| `list_accounts` | Active accounts and balances |
| `search_transactions` | One filtered, paginated transaction page, including immutable `posted_date`, nullable manual `budget_month`, and resolved `effective_budget_month` |
| `list_categories` | Category and group metadata |
| `get_budget` | A saved monthly plan or computed month context, with the selected month's income named separately from its annualized monthly average |
| `get_budget_status` | Normalized category plan, effective-budget-month actuals, adaptive income, and labeled totals for one month |
| `list_planned_obligations` | Explicitly configured future bills and commitments; never inferred recurring patterns |
| `forecast_budget` | A bounded 1–24 month, read-only forecast with saved plans, configured obligations, optional scenarios, running balance, and source labels |
| `get_cash_flow_report` | Monthly income and spending for a date range |
| `get_spending_report` | Category spending for a date range using an explicit `posted_date` or `effective_budget_month` basis |
| `get_net_worth_history` | Up to 730 retained net-worth snapshots |
| `get_net_worth_change` | Account-level explanation of net-worth movement, including recognition of newly included or excluded accounts |
| `list_recurring_items` | Detected transaction patterns with confidence, freshness, and estimated-next-date metadata; inferred cadence is not configured budget-income cadence |
| `list_review_queue` | One focused, paginated page of transactions that still need human categorization review |
| `list_goals` | Savings and debt goals |
| `list_records` | Tags, category groups, income sources, rules, memories, chats, suggestions, or the action that can be undone, with the IDs the edit tools need |
| `update_transaction` | Category, **budget month**, amount, merchant, notes, tags, review state, budget exclusion and who paid, on one transaction; date and account on manual ones |
| `create_transaction` | One manual transaction |
| `update_many_transactions` | Categorize, exclude, include or mark reviewed a listed set |
| `split_transaction` | Split one charge across categories, replacing any earlier split |
| `set_paycheck_source` | Which earner a deposit, and later ones like it, belongs to |
| `create_account`, `update_account` | Manual accounts; name, type, owner, debt details, and a manual account's balance |
| `save_monthly_budget` | One complete monthly category plan |
| `save_category`, `save_category_group`, `save_tag` | Categories (including restoring an archived one), groups and tags |
| `save_goal`, `save_income_source`, `save_planned_obligation` | Goals, earners and planned bills |
| `update_recurring_item` | Rename, categorize or mute a detected recurring item |
| `save_rule`, `preview_rule` | Categorization rules, and what one would match |
| `save_memory`, `rename_chat` | What Raven's assistant remembers, and saved chat titles |
| `decide_organizer_suggestions`, `edit_organizer_suggestion`, `decide_assistant_suggestion` | Suggestions waiting for a decision |
| `run_task` | Re-run rules, detect recurring items, AI category review, or look for organizer suggestions |
| `undo_last_action` | The latest bulk action, within 24 hours |
| `delete_item` | One record; permanent except where Raven archives or hides it |

Transaction pages return no more than 200 records. When a question requires a
complete answer, use exact date filters and page through results instead of
assuming one page is the full ledger.

`budget_month` is a nullable, manually stored override. The always-present
`effective_budget_month` is the resolved month whose plan carries the
transaction after a manual override, split-parent inheritance, and the
category's `budget_month_offset` are applied. Neither field changes
`posted_date`.

`get_spending_report` defaults to `basis="posted_date"`, preserving its
historical cash-flow meaning and naming that basis in every result. Use
`basis="effective_budget_month"` for budget actuals. A September 2 Housing
payment in a category with offset `-1` therefore remains September history but
appears in August budget actuals.

Budget results deliberately distinguish `month_expected_income`, the amount
that drives the selected month's plan, from `annualized_monthly_average`, the
year-round planning context. `saved_income_estimate` is the stored fallback
used when Raven cannot count that month's paydays exactly. The MCP removes the
older ambiguous `expected_income` name from its agent-facing budget result.
`recurring_month_income` is the configured recurring amount for the selected
month. `one_time_income` and `one_time_income_label` are an explicit addition
stored only on that monthly plan. `baseline_month_expected_income` is their
sum and is the floor for the month.
`actual_categorized_income` totals settled, explicitly categorized income on a
posted-date basis. Paycheck identity is an explicit mapping to a configured
earner, not a guessed cadence. For mapped deposits, `paycheck_overage` adds
only the amount above that earner's configured per-check amount. Other settled,
categorized income contributes `other_categorized_income` after reserving the
exact monthly plan of unmapped earners and explicit one-time income to avoid
double counting. Their sum is `adaptive_income_adjustment`, added to the
configured month without changing an earner's amount or cadence. Thus a mapped
$2,000 paycheck received as $4,000 adds $2,000; a separate $50 income deposit
can add $50 even before all mapped regular pay has arrived. Without paycheck
mappings, the recurring/one-time floor is reserved against categorized income
before additions are recognized. `actual_received_income` includes eligible
mapped payroll even if its category is not income, without counting it twice.
Actual income below the floor never lowers the plan. Pending, transfer,
excluded, and liability-account deposits do not raise it. An uncategorized
deposit contributes only when explicitly mapped as payroll. Neither addition
changes recurring cadence or the annualized monthly average.

Use `get_budget_status` for budget-versus-actual answers instead of joining
`get_budget`, `list_categories`, and `get_spending_report` manually. Its
category rows include names and group metadata, planned and rollover amounts,
effective-budget-month actuals, remaining amounts, and overages. Its totals
label the basis for plans, spending actuals, income actuals, and projected
left over. `get_spending_report` remains the right tool for a posted-date
history question or a custom date range.
Recurring-item cadence is independently inferred from observed transaction
timing and is labeled as such; it never overrides or represents configured
budget-income cadence. Confidence and staleness describe the quality of that
detection, not a user-approved schedule.

Planned obligations are different again: they are explicit commitments with a
start date, first due date, cadence, amount, optional category/account, and
optional end date. `forecast_budget` uses those configured obligations and
saved budget plans. It accepts only 1–24 months, one existing asset account as
the starting balance, optional category filters, and bounded caller-provided
scenario events. Every forecast row labels recorded, estimated, saved-plan,
and user-provided amounts; running balances are calculations, never saved
account balances.

`forecast_budget` defaults to `basis="monthly_plan"`, retaining the full-month
scenario calculation, not a remaining-cash projection. Request
`basis="remaining_from_today"` to remove completed income and completed
effective-budget-month spending from the first month's remaining plan. This
basis must start in the household's current month, use a checking/savings/cash
asset account, and omit category filters. It reserves all recorded card debt
once up front, including unbilled balances; that reserve is not an assertion
that all debt is due this month. Category overspending does not consume another
category's remaining plan. Current-month scenario events require `occurs_on`
after the household's current date and within their declared month. Results
include `basis`, `as_of_date`, `basis_notice`, and per-row completed/remaining
amounts and `opening_card_reserve`. This is the selected account's recorded
opening balance plus the whole household's remaining plan, not a reconciled
single-account bank cash-flow forecast. Scenario events must be additional
future flows, not copies of events already included in that plan.

From Raven Ledger 1.83.0, the backend accepts and ignores legacy `mode` and
`flex_amount` inputs. Keep sending `mode: "category"` and `flex_amount: "0"`
with MCP 0.4.0 or later.

Budget reads return a derived `revision`. Pass it to `save_monthly_budget` as
`expected_revision` to reject a stale replacement rather than overwrite another
editor's work. Use `"absent"` when creating a month that must not already exist.
On HTTP 409, read the latest budget and compare before explicitly retrying.
Omitting this optional parameter retains legacy behavior; new callers should
always use it. The web editor already uses it and preserves drafts on conflict.

Temporary budget lines expose `is_temporary`, optional `known_cost`,
`expected_date`, and `notes`. They are included only in their expected forecast
month and are not copied into the next plan by the web app.

Net-worth explanations require account-level snapshots on both comparison
dates. Older aggregate-only history remains readable, but
`get_net_worth_change` returns `breakdown_available: false` rather than
inventing a cause. Newly included debt is labeled as a recognition change,
separate from spending or synced balance movement.

The connector has no access to API-key management, backups, authentication,
profiles, bank connections, AI server settings, household members, or CSV
import. Raven refuses those routes to every API key, so a leaked key cannot
become an account.

`save_*` tools create a record when no ID is given and otherwise change only
the fields that are sent. Clearing a field takes an explicit `clear_*` option,
so an omitted field is never erased. The bank owns the date and account of a
synced transaction and the balance of a synced account. Merchant and amount
corrections to synced transactions are kept through later syncs.

`update_transaction` with `budget_month: "2026-11"` counts a transaction in
November's budget without changing its posted date. To move everything in a
category by a month, set `budget_month_offset` with `save_category`.

`delete_item` hides an account rather than erasing it, but nothing in Raven
brings a hidden account back. A category with history is archived. A bank
transaction cannot be deleted; exclude it instead. `undo_last_action` covers
bulk actions only, never a delete.

Setting a transaction category teaches Raven's merchant memory and
automatically categorizes future matching transactions. Clearing a category
deletes that merchant's remembered category. Budget saves replace the selected
month's complete plan, so read the existing budget first and send every line
that should remain.

## Verify and revoke

After restarting the MCP host, confirm that it lists 41 Raven Ledger
tools: sixteen read-only tools and 25 gated edit tools.
Ask for a narrow, read-only result such as the current month's overview. Never
use real financial data while testing an untrusted host.

To disconnect immediately, revoke the relevant `Codex MCP` or `Codex MCP
(write)` key under Raven **Settings → API keys**, remove the local MCP server
from the host, and restart the host. Raven, Plaid, and your TrueNAS deployment
continue to work unchanged.
