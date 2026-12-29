import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { ApiError, componentHarness, deferred, textContent } from "./helpers/component-harness.mjs";

const buttonNamed = (label) => (node) => node.type === "button" && textContent(node) === label;

test("narrow budget cards retain an explicit row for temporary controls", () => {
  const css = readFileSync(new URL("../app/globals.css", import.meta.url), "utf8");
  assert.ok(
    css.match(/"temporary temporary temporary"/g)?.length >= 2,
    "Both ordinary and target-bearing budget cards need the temporary row",
  );
});

test("budget metric notes use card-like corners and wrap their full text", () => {
  const css = readFileSync(new URL("../app/globals.css", import.meta.url), "utf8");
  const rule = css.match(
    /\.workspace-budget \.budget-metrics > \.budget-metric > small \{([\s\S]*?)\}/g,
  )?.at(-1) ?? "";

  assert.match(rule, /width:\s*100%/);
  assert.match(rule, /border-radius:\s*12px/);
  assert.match(rule, /white-space:\s*normal/);
  assert.match(rule, /overflow:\s*visible/);
});

async function ledgerHarness(target, fail = false) {
  let reloads = 0;
  let listReads = 0;
  const deleted = [];
  let rows = [
    { id: "real", name: "Household", role: "owner", is_sandbox: false, cloned_at: null },
    { id: "active", name: "Copy", role: "owner", is_sandbox: true, cloned_at: null },
    { id: "inactive", name: "Copy", role: "owner", is_sandbox: true, cloned_at: null },
  ];
  const view = componentHarness("components/ledger-switcher.tsx", "LedgerSwitcher", {
    props: { currentId: "active" },
    window: { location: { reload() { reloads += 1; } } },
    apiFetch: async (path, init = {}) => {
      if (path === "/households/ledgers") {
        listReads += 1;
        return rows;
      }
      assert.equal(path, "/households/sandboxes/" + target);
      assert.equal(init.method, "DELETE");
      if (fail) throw new Error("Deletion failed");
      deleted.push(target);
      rows = rows.filter((row) => row.id !== target);
    },
  });
  await view.flush();
  view.find((node) => node.type === "button" && node.props.title === "Switch ledger").props.onClick();
  await view.flush();
  const row = view.find((node) => node.type === "li" && node.key === target);
  view.find((node) => node.type === "button" && node.props["aria-label"] === "Delete Copy", row).props.onClick();
  await view.flush();
  return { view, deleted, reloads, listReads };
}

test("deleting the active sandbox reloads the whole session, using its ID even with duplicate names", async () => {
  const result = await ledgerHarness("active");
  assert.deepEqual(result.deleted, ["active"]);
  assert.equal(result.reloads, 1);
  assert.equal(result.listReads, 1, "An active deletion must not only refresh the switcher list");
  result.view.unmount();
});

test("deleting an inactive sandbox refreshes the list without navigating", async () => {
  const result = await ledgerHarness("inactive");
  assert.deepEqual(result.deleted, ["inactive"]);
  assert.equal(result.reloads, 0);
  assert.equal(result.listReads, 2);
  assert.equal(result.view.all((node) => node.type === "li" && node.key === "inactive").length, 0);
  result.view.unmount();
});

test("failed active-sandbox deletion keeps the current session and shows the error", async () => {
  const result = await ledgerHarness("active", true);
  assert.equal(result.reloads, 0);
  assert.deepEqual(result.deleted, []);
  assert.match(result.view.text(), /Deletion failed/);
  result.view.unmount();
});

function keyEvent(key) {
  return {
    key, metaKey: false, ctrlKey: false, altKey: false, nativeEvent: { isComposing: false },
    defaultPrevented: false, stopped: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() { this.stopped = true; },
  };
}

test("closed-select Escape reaches its dialog, while open Escape closes only the popup", async () => {
  const view = componentHarness("components/select-field.tsx", "SelectField", {
    props: { ariaLabel: "Category", value: "one", options: [{ value: "one", label: "One" }], onChange() {} },
  });
  const trigger = () => view.find((node) => node.props.role === "combobox");
  const closedEscape = keyEvent("Escape");
  trigger().props.onKeyDown(closedEscape);
  assert.equal(closedEscape.stopped, false);
  assert.equal(closedEscape.defaultPrevented, false);
  trigger().props.onKeyDown(keyEvent("Enter"));
  await view.flush();
  assert.equal(trigger().props["aria-expanded"], true);
  const openEscape = keyEvent("Escape");
  trigger().props.onKeyDown(openEscape);
  await view.flush();
  assert.equal(openEscape.stopped, true);
  assert.equal(openEscape.defaultPrevented, true);
  assert.equal(trigger().props["aria-expanded"], false);
  view.unmount();
});

