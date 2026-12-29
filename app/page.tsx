"use client";

import {
  ArrowUpRight,
  CheckCircle2,
  ChevronRight,
  Clock3,
  LoaderCircle,
  RotateCcw,
  SlidersHorizontal,
} from "lucide-react";
import { useEffect, useState } from "react";
import { AppShell } from "@/components/app-shell";
import { CashFlowChart, NetWorthChart } from "@/components/financial-charts";
import { OnboardingCard } from "@/components/onboarding-card";
import { AnimatedCurrency } from "@/components/animated-number";
import { CashForecast } from "@/components/cash-forecast";
import { BudgetScenario } from "@/components/budget-scenario";
import {
  DashboardDragProvider,
  DashboardSortable,
} from "@/components/dashboard-sortable";
import { Account, accountBalance, accountLabel } from "@/lib/accounts";
import { apiFetch } from "@/lib/api";
import { Category } from "@/lib/finance";
import {
  currency,
  monthLabel as formatMonthLabel,
  percent,
} from "@/lib/format";
import {
  DashboardPreferences,
  DashboardWidget,
  dashboardPreferenceKey,
  dashboardWidgetWidths,
  defaultDashboardPreferences,
  loadDashboardPreferences,
  moveDashboardWidget,
  previousMonthSnapshot,
  saveDashboardPreferences,
  upcomingDetectedBills,
} from "@/lib/dashboard";
import "@/components/dashboard.css";

type Summary = {
  assets: string;
  liabilities: string;
  net_worth: string;
  month_income: string;
  month_spending: string;
  savings_rate: string;
  needs_review: number;
  month?: string;
  as_of_date?: string;
};
type Snapshot = { snapshot_date: string; net_worth: string };
type CashFlow = { month: string; income: string; spending: string };
type Transaction = {
  id: string;
  account_id: string;
  merchant_name: string | null;
  original_description: string;
  amount: string;
  posted_date: string;
  pending: boolean;
  is_transfer: boolean;
  excluded_from_budget: boolean;
};
type Recurring = {
  id: string;
  display_name: string;
  direction: string;
  average_amount: string;
  next_due: string;
  is_active: boolean;
  is_stale: boolean;
};
type Budget = {
  saved: boolean;
  income?: { month_expected_income: string };
  totals: {
    available: string;
    actual: string;
    remaining: string;
    uncategorized_actual: string;
  };
  categories: {
    category_id: string;
    category_name: string;
    available: string;
    actual: string;
  }[];
};
type Connection = {
  id: string;
  status: string;
  error_code: string | null;
  sync_stale: boolean;
};
type Session = { user: { id: string }; household_id: string };
type Data = {
  summary: Summary;
  accounts: Account[];
  transactions: Transaction[] | null;
  snapshots: Snapshot[] | null;
  cashflow: CashFlow[] | null;
  recurring: Recurring[] | null;
  categories: Category[];
  budget: Budget | null;
};

