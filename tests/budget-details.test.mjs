import assert from "node:assert/strict";
import test from "node:test";
import { ApiError, componentHarness, textContent } from "./helpers/component-harness.mjs";

const button = (name) => (node) => node.type === "button" && textContent(node) === name;
const context = {
  revision: "first-revision", recurring_month_income: 4000, paycheck_overage: 2000,
  unmatched_categorized_income: 50, unmapped_recurring_income_floor: 0,
  income: { exact: true, month_total: 4000, sources: [{ id: "earner", name: "Earner", payments: 2, month_amount: 4000, cadence: "semimonthly" }] },
  cards: { cards: [], unpaid_total: 0, unbudgeted_total: 0, balance_total: 0 },
};
const line = { category_id: "food", planned_amount: 100, rollover_enabled: false, rollover_amount: 0,
  non_monthly_target: null, non_monthly_due_date: null, is_temporary: false, known_cost: null, expected_date: null, notes: null };
const budget = { ...context, id: "budget", mode: "category", expected_income: 4000, additional_income: 0,
  additional_income_label: null, extra_paycheque: null, flex_amount: 0, lines: [line] };

async function setup({ conflict = false, confirm = () => true, cards = null, unsaved = false } = {}) {
  const writes = [];
  const navigationListeners = new Map();
  const windowListeners = new Map();
  let reads = 0;
  const view = componentHarness("components/budget-manager.tsx", "BudgetManager", {
    window: { confirm, navigation: { addEventListener: (name, callback) => navigationListeners.set(name, callback), removeEventListener: (name) => navigationListeners.delete(name) },
      addEventListener: (name, callback) => windowListeners.set(name, callback), removeEventListener: (name) => windowListeners.delete(name) },
    apiFetch: async (path, init = {}) => {
      if (init.method === "PUT") { writes.push(JSON.parse(init.body)); if (conflict) throw new ApiError("Changed elsewhere", 409); return { revision: "saved-revision" }; }
      if (path === "/categories?include_archived=true") return [{ id: "food", name: "Food", group_id: "needs", group_name: "Needs", group_is_income: false, excluded_from_budget: false, flex_bucket: "flexible", color: "#888888" }];
      if (path.startsWith("/reports/spending")) return [{ category_id: "food", name: "Food", amount: 125 }, { category_id: null, name: "Uncategorized", amount: 50 }];
      if (unsaved) {
        if (!path.endsWith("/context")) throw new ApiError("No saved plan", 404);
        return { ...context, revision: "absent" };
      }
      reads += 1;
      const currentBudget = cards ? { ...budget, cards } : budget;
      return reads === 1 ? currentBudget : { ...currentBudget, revision: "other-revision", lines: [{ ...line, planned_amount: 250 }] };
    },
  });
  await view.flush();
  return { view, writes, navigationListeners, windowListeners };
}

test("budget explanations capture exact displayed draft arithmetic and include uncategorized actuals", async () => {
  const { view } = await setup();
  view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount").props.onChange({ target: { value: "200" } });
  await view.flush();
  assert.match(view.text(), /Unsaved budget changes/);
  view.find(button("Explain left over")).props.onClick();
  await view.flush();
  const details = view.find((node) => node.type === "BudgetExplanation");
  assert.equal(details.props.snapshot.income, 6050);
  assert.equal(details.props.snapshot.planned, 200);
  assert.equal(details.props.snapshot.spent, 175);
  assert.equal(details.props.snapshot.remaining, 25);
  assert.equal(details.props.snapshot.unplanned, 50);
  assert.equal(details.props.snapshot.leftOver, 5800);
  assert.equal(details.props.snapshot.dirty, true);
  view.unmount();
});

test("a stale save keeps the draft and requires explicit conflict review before retry", async () => {
  const { view, writes } = await setup({ conflict: true });
  view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount").props.onChange({ target: { value: "300" } });
  await view.flush();
  await view.find(button("Save month")).props.onClick();
  await view.flush();
  assert.equal(writes[0].expected_revision, "first-revision");
  assert.match(view.text(), /Review the other saved changes/);
  assert.match(view.text(), /\$250\.00/);
  assert.equal(view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount").props.value, "300");
  assert.equal(view.find(button("Save month")).props.disabled, true);
  view.find(button("Keep my draft after reviewing")).props.onClick();
  await view.flush();
  await view.find(button("Save month")).props.onClick();
  assert.equal(writes[1].expected_revision, "other-revision");
  view.unmount();
});

test("unsaved plan blocks canceled month navigation, browser Back and reload", async () => {
  const { view, navigationListeners, windowListeners } = await setup({ confirm: () => false });
  view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount").props.onChange({ target: { value: "300" } });
  await view.flush();
  const previousHeading = view.text();
  view.find((node) => node.type === "button" && node.props["aria-label"] === "Next month").props.onClick();
  await view.flush();
  assert.equal(view.text(), previousHeading);
  let blocked = false;
  navigationListeners.get("navigate")({ navigationType: "traverse", destination: { sameDocument: true }, cancelable: true, preventDefault() { blocked = true; } });
  assert.equal(blocked, true);
  let warned = false;
  windowListeners.get("beforeunload")({ preventDefault() { warned = true; } });
  assert.equal(warned, true);
  view.unmount();
});

test("a successful save advances the revision and clears the dirty marker", async () => {
  const { view, writes } = await setup();
  view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount").props.onChange({ target: { value: "300" } });
  await view.flush();
  await view.find(button("Save month")).props.onClick();
  await view.flush();
  assert.doesNotMatch(view.text(), /Unsaved budget changes/);
  await view.find(button("Save month")).props.onClick();
  assert.equal(writes[1].expected_revision, "saved-revision");
  view.unmount();
});

test("card details distinguish cycle payments, old balances and current-month spending without inventing a bank due date", async () => {
  const { view } = await setup({ cards: { unpaid_total: 300, unbudgeted_total: 200, balance_total: 400, unconfigured: 0,
    cards: [{ account_id: "card", name: "Synthetic card", owner_name: null, statement_day: 20, closes_on: "2026-10-20", covers_from: "2026-09-20",
      amount: 350, paid: false, outstanding: 300, unbudgeted: 200, provisional: false, balance_owed: 400,
      paid_amount: 150, statement_outstanding: 200, prior_statement_outstanding: 100, allocation_estimated: true }] } });
  view.find((node) => node.type === "button" && textContent(node).startsWith("Credit cards")).props.onClick();
  await view.flush();
  assert.match(view.text(), /Statement and payment breakdown · estimated/);
  assert.match(view.text(), /Payments applied to this cycle\$150\.00/);
  assert.match(view.text(), /This cycle still outstanding\$200\.00/);
  assert.match(view.text(), /Earlier unpaid cycles\$100\.00/);
  assert.match(view.text(), /Outstanding already in this month’s spending\$100\.00/);
  assert.match(view.text(), /no bank due date is configured/);
  view.unmount();
});


test("opening an unsaved month does not mark the draft dirty", async () => {
  const { view, writes, windowListeners } = await setup({ unsaved: true });
  assert.doesNotMatch(view.text(), /Unsaved budget changes|Flex budget/);
  assert.equal(windowListeners.has("beforeunload"), false);
  assert.equal(writes.length, 0);
  view.find((node) => node.type === "input" && node.props["aria-label"] === "Food planned amount")
    .props.onChange({ target: { value: "100" } });
  await view.flush();
  assert.match(view.text(), /Unsaved budget changes/);
  view.unmount();
});