function monthContext(extra = false, adaptive = 0) {
  const recurring = extra ? 3000 : 2000;
  return {
    baseline_month_expected_income: recurring,
    actual_categorized_income: recurring + adaptive,
    adaptive_income_adjustment: adaptive,
    paycheck_overage: 0,
    other_categorized_income: adaptive,
    unmapped_recurring_income_floor: recurring,
    matched_paycheck_income: 0,
    unmatched_categorized_income: recurring + adaptive,
    month_expected_income: recurring + adaptive,
    income: {
      month_total: recurring, average_total: 2166.67, exact: true,
      has_extra_paycheque: extra,
      sources: [{
        id: "salary", name: "Salary", amount: 1000, cadence: "biweekly",
        payments: extra ? 3 : 2, baseline_payments: 2,
        month_amount: extra ? 3000 : 2000, monthly_average: 2166.67,
      }],
    },
    cards: { cards: [], due_total: 0, unpaid_total: 0, unbudgeted_total: 0, balance_total: 0, unconfigured: 0 },
  };
}

async function budgetHarness(overrideRequests, initialContext = monthContext(), budgetResponses = [], spendingRows = [], extraCategories = []) {
  const writes = [];
  const contextPaths = [];
  const view = componentHarness("components/budget-manager.tsx", "BudgetManager", {
    apiFetch: async (path, init = {}) => {
      if (init.method === "PUT") {
        writes.push({ path, body: JSON.parse(init.body) });
        return {};
      }
      if (path === "/categories?include_archived=true") return [{
        id: "food", name: "Food", group_id: "needs", group_name: "Needs",
        group_is_income: false, excluded_from_budget: false, color: "#888888", flex_bucket: "flexible",
      }, ...extraCategories];
      if (path.startsWith("/reports/spending?")) return spendingRows;
      if (path.includes("/context")) {
        contextPaths.push(path);
        if (path.endsWith("?extra_paycheque=true")) {
          assert.ok(overrideRequests.length, "Unexpected override refresh");
          return overrideRequests.shift().promise;
        }
        return initialContext;
      }
      assert.match(path, /^\/budgets\/\d{4}-\d{2}-01$/);
      if (budgetResponses.length) {
        const budget = budgetResponses.shift();
        if (budget === null) throw new ApiError("No saved budget", 404);
        return { ...initialContext, ...budget };
      }
      return {
        ...initialContext,
        mode: "category", expected_income: 2000, extra_paycheque: false, flex_amount: 0,
        lines: [{ category_id: "food", planned_amount: 100, rollover_enabled: false, rollover_amount: 0, non_monthly_target: null, non_monthly_due_date: null }],
      };
    },
  });
  await view.flush();
  return { view, writes, contextPaths };
}

test("saved budget uses its embedded paycheck context without a duplicate request", async () => {
  const { view, contextPaths } = await budgetHarness([], monthContext(true), [{
    mode: "category", expected_income: 2000, extra_paycheque: true, flex_amount: 0, lines: [],
  }]);
  assert.deepEqual(contextPaths, []);
  assert.equal(view.find(buttonNamed("Three")).props["aria-pressed"], true);
  assert.match(view.text(), /\$3,000/);
  assert.equal(view.find(buttonNamed("Save month")).props.disabled, false);
  view.unmount();
});

test("unsaved budget fetches calendar context once and preserves a subsequent paycheck override", async () => {
  const override = deferred();
  const { view, contextPaths, writes } = await budgetHarness([override], monthContext(), [null]);
  assert.equal(contextPaths.length, 1);
  assert.ok(contextPaths[0].endsWith("/context"));
  view.find(buttonNamed("Three")).props.onClick();
  await view.flush();
  assert.equal(contextPaths.length, 2);
  override.resolve(monthContext(true));
  await view.flush();
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();
  assert.equal(writes[0].body.expected_income, 3000);
  assert.equal(writes[0].body.extra_paycheque, true);
  view.unmount();
});