function dateParam(date: Date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}
export default function DashboardPage() {
  const [data, setData] = useState<Data | null>(null);
  const [connections, setConnections] = useState<Connection[] | null>(null);
  const [now] = useState(() => new Date());
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [preferences, setPreferences] = useState<DashboardPreferences>(
    defaultDashboardPreferences,
  );
  const [draft, setDraft] = useState<DashboardPreferences | null>(null);
  const [preferenceKey, setPreferenceKey] = useState<string | null>(null);
  const [preferenceNotice, setPreferenceNotice] = useState("");
  const displayed = draft ?? preferences;
  const today = data?.summary.as_of_date ?? dateParam(now);

  useEffect(() => {
    let cancelled = false;
    apiFetch<Session>("/auth/me")
      .then((session) => {
        if (cancelled || !session.user?.id || !session.household_id) return;
        const key = dashboardPreferenceKey(
          session.user.id,
          session.household_id,
        );
        setPreferenceKey(key);
        try {
          setPreferences(loadDashboardPreferences(window.localStorage, key));
        } catch {
          setPreferenceNotice(
            "Browser storage is unavailable. Layout changes will last until this page closes.",
          );
        }
      })
      .catch(() => {
        if (!cancelled)
          setPreferenceNotice(
            "Could not identify your saved layout. Refresh to try again.",
          );
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    apiFetch<Summary>("/dashboard/summary")
      .then(async (summary) => {
        const month = summary.month ?? `${dateParam(now).slice(0, 7)}-01`;
        const end = summary.as_of_date ?? dateParam(now);
        const first = new Date(`${month}T12:00:00`);
        const reportStart = dateParam(
          new Date(first.getFullYear(), first.getMonth() - 11, 1),
        );
        const [
          accounts,
          transactions,
          snapshots,
          cashflow,
          recurring,
          categories,
          budget,
        ] = await Promise.all([
          apiFetch<Account[]>("/accounts"),
          apiFetch<Transaction[]>("/transactions?limit=10").catch(() => null),
          apiFetch<Snapshot[]>("/dashboard/net-worth").catch(() => null),
          apiFetch<CashFlow[]>(
            `/reports/cash-flow?start=${reportStart}&end=${end}`,
          ).catch(() => null),
          apiFetch<Recurring[]>("/recurring").catch(() => null),
          apiFetch<Category[]>("/categories?include_archived=true").catch(
            () => [],
          ),
          apiFetch<Budget>(`/budgets/${month}/status`).catch(() => null),
        ]);
        if (cancelled) return;
        setData({
          summary,
          accounts,
          transactions,
          snapshots,
          cashflow,
          recurring,
          categories,
          budget,
        });
        setError("");
      })
      .catch((reason: unknown) => {
        if (!cancelled)
          setError(
            reason instanceof Error
              ? reason.message
              : "Could not load dashboard",
          );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [now]);

  useEffect(() => {
    let cancelled = false;
    apiFetch<Connection[]>("/plaid/connections")
      .then((result) => {
        if (!cancelled) setConnections(result);
      })
      .catch(() => {
        if (!cancelled) setConnections(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function moveWidget(from: number, to: number) {
    setDraft((current) =>
      current ? moveDashboardWidget(current, from, to) : null,
    );
  }
  function editWidget(
    key: DashboardWidget["key"],
    update: Partial<DashboardWidget>,
  ) {
    setDraft((current) =>
      current
        ? {
            ...current,
            widgets: current.widgets.map((widget) =>
              widget.key === key ? { ...widget, ...update } : widget,
            ),
          }
        : null,
    );
  }
  function saveLayout() {
    if (!draft || !preferenceKey) return;
    let saved = false;
    try {
      saved = saveDashboardPreferences(
        window.localStorage,
        preferenceKey,
        draft,
      );
    } catch {
      /* Storage can be blocked by browser policy. */
    }
    setPreferences(draft);
    setDraft(null);
    setPreferenceNotice(
      saved
        ? "Dashboard layout saved on this device."
        : "Layout applied for this page. Browser storage is unavailable, so it will reset after you leave.",
    );
  }

  const month = data?.summary.month ?? `${today.slice(0, 7)}-01`;
  const monthLabel = new Date(`${month}T12:00:00`).toLocaleDateString(
    undefined,
    { month: "long" },
  );
  const monthlyIncome = Number(data?.summary.month_income ?? 0);
  const monthlySpending = Number(data?.summary.month_spending ?? 0);
  const monthlySaved = monthlyIncome - monthlySpending;
  const expectedIncome = Number(data?.budget?.income?.month_expected_income ?? 0);
  const incomeContext = expectedIncome > monthlyIncome
    ? `${currency(expectedIncome)} expected this month`
    : "Posted transactions through today";
  const totalAssets = Number(data?.summary.assets ?? 0);
  const totalLiabilities = Math.abs(Number(data?.summary.liabilities ?? 0));
  const netWorthValue = Number(data?.summary.net_worth ?? 0);
  const previousSnapshot = previousMonthSnapshot(data?.snapshots ?? [], month);
  const change = previousSnapshot
    ? netWorthValue - Number(previousSnapshot.net_worth)
    : null;
  const liquidCash = (data?.accounts ?? [])
    .filter(
      (account) =>
        account.kind === "asset" &&
        ["checking", "savings", "cash"].includes(account.type),
    )
    .reduce((sum, account) => sum + accountBalance(account), 0);
  const categoryMap = new Map(
    data?.categories.map((category) => [category.id, category]),
  );
  const accountMap = new Map(
    data?.accounts.map((account) => [account.id, account]),
  );
  const upcoming = upcomingDetectedBills(data?.recurring ?? [], today);
  const connectionIssues =
    connections?.filter(
      (connection) =>
        connection.status !== "healthy" ||
        connection.sync_stale ||
        connection.error_code,
    ) ?? [];

  function widgetSettings(widget: DashboardWidget) {
    if (!draft || !widget.visible) return null;
    return (
      <div className="dashboard-widget-settings">
        <label>
          Size
          <select
            aria-label={`${widget.key} size`}
            value={widget.width}
            onChange={(event) =>
              editWidget(widget.key, {
                width: Number(event.target.value) as DashboardWidget["width"],
              })
            }
          >
            {dashboardWidgetWidths.map(({ value, label }) => (
              <option value={value} key={value}>
                {label}
              </option>
            ))}
          </select>
        </label>
        {widget.key === "networth" && (
          <label>
            Show
            <select
              aria-label="Net worth display"
              value={widget.netWorthView}
              onChange={(event) =>
                editWidget(widget.key, {
                  netWorthView: event.target
                    .value as DashboardWidget["netWorthView"],
                })
              }
            >
              <option value="both">Assets and debts</option>
              <option value="assets">Assets only</option>
              <option value="debts">Debts only</option>
            </select>
          </label>
        )}
        {["accounts", "activity", "budget", "upcoming"].includes(
          widget.key,
        ) && (
          <label>
            Rows
            <select
              aria-label={`${widget.key} row limit`}
              value={widget.rows}
              onChange={(event) =>
                editWidget(widget.key, { rows: Number(event.target.value) })
              }
            >
              {[3, 5, 10].map((rows) => (
                <option value={rows} key={rows}>
                  {rows}
                </option>
              ))}
            </select>
          </label>
        )}
        {["trend", "cashflow"].includes(widget.key) && (
          <label>
            History
            <select
              aria-label={`${widget.key} history range`}
              value={widget.range}
              onChange={(event) =>
                editWidget(widget.key, { range: Number(event.target.value) })
              }
            >
              {(widget.key === "trend" ? [30, 90, 365] : [3, 6, 12]).map(
                (range) => (
                  <option value={range} key={range}>
                    {range} {widget.key === "trend" ? "days" : "months"}
                  </option>
                ),
              )}
            </select>
          </label>
        )}
        {widget.key === "forecast" && (
          <label>
            Projection
            <select
              aria-label="Forecast horizon"
              value={widget.horizon}
              onChange={(event) =>
                editWidget(widget.key, { horizon: Number(event.target.value) })
              }
            >
              {[30, 60, 90].map((days) => (
                <option value={days} key={days}>
                  {days} days
                </option>
              ))}
            </select>
          </label>
        )}
        {["month", "cash", "insight"].includes(widget.key) && (
          <span className="subtle">
            This widget uses the current household totals.
          </span>
        )}
      </div>
    );
  }

  function widgetContent(widget: DashboardWidget) {
    if (!data) return null;
    switch (widget.key) {
      case "networth": {
        const both = widget.netWorthView === "both";
        const value = both
          ? netWorthValue
          : widget.netWorthView === "assets"
            ? totalAssets
            : totalLiabilities;
        const assetShare =
          totalAssets + totalLiabilities
            ? (totalAssets / (totalAssets + totalLiabilities)) * 100
            : 100;
        return (
          <article className="panel hero-card net-worth-card">
            <p className="eyebrow">
              {both
                ? "Net worth"
                : widget.netWorthView === "assets"
                  ? "Total assets"
                  : "Total debts"}
            </p>
            <AnimatedCurrency
              className={`hero-value ledger-total ${value < 0 ? "negative" : ""}`}
              value={value}
            />
            {both ? (
              <>
                {change !== null && previousSnapshot ? (
                  <p
                    className={`hero-change ${change >= 0 ? "positive" : "negative"}`}
                  >
                    {change >= 0 ? "▲" : "▼"} {currency(Math.abs(change))} since{" "}
                    {new Date(
                      `${previousSnapshot.snapshot_date}T12:00:00`,
                    ).toLocaleDateString(undefined, {
                      month: "short",
                      day: "numeric",
                    })}
                  </p>
                ) : (
                  <p className="hero-change subtle">
                    No prior-month balance snapshot yet
                  </p>
                )}
                <div
                  className="hero-split"
                  role="img"
                  aria-label={`Assets ${currency(totalAssets)}, debts ${currency(totalLiabilities)}`}
                >
                  <span
                    className="hero-split-assets"
                    style={{ width: `${assetShare}%` }}
                  />
                  <span
                    className="hero-split-debts"
                    style={{ width: `${100 - assetShare}%` }}
                  />
                </div>
                <div className="hero-legend">
                  <span>
                    <em className="dot assets" />
                    Assets<strong>{currency(totalAssets)}</strong>
                  </span>
                  <span>
                    <em className="dot debts" />
                    Debts<strong>{currency(totalLiabilities)}</strong>
                  </span>
                </div>
                <small className="dashboard-basis">
                  Changes can include newly linked or reclassified accounts;
                  they are not necessarily earnings or losses.{" "}
                  <a href="/reports">View history</a>
                </small>
              </>
            ) : (
              <small className="dashboard-basis">
                {widget.netWorthView === "assets"
                  ? "Recorded asset value, including credit balances on cards."
                  : "Recorded amounts owed, excluding credit balances."}{" "}
                <a href="/accounts">View accounts</a>
              </small>
            )}
          </article>
        );
      }
      case "month":
        return (
          <article className="panel month-card monthly-story-card">
            <div className="panel-heading">
              <div>
                <p className="eyebrow">{monthLabel}</p>
                <h2>This month</h2>
              </div>
              {monthlyIncome > 0 && monthlySaved >= 0 && (
                <span className="subtle">
                  {percent(Number(data.summary.savings_rate))} kept
                </span>
              )}
            </div>
            <div className="month-rows">
              <div className="month-row">
                <span>Recorded income</span>
                <strong className="positive">{currency(monthlyIncome)}</strong>
              </div>
              <div className="month-row">
                <span>Spending</span>
                <strong className="negative">
                  {currency(monthlySpending)}
                </strong>
              </div>
              <div className="month-row total">
                <span>
                  {monthlySaved >= 0
                    ? "Income less spending"
                    : "Above recorded income"}
                </span>
                <strong className={monthlySaved >= 0 ? "positive" : "negative"}>
                  {currency(Math.abs(monthlySaved))}
                </strong>
              </div>
            </div>
            <small className="dashboard-basis">
              Posted this month, excluding transfers. {incomeContext}.{" "}
              <a href="/reports">View reports</a>
            </small>
          </article>
        );
      case "cash":
        return (
          <article className="panel cash-card liquid-cash-card">
            <p className="eyebrow">Cash balances</p>
            <AnimatedCurrency className="cash-value" value={liquidCash} />
            <small className="subtle">
              Recorded checking, savings, and cash balances
            </small>
            <small className="dashboard-basis">
              Includes money committed to upcoming expenses.{" "}
              <a href="/accounts">View accounts</a>
            </small>
          </article>
        );
      case "forecast":
        return (
          <div className="dashboard-forecast-stack">
            <CashForecast days={widget.horizon} />
            {!draft && (
              <article className="panel dashboard-scenario-panel">
                <BudgetScenario
                  key={month}
                  accounts={data.accounts}
                  month={month}
                />
              </article>
            )}
          </div>
        );
      case "trend": {
        const cutoff = new Date(`${today}T12:00:00`);
        cutoff.setDate(cutoff.getDate() - widget.range);
        const points = (data.snapshots ?? [])
          .filter((snapshot) => snapshot.snapshot_date >= dateParam(cutoff))
          .map((snapshot) => ({
            month: new Date(
              `${snapshot.snapshot_date}T12:00:00`,
            ).toLocaleDateString(undefined, {
              month: "short",
              day: "numeric",
              year: widget.range === 365 ? "2-digit" : undefined,
            }),
            value: Number(snapshot.net_worth),
          }));
        return (
          <article className="panel chart-panel">
            <div className="panel-heading">
              <div>
                <p className="eyebrow">Recorded balances</p>
                <h2>Net worth trend</h2>
              </div>
              <span className="subtle">Last {widget.range} days</span>
            </div>
            {points.length ? (
              <NetWorthChart data={points} />
            ) : (
              <p className="subtle">
                {data.snapshots === null
                  ? "Balance history unavailable."
                  : "No snapshots in this period yet."}
              </p>
            )}
            <small className="dashboard-basis">
              Linking or reclassifying accounts can change the total without
              money moving.
            </small>
          </article>
        );
      }
      case "accounts": {
        const groups = ["Cash", "Investments and other", "What you owe"]
          .map((label) => ({
            label,
            items: data.accounts.filter(
              (account) =>
                (account.kind === "liability"
                  ? "What you owe"
                  : ["checking", "savings", "cash"].includes(account.type)
                    ? "Cash"
                    : "Investments and other") === label,
            ),
          }))
          .filter((group) => group.items.length);
        return (
          <article className="panel account-panel">
            <div className="panel-heading">
              <h2>Account balances</h2>
              <a className="text-link" href="/accounts">
                Manage <ChevronRight size={15} />
              </a>
            </div>
            {groups.length ? (
              <div className="account-groups">
                {groups.map(({ label, items }) => (
                  <div className="account-group" key={label}>
                    <div className="account-group-heading">
                      <span>{label}</span>
                      <strong>
                        {currency(
                          items.reduce(
                            (sum, account) => sum + accountBalance(account),
                            0,
                          ),
                        )}
                      </strong>
                    </div>
                    {items.slice(0, widget.rows).map((account) => (
                      <a
                        className="account-line"
                        href={`/accounts?account=${account.id}`}
                        key={account.id}
                      >
                        <span>{accountLabel(account, data.accounts)}</span>
                        <strong
                          className={
                            accountBalance(account) < 0 ? "negative" : ""
                          }
                        >
                          {currency(accountBalance(account))}
                        </strong>
                      </a>
                    ))}
                    {items.length > widget.rows && (
                      <a className="account-more" href="/accounts">
                        {items.length - widget.rows} more
                      </a>
                    )}
                  </div>
                ))}
              </div>
            ) : (
              <p className="subtle">
                Add or connect an account to see balances.
              </p>
            )}
          </article>
        );
      }
      case "cashflow": {
        const first = new Date(`${month}T12:00:00`);
        const cutoff = dateParam(
          new Date(first.getFullYear(), first.getMonth() - widget.range + 1, 1),
        );
        const rows = data.cashflow?.filter((row) => row.month >= cutoff) ?? [];
        return (
          <article className="panel">
            <div className="panel-heading">
              <div>
                <p className="eyebrow">Posted dates</p>
                <h2>Monthly cash flow</h2>
              </div>
              <span className="subtle">Last {widget.range} months</span>
            </div>
            {rows.length ? (
              <CashFlowChart
                data={rows.map((row) => ({
                  month: formatMonthLabel(row.month),
                  income: Number(row.income),
                  spending: Number(row.spending),
                }))}
              />
            ) : (
              <p className="subtle">
                {data.cashflow === null
                  ? "Cash flow unavailable."
                  : "No recorded cash flow in this period."}
              </p>
            )}
          </article>
        );
      }
      case "upcoming":
        return (
          <article className="panel">
            <div className="panel-heading">
              <div>
                <p className="eyebrow">Next 30 days · estimated</p>
                <h2>Recurring bills</h2>
              </div>
              <a className="text-link" href="/automation?section=bills">
                Review <ChevronRight size={15} />
              </a>
            </div>
            {upcoming.length ? (
              <div className="upcoming-list">
                {upcoming.slice(0, widget.rows).map((bill) => (
                  <div className="upcoming-item" key={bill.id}>
                    <div>
                      <strong>{bill.display_name}</strong>
                      <small>
                        {new Date(
                          `${bill.next_due}T12:00:00`,
                        ).toLocaleDateString(undefined, {
                          month: "short",
                          day: "numeric",
                        })}{" "}
                        · estimate
                      </small>
                    </div>
                    <strong>
                      {currency(Math.abs(Number(bill.average_amount)))}
                    </strong>
                  </div>
                ))}
              </div>
            ) : (
              <p className="subtle">
                {data.recurring === null
                  ? "Recurring estimates unavailable."
                  : "No current bill patterns in the next 30 days."}
              </p>
            )}
            <small className="dashboard-basis">
              Past transactions, not confirmed invoices. Overdue and stale
              patterns are omitted.{" "}
              <a href="/budgets">View planned obligations</a>
            </small>
          </article>
        );
      case "budget": {
        const budget = data.budget;
        const rows = budget
          ? [
              ...budget.categories.map((row) => ({
                category_id: row.category_id as string | null,
                name: row.category_name,
                planned: Number(row.available),
                spent: Number(row.actual),
                color: categoryMap.get(row.category_id)?.color ?? "#7f8b81",
              })),
              ...(Number(budget.totals.uncategorized_actual) > 0
                ? [
                    {
                      category_id: null,
                      name: "Uncategorized",
                      planned: 0,
                      spent: Number(budget.totals.uncategorized_actual),
                      color: "#7f8b81",
                    },
                  ]
                : []),
            ]
              .filter((row) => row.planned > 0 || row.spent > 0)
              .sort((a, b) => b.spent - a.spent)
              .slice(0, widget.rows)
          : [];
        return (
          <article className="panel">
            <div className="panel-heading">
              <div>
                <p className="eyebrow">{monthLabel} budget</p>
                <h2>Budget progress</h2>
              </div>
              <a className="text-link" href="/budgets">
                Open budget <ChevronRight size={15} />
              </a>
            </div>
            {budget ? (
              <>
                <div className="month-rows">
                  <div className="month-row">
                    <span>
                      {budget.saved ? "Available plan" : "No saved plan"}
                    </span>
                    <strong>{currency(Number(budget.totals.available))}</strong>
                  </div>
                  <div className="month-row">
                    <span>Budget spending</span>
                    <strong>{currency(Number(budget.totals.actual))}</strong>
                  </div>
                  {budget.saved && (
                    <div className="month-row total">
                      <span>Remaining</span>
                      <strong
                        className={
                          Number(budget.totals.remaining) < 0 ? "negative" : ""
                        }
                      >
                        {currency(Number(budget.totals.remaining))}
                      </strong>
                    </div>
                  )}
                </div>
                <div className="budget-progress">
                  {rows.map((row) => (
                    <div
                      className="budget-row"
                      key={row.category_id ?? "uncategorized"}
                    >
                      <div className="budget-row-label">
                        <em
                          aria-hidden="true"
                          className="category-dot"
                          style={{ backgroundColor: row.color }}
                        />
                        <span>{row.name}</span>
                        <strong
                          className={
                            row.planned > 0 && row.spent > row.planned
                              ? "negative"
                              : ""
                          }
                        >
                          {currency(row.spent)}
                          {row.planned > 0 && (
                            <small> of {currency(row.planned)}</small>
                          )}
                        </strong>
                      </div>
                      <div className="budget-row-track">
                        <span
                          style={{
                            width: `${row.planned > 0 ? Math.min(100, (row.spent / row.planned) * 100) : row.spent > 0 ? 100 : 0}%`,
                            backgroundColor: row.color,
                          }}
                        />
                      </div>
                    </div>
                  ))}
                </div>
                {!rows.length && (
                  <p className="subtle">
                    No planned categories or eligible spending this month.
                  </p>
                )}
              </>
            ) : (
              <p className="subtle">
                Budget status unavailable. Open Budget or refresh to try again.
              </p>
            )}
            <small className="dashboard-basis">
              Uses effective budget months, including category offsets and
              uncategorized spending.{" "}
              Category targets include saved rollover.
            </small>
          </article>
        );
      }
      case "activity":
        return (
          <article className="panel">
            <div className="panel-heading">
              <h2>Latest activity</h2>
              <a className="text-link" href="/transactions">
                View all <ChevronRight size={15} />
              </a>
            </div>
            {data.transactions?.length ? (
              <div className="transaction-list">
                {data.transactions.slice(0, widget.rows).map((transaction) => {
                  const merchant =
                    transaction.merchant_name ||
                    transaction.original_description;
                  const amount = Number(transaction.amount);
                  const cardPayment =
                    amount > 0 &&
                    accountMap.get(transaction.account_id)?.kind ===
                      "liability";
                  const uncounted =
                    transaction.is_transfer ||
                    transaction.excluded_from_budget ||
                    cardPayment;
                  return (
                    <a
                      className="dashboard-activity-link"
                      href={`/transactions?transaction=${transaction.id}`}
                      key={transaction.id}
                    >
                      <div className="transaction-row">
                        <span
                          className={`merchant-icon ${amount > 0 && !uncounted ? "green" : "red"}`}
                        >
                          {merchant.slice(0, 1).toUpperCase()}
                        </span>
                        <div>
                          <strong>{merchant}</strong>
                          <small>
                            {accountMap.get(transaction.account_id)?.name ??
                              "Unknown account"}
                          </small>
                        </div>
                        <div className="transaction-amount">
                          <strong
                            className={
                              uncounted
                                ? "uncounted"
                                : amount > 0
                                  ? "positive"
                                  : "negative"
                            }
                          >
                            {amount > 0 ? "+" : ""}
                            {currency(amount)}
                          </strong>
                          <small>
                            {new Date(
                              `${transaction.posted_date}T12:00:00`,
                            ).toLocaleDateString(undefined, {
                              month: "short",
                              day: "numeric",
                            })}
                            {transaction.pending ? " · pending" : ""}
                          </small>
                          {uncounted && (
                            <small className="row-not-counted">
                              {transaction.is_transfer
                                ? "transfer · not counted"
                                : cardPayment
                                  ? "paid onto a card · not income"
                                  : "not counted"}
                            </small>
                          )}
                        </div>
                      </div>
                    </a>
                  );
                })}
              </div>
            ) : (
              <p className="subtle">
                {data.transactions === null
                  ? "Recent activity unavailable."
                  : "No transactions yet."}
              </p>
            )}
          </article>
        );
      case "insight":
        return (
          <article
            className={`panel insight-banner ${monthlySaved >= 0 ? "positive" : "negative"}`}
          >
            <ArrowUpRight size={20} />
            <div>
              <strong>
                {monthlySaved >= 0
                  ? `${currency(monthlySaved)} of recorded income remains after this month's spending.`
                  : `Spending is ${currency(Math.abs(monthlySaved))} above recorded income.`}
              </strong>
              <p>
                Posted income less spending. {incomeContext}.
              </p>
            </div>
            <a className="ghost-button" href="/reports">
              View cash flow
            </a>
          </article>
        );
    }
  }

  if (loading)
    return (
      <AppShell active="Dashboard">
        <div className="account-loading dashboard-loading">
          <LoaderCircle className="spin" size={22} />
          Building your household overview…
        </div>
      </AppShell>
    );
  return (
    <AppShell active="Dashboard">
      <div className="page-heading dashboard-heading">
        <div>
          <p className="eyebrow">Overview</p>
          <h1>{monthLabel}</h1>
          <p className="subtle">
            Recorded balances, your monthly plan, and what needs attention.
          </p>
        </div>
        <div className="heading-actions dashboard-heading-actions">
          <button
            className="ghost-button"
            type="button"
            disabled={!preferenceKey || draft !== null}
            onClick={() => {
              setDraft({
                ...preferences,
                widgets: preferences.widgets.map((widget) => ({ ...widget })),
              });
              setPreferenceNotice("");
            }}
          >
            <SlidersHorizontal size={15} />
            Customize
          </button>
          <a
            className="primary-button"
            href={
              data?.summary.needs_review
                ? "/transactions?review=needs-review"
                : "/transactions"
            }
          >
            {/* The count lives once, in the review queue strip below. */}
            Review transactions
            <ChevronRight size={15} />
          </a>
        </div>
      </div>
      {error && (
        <div className="page-error" role="alert">
          {error}
        </div>
      )}
      {preferenceNotice && (
        <p className="settings-notice" role="status">
          {preferenceNotice}
        </p>
      )}
      {data && (
        <section className="financial-pulse" aria-label="Financial pulse">
          <div className={data.summary.needs_review ? "attention" : "healthy"}>
            {data.summary.needs_review ? (
              <Clock3 size={17} />
            ) : (
              <CheckCircle2 size={17} />
            )}
            <span>
              <small>Review queue</small>
              <strong>
                {data.summary.needs_review
                  ? `${data.summary.needs_review} waiting`
                  : "All caught up"}
              </strong>
            </span>
          </div>
          <div className={monthlySaved >= 0 ? "wealth" : "attention"}>
            <ArrowUpRight size={17} />
            <span>
              <small>Recorded cash flow</small>
              <strong>
                {monthlySaved >= 0
                  ? `${currency(monthlySaved)} kept`
                  : `${currency(Math.abs(monthlySaved))} net outflow`}
              </strong>
              {monthlySaved < 0 && <small className="cash-flow-context">{incomeContext}</small>}
            </span>
          </div>
          <a className={connectionIssues.length ? "attention" : "healthy"} href="/settings#bank-connections">
            <Clock3 size={17} />
            <span>
              <small>Bank sync</small>
              <strong>
                {connections === null
                  ? "Status unavailable"
                  : connectionIssues.length
                    ? `${connectionIssues.length} need attention`
                    : connections.length
                      ? "No reported sync issues"
                      : "Manual balances"}
              </strong>
            </span>
          </a>
        </section>
      )}
      <OnboardingCard />
      {draft && (
        <section
          className="dashboard-edit-controls"
          aria-label="Dashboard customization"
        >
          <div>
            <strong>Edit your dashboard</strong>
            <p className="subtle">
              Drag a handle, or press Space then arrow keys to move. Show, hide,
              and edit each widget below.
            </p>
          </div>
          <div className="dashboard-edit-actions">
            <button
              className="ghost-button"
              type="button"
              onClick={() => setDraft(defaultDashboardPreferences())}
            >
              <RotateCcw size={14} />
              Reset layout
            </button>
            <button
              className="ghost-button"
              type="button"
              onClick={() => setDraft(null)}
            >
              Cancel
            </button>
            <button
              className="primary-button"
              type="button"
              onClick={saveLayout}
            >
              Save dashboard
            </button>
          </div>
        </section>
      )}
      {data && (
        <DashboardDragProvider onMove={moveWidget}>
          <div
            className={`dashboard-layout${draft ? " dashboard-editing" : " dashboard-packed"}`}
            aria-label="Dashboard widgets"
          >
            {displayed.widgets.map((widget, index) =>
              widget.visible || draft ? (
                <DashboardSortable
                  key={widget.key}
                  widget={widget}
                  index={index}
                  count={displayed.widgets.length}
                  editing={draft !== null}
                  onMove={moveWidget}
                  onToggle={() =>
                    editWidget(widget.key, { visible: !widget.visible })
                  }
                >
                  {widgetSettings(widget)}
                  {widgetContent(widget)}
                </DashboardSortable>
              ) : null,
            )}
            {!displayed.widgets.some((widget) => widget.visible) && !draft && (
              <div className="panel dashboard-empty-state">
                <h2>Your dashboard is clear</h2>
                <p className="subtle">
                  Choose Customize to show widgets again.
                </p>
              </div>
            )}
          </div>
        </DashboardDragProvider>
      )}
    </AppShell>
  );
}