test("uncategorized spending reduces budget Remaining and Left over without changing income or plan", async () => {
  const { view, writes } = await budgetHarness([], monthContext(), [{
    mode: "category", expected_income: 2000, extra_paycheque: false, flex_amount: 0,
    lines: [{ category_id: "food", planned_amount: 1780.50, rollover_enabled: true, rollover_amount: 20 }],
  }], [
    { category_id: "food", name: "Food", amount: 125 },
    { category_id: null, name: "Uncategorized", amount: 100 },
  ]);
  assert.match(view.text(), /Spent\$225\.00/);
  assert.match(view.text(), /Remaining\$1,575\.50/);
  assert.match(view.text(), /Left over\$119\.50/);
  assert.match(view.text(), /Uncategorized spending: \$100\.00/);
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();
  assert.equal(writes[0].body.expected_income, 2000);
  assert.equal(writes[0].body.lines[0].planned_amount, 1780.50);
  assert.equal(writes[0].body.lines[0].rollover_enabled, true);
  assert.equal(writes[0].body.lines.length, 1, "Uncategorized activity must not create a budget category");
  view.unmount();
});

test("financial charts show their empty states without invented account history", () => {
  const charts = { NetWorthChart: /Net worth history begins/, CashFlowChart: /Cash-flow reporting starts/ };
  for (const [name, message] of Object.entries(charts)) {
    const view = componentHarness("components/financial-charts.tsx", name, {
      props: { data: [] }, mocks: { recharts: {} },
    });
    assert.match(view.text(), message);
    view.unmount();
  }
});

test("archived budget categories retain saved plans and actuals without showing unused archived categories", async () => {
  const archived = (id, name) => ({
    id, name, group_id: "needs", group_name: "Needs", group_is_income: false,
    excluded_from_budget: false, is_archived: true, color: "#888888", flex_bucket: "fixed",
  });
  const line = (category_id, planned_amount, rollover_amount = 0) => ({
    category_id, planned_amount, rollover_amount, rollover_enabled: true,
    non_monthly_target: null, non_monthly_due_date: null, is_temporary: false,
    known_cost: null, expected_date: null, notes: null,
  });
  const { view, writes } = await budgetHarness([], monthContext(), [{
    mode: "category", expected_income: 2000, extra_paycheque: false, flex_amount: 0,
    lines: [line("food", 100), line("old-plan", 200, 20), line("old-zero", 0)],
  }], [
    { category_id: "food", name: "Food", amount: 25 },
    { category_id: "old-plan", name: "Old plan", amount: 50 },
    { category_id: "old-actual", name: "Old activity", amount: 10 },
    { category_id: null, name: "Uncategorized", amount: 5 },
  ], [
    archived("old-plan", "Old plan"), archived("old-actual", "Old activity"),
    archived("old-zero", "Old zero plan"), archived("unused", "Unused archived"),
  ]);
  assert.match(view.text(), /Planned\$300\.00/);
  assert.match(view.text(), /Spent\$90\.00/);
  assert.match(view.text(), /Remaining\$230\.00/);
  assert.match(view.text(), /Left over\$1,685\.00/);
  assert.match(view.text(), /Old planNeeds · fixed · Archived/);
  assert.match(view.text(), /Old activityNeeds · fixed · Archived/);
  assert.match(view.text(), /Old zero planNeeds · fixed · Archived/);
  assert.doesNotMatch(view.text(), /Unused archived/);
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();
  assert.equal(writes[0].body.expected_income, 2000);
  const saved = new Map(writes[0].body.lines.map((item) => [item.category_id, item]));
  assert.equal(saved.get("old-plan").planned_amount, 200);
  assert.equal(saved.get("old-plan").rollover_enabled, true);
  assert.equal(saved.get("old-zero").planned_amount, 0);
  assert.equal(saved.get("old-actual").planned_amount, 0);
  assert.equal(saved.has("unused"), false);
  view.unmount();
});

test("settled categorized income above the recurring plan raises the displayed month", async () => {
  const { view } = await budgetHarness([], monthContext(false, 50));
  assert.match(view.text(), /\$2,050/);
  assert.match(view.text(), /\+\$50\.00 additional income/);
  assert.match(view.text(), /Other categorized income \$50\.00/);
  assert.match(view.text(), /Left over\$1,950\.00/);
  assert.match(view.text(), /Includes \$50\.00 additional income/);
  view.unmount();
});

test("saving a two-paycheck month persists its exact count, not the annualized fallback", async () => {
  const annualizedBudget = {
    mode: "category", expected_income: 2166.67, extra_paycheque: false,
    flex_amount: 0, lines: [],
  };
  const { view, writes } = await budgetHarness([], monthContext(false, 0), [annualizedBudget]);
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();

  assert.equal(writes[0].body.expected_income, 2000);
  view.unmount();
});

test("who earns what shows the selected month's checks instead of an annualized average", async () => {
  const view = componentHarness("components/income-sources.tsx", "IncomeSources", {
    props: {
      monthIncome: {
        month_total: 4000,
        exact: true,
        sources: [{
          id: "alex", payments: 2, month_amount: 4000,
          has_paycheck_identity: true,
        }],
      },
    },
    apiFetch: async (path) => {
      assert.equal(path, "/income-sources");
      return {
        monthly_total: 4333.33,
        sources: [{
          id: "alex", name: "Alex", amount: 2000, cadence: "biweekly",
          is_active: true, first_paid_on: "2026-01-02", notes: null,
          monthly_equivalent: 4333.33, cadence_label: "every 2 weeks",
          extra_paycheque_months: 2, paycheck_identity_count: 1,
        }],
      };
    },
  });
  await view.flush();

  assert.match(view.text(), /\$4,000\.00/);
  assert.match(view.text(), /2 paychecks this month/);
  assert.match(view.text(), /1 paycheck ID/);
  assert.doesNotMatch(view.text(), /annualized monthly average/i);
  view.unmount();
});

test("a completed deposit can map its reusable identity to an earner", async () => {
  const writes = [];
  const transaction = {
    id: "deposit", account_id: "checking", category_id: "income",
    merchant_name: "Payroll", original_description: "PAYROLL ACH", amount: "4000.00",
    posted_date: "2026-09-18", budget_month: null,
    effective_budget_month: "2026-09-01", pending: false, is_manual: false,
    excluded_from_budget: false, is_transfer: false, notes: null, reviewed: true,
    categorization_source: "manual", income_source_id: null, income_source_name: null,
    tags: [], is_split: false, parent_transaction_id: null, splits: [],
  };
  const view = componentHarness("components/transaction-manager.tsx", "TransactionDialog", {
    props: {
      accounts: [{ id: "checking", name: "Checking", kind: "asset" }],
      categories: [{ id: "income", name: "Pay", group_name: "Income" }],
      tags: [], transaction,
      incomeSources: [{
        id: "alex", name: "Alex", amount: 2000,
        cadence_label: "every 2 weeks", is_active: true,
      }],
      onClose() {}, onSaved() {},
    },
    apiFetch: async (path, init = {}) => {
      if (path.includes("/paycheck-preview")) return {
        merchant_identity: "payroll", matching_count: 1, matches: [], month: "2026-09-01",
        income_source_id: "alex", configured_per_check: "2000", transaction_overage: "2000", expected_income_change: "2000",
      };
      writes.push({ path, method: init.method, body: JSON.parse(init.body) });
      return { ...transaction, income_source_id: "alex", income_source_name: "Alex" };
    },
  });
  await view.flush();
  const paycheckSelect = view.find(
    (node) => node.type === "div" && node.props.className === "field full paycheck-mapping",
  );
  view.find((node) => node.type === "select", paycheckSelect).props.onChange({
    target: { value: "alex" },
  });
  await view.flush();
  await view.find((node) => node.type === "form").props.onSubmit({ preventDefault() {} });
  await view.flush();

  assert.deepEqual(writes, [{
    path: "/transactions/deposit/income-source",
    method: "PUT",
    body: { income_source_id: "alex" },
  }]);
  view.unmount();
});

test("one-time income and temporary cost metadata survive the full budget save", async () => {
  const { view, writes } = await budgetHarness([]);
  const oneTimeLabel = view.find(
    (node) => node.type === "label" && textContent(node).includes("One-time income this month"),
  );
  view.find((node) => node.type === "input", oneTimeLabel).props.onChange({
    target: { value: "50" },
  });
  view.find((node) => node.type === "input" && node.props.placeholder?.startsWith("Reimbursement")).props.onChange({
    target: { value: "Synthetic Venmo" },
  });
  view.find(
    (node) => node.type === "input" && node.props["aria-label"] === "Food is a temporary one-time budget line",
  ).props.onChange({ target: { checked: true } });
  await view.flush();
  view.find(
    (node) => node.type === "input" && node.props["aria-label"] === "Food known cost",
  ).props.onChange({ target: { value: "125.75" } });
  await view.flush();
  view.find(
    (node) => node.type === "input" && node.props["aria-label"] === "Food expected date",
  ).props.onChange({ target: { value: "2026-09-28" } });
  await view.flush();
  view.find(
    (node) => node.type === "input" && node.props["aria-label"] === "Food one-time notes",
  ).props.onChange({ target: { value: "Synthetic fixture" } });
  await view.flush();
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();

  assert.equal(writes.length, 1);
  assert.equal(writes[0].body.additional_income, 50);
  assert.equal(writes[0].body.additional_income_label, "Synthetic Venmo");
  assert.deepEqual(
    {
      is_temporary: writes[0].body.lines[0].is_temporary,
      known_cost: writes[0].body.lines[0].known_cost,
      expected_date: writes[0].body.lines[0].expected_date,
      notes: writes[0].body.lines[0].notes,
    },
    {
      is_temporary: true,
      known_cost: 125.75,
      expected_date: "2026-09-28",
      notes: "Synthetic fixture",
    },
  );
  view.unmount();
});

test("copying a prior plan resets one-time income and skips temporary lines", async () => {
  const ordinary = {
    mode: "category", expected_income: 2000, additional_income: 0,
    additional_income_label: null, extra_paycheque: false, flex_amount: 0,
    lines: [{ category_id: "food", planned_amount: 100, rollover_enabled: false, rollover_amount: 0, non_monthly_target: null, non_monthly_due_date: null, is_temporary: false, known_cost: null, expected_date: null, notes: null }],
  };
  const prior = {
    ...ordinary,
    additional_income: 99,
    additional_income_label: "Old one-off",
    lines: [{ category_id: "food", planned_amount: 250, rollover_enabled: false, rollover_amount: 0, non_monthly_target: null, non_monthly_due_date: null, is_temporary: true, known_cost: 275, expected_date: "2026-08-20", notes: "Do not copy" }],
  };
  const { view, writes } = await budgetHarness([], monthContext(), [ordinary, prior]);
  view.find(
    (node) => node.type === "button" && textContent(node).includes("Copy previous month"),
  ).props.onClick();
  await view.flush();
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();

  assert.equal(writes.length, 1);
  assert.equal(writes[0].body.additional_income, 0);
  assert.equal(writes[0].body.additional_income_label, null);
  assert.deepEqual(
    {
      planned_amount: writes[0].body.lines[0].planned_amount,
      is_temporary: writes[0].body.lines[0].is_temporary,
      known_cost: writes[0].body.lines[0].known_cost,
      expected_date: writes[0].body.lines[0].expected_date,
      notes: writes[0].body.lines[0].notes,
    },
    {
      planned_amount: 0,
      is_temporary: false,
      known_cost: null,
      expected_date: null,
      notes: null,
    },
  );
  view.unmount();
});

test("planned obligations require an explicit schedule and save it separately from detection", async () => {
  const writes = [];
  const view = componentHarness("components/planned-obligations.tsx", "PlannedObligations", {
    apiFetch: async (path, init = {}) => {
      if (init.method === "POST") {
        writes.push({ path, body: JSON.parse(init.body) });
        return {};
      }
      if (path === "/obligations") return [];
      if (path === "/categories") return [];
      if (path === "/accounts") return [];
      throw new Error("Unexpected API request: " + path);
    },
  });
  await view.flush();
  view.find(
    (node) => node.type === "button" && textContent(node).includes("Add an obligation"),
  ).props.onClick();
  await view.flush();
  view.find((node) => node.type === "input" && node.props.placeholder === "Rent").props.onChange({
    target: { value: "Synthetic rent" },
  });
  await view.flush();
  const amountLabel = view.find(
    (node) => node.type === "label" && textContent(node).includes("Amount"),
  );
  view.find((node) => node.type === "input", amountLabel).props.onChange({
    target: { value: "1500.00" },
  });
  await view.flush();
  const dateInputs = view.all((node) => node.type === "input" && node.props.type === "date");
  dateInputs[0].props.onChange({ target: { value: "2026-09-01" } });
  await view.flush();
  const updatedDateInputs = view.all((node) => node.type === "input" && node.props.type === "date");
  updatedDateInputs[1].props.onChange({ target: { value: "2026-09-02" } });
  await view.flush();
  view.all((node) => node.type === "input" && node.props.type === "date")[2].props.onChange({
    target: { value: "2027-08-02" },
  });
  await view.flush();
  const form = view.find((node) => node.type === "form");
  await form.props.onSubmit({ preventDefault() {} });
  await view.flush();

  assert.equal(writes.length, 1);
  assert.equal(writes[0].path, "/obligations");
  assert.deepEqual(writes[0].body, {
    name: "Synthetic rent",
    amount: 1500,
    cadence: "monthly",
    start_date: "2026-09-01",
    first_due_date: "2026-09-02",
    end_date: "2027-08-02",
    category_id: null,
    account_id: null,
    is_active: true,
  });
  view.unmount();
});

test("planned-obligation load failures are visible and cannot be mistaken for an empty list", async () => {
  let attempts = 0;
  const view = componentHarness("components/planned-obligations.tsx", "PlannedObligations", {
    apiFetch: async () => {
      attempts += 1;
      throw new Error("Obligations unavailable");
    },
  });
  await view.flush();

  assert.match(view.text(), /Obligations unavailable/);
  assert.doesNotMatch(view.text(), /No planned obligations yet/);
  assert.equal(
    view.find((node) => node.type === "button" && textContent(node).includes("Add an obligation")).props.disabled,
    true,
  );
  view.find(buttonNamed("Retry obligations")).props.onClick();
  await view.flush();
  assert.ok(attempts >= 6, "Retry must issue a fresh three-request load");
  view.unmount();
});

test("stale recurring detections stay visible but do not inflate projections", async () => {
  const recurring = (id, direction, amount, stale) => ({
    id,
    display_name: id,
    direction,
    cadence: "monthly",
    average_amount: String(amount),
    last_amount: String(amount),
    occurrences: 3,
    confidence: "0.90",
    last_seen: "2026-07-01",
    last_observed_status: stale ? "stale" : "current",
    is_stale: stale,
    next_due: "9999-12-31",
    next_due_is_estimate: true,
    detection_basis: "transaction_pattern",
    category_id: null,
    category_name: null,
    account_name: null,
    is_active: true,
  });
  const view = componentHarness("components/recurring-manager.tsx", "RecurringManager", {
    window: {
      setTimeout(callback) { callback(); return 1; },
      clearTimeout() {},
    },
    apiFetch: async (path) => {
      if (path === "/auth/me") return { role: "viewer" };
      if (path.startsWith("/recurring?")) {
        return [
          recurring("Current bill", "outflow", 200, false),
          recurring("Stale bill", "outflow", 100, true),
          recurring("Current income", "inflow", 500, false),
          recurring("Stale income", "inflow", 1000, true),
        ];
      }
      throw new Error("Unexpected API request: " + path);
    },
  });
  await view.flush();

  const summary = view.find(
    (node) => node.type === "section" && node.props["aria-label"] === "Recurring plan summary",
  );
  assert.match(textContent(summary), /Monthly bills\$200\.00/);
  assert.match(textContent(summary), /Recurring income\$500\.00/);
  assert.match(textContent(summary), /Income coverage250%/);
  assert.match(view.text(), /Stale bill/);
  assert.match(view.text(), /Stale pattern/);
  view.unmount();
});

test("paycheck refresh failure blocks Save, shows retry, and preserves edits until matching context succeeds", async () => {
  const failure = deferred();
  const retry = deferred();
  const { view, writes } = await budgetHarness([failure, retry]);
  const amount = () => view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount");
  amount().props.onChange({ target: { value: "275" } });
  view.find(buttonNamed("Three")).props.onClick();
  await view.flush();
  const save = () => view.find(buttonNamed("Save month"));
  assert.equal(save().props.disabled, true, "Save must be disabled while the new total is unresolved");
  await save().props.onClick();
  assert.equal(writes.length, 0, "The handler itself must guard incomplete context");
  failure.reject(new Error("Paycheck totals unavailable"));
  await view.flush();
  assert.equal(save().props.disabled, true);
  assert.match(view.text(), /Paycheck totals unavailable/);
  assert.equal(amount().props.value, "275", "Context failure must not reload or erase the category draft");
  view.find(buttonNamed("Retry paycheck totals")).props.onClick();
  await view.flush();
  assert.equal(save().props.disabled, true);
  retry.resolve(monthContext(true));
  await view.flush();
  assert.equal(save().props.disabled, false);
  assert.match(view.text(), /\$3,000/);
  await save().props.onClick();
  await view.flush();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].body.extra_paycheque, true);
  assert.equal(writes[0].body.expected_income, 3000, "Persist the selected month's exact paycheck count");
  assert.equal(writes[0].body.lines[0].planned_amount, 275);
  view.unmount();
});

test("a late Three-paycheck response cannot replace the selected Two-paycheck context", async () => {
  const delayed = deferred();
  const { view, writes } = await budgetHarness([delayed]);
  view.find(buttonNamed("Three")).props.onClick();
  await view.flush();
  view.find(buttonNamed("Two")).props.onClick();
  await view.flush();
  delayed.resolve(monthContext(true));
  await view.flush();
  assert.equal(view.find(buttonNamed("Two")).props["aria-pressed"], true);
  assert.doesNotMatch(view.text(), /\$3,000/);
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();
  assert.equal(writes.length, 1);
  assert.equal(writes[0].body.extra_paycheque, false);
  view.unmount();
});

test("a failed override from the previous month cannot block or overwrite the new month", async () => {
  const delayed = deferred();
  const { view, writes, contextPaths } = await budgetHarness([delayed]);
  view.find(buttonNamed("Three")).props.onClick();
  await view.flush();
  const oldMonthPath = contextPaths.at(-1).split("/context")[0];
  view.find((node) => node.type === "button" && node.props["aria-label"] === "Next month").props.onClick();
  await view.flush();
  delayed.reject(new Error("Previous month failed"));
  await view.flush();
  assert.doesNotMatch(view.text(), /Previous month failed/);
  assert.equal(view.find(buttonNamed("Save month")).props.disabled, false);
  await view.find(buttonNamed("Save month")).props.onClick();
  await view.flush();
  assert.equal(writes.length, 1);
  assert.notEqual(writes[0].path, oldMonthPath);
  assert.equal(writes[0].body.extra_paycheque, false);
  view.unmount();
});

for (const configured of [true, false]) {
  test("settings does not claim the " + (configured ? "configured" : "missing") + " AI endpoint is local", async () => {
    const view = componentHarness("components/settings-manager.tsx", "SettingsManager", {
      mocks: { "next/image": { __esModule: true, default: "test-image" } },
      apiFetch: async (path) => {
        if (path === "/system/ai") return { configured, model: configured ? "configured-model" : null };
        if (path === "/system/ai/config") return null;
        if (path === "/system/ai/models") return { ok: true, models: [] };
        if (["/households/members", "/plaid/connections", "/accounts"].includes(path)) return [];
        if (path === "/plaid/status") return { configured: false, environment: "sandbox", connections_in_use: 0 };
        if (path === "/auth/me") return { role: "viewer", user: { mfa_enabled: false } };
        if (path === "/system/worker") return { online: true, queued_jobs: 0 };
        throw new Error("Unexpected API request: " + path);
      },
    });
    await view.flush();
    assert.match(view.text(), /AI endpoint/);
    assert.doesNotMatch(view.text(), /local AI endpoint/);
    view.unmount();
  });
}

for (const [label, connectionId, confirmed, expectOpen, expectAsked] of [
  ["a declined fresh connection never opens Plaid", undefined, false, false, true],
  ["an accepted fresh connection opens Plaid", undefined, true, true, true],
  ["Reconnect opens Plaid without the new-slot warning", "existing", false, true, false],
]) {
  test("plaid link: " + label, async () => {
    const asked = [];
    let opened = 0;
    const view = componentHarness("components/plaid-link-button.tsx", "PlaidLinkButton", {
      props: { connectionId },
      window: {
        confirm(message) { asked.push(message); return confirmed; },
        location: { pathname: "/settings", search: "" },
      },
      mocks: {
        "react-plaid-link": { usePlaidLink: () => ({ open() { opened += 1; }, ready: true }) },
        "@/lib/plaid-link": { savePendingLink() {}, clearPendingLink() {}, completePlaidLink() {} },
      },
      apiFetch: async () => ({ link_token: "link-sandbox-test" }),
    });
    await view.flush();
    view.find((node) => node.type === "button" && /Connect with Plaid/.test(textContent(node))).props.onClick();
    assert.equal(opened, expectOpen ? 1 : 0);
    assert.equal(asked.length, expectAsked ? 1 : 0);
    if (expectAsked) assert.match(asked[0], /removing the connection later does not give it back/);
    view.unmount();
  });
}
