import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness, deferred, textContent } from "./helpers/component-harness.mjs";

const deposit = { id: "old-deposit", account_id: "checking", category_id: null, merchant_name: "Payroll", original_description: "Payroll", amount: "4000", posted_date: "2020-09-02", pending: false, is_manual: false, excluded_from_budget: false, is_transfer: false, is_split: false, parent_transaction_id: null, reviewed: true, tags: [], splits: [] };
const pageResult = (transactions = [], total = transactions.length) => ({ transactions, total, income: "4000", spending: "100", not_counted: 0, household_transactions: 900, needs_review: 0, ai_suggestions: 0, excluded: 0 });

async function managerHarness(search, locationSearch = "", { patch, focus } = {}) {
  const timers = new Map();
  const requests = [];
  let serial = 0;
  const view = componentHarness("components/transaction-manager.tsx", "TransactionManager", {
    window: {
      location: { search: locationSearch }, localStorage: { getItem() { return null; } },
      setTimeout(callback, delay) { const id = ++serial; timers.set(id, { callback, delay }); return id; },
      clearTimeout(id) { timers.delete(id); },
    },
    document: { querySelector: (selector) => ({ focus: (options) => focus?.(selector, options), scrollIntoView() {} }) },
    apiFetch: async (path, init = {}) => {
      requests.push({ path, init });
      if (path.startsWith("/transactions/search?")) return search(path, init);
      if (init.method === "PATCH" && patch) return patch(path, init);
      if (path === "/transactions/old-deposit") return deposit;
      if (path === "/auth/me") return { role: "owner" };
      if (path === "/accounts") return [{ id: "checking", name: "Checking", kind: "asset" }];
      if (path === "/categories?include_archived=true" || path === "/categories/tags") return [];
      if (path === "/income-sources") return { sources: [{ id: "alex", name: "Alex", amount: "2000", cadence_label: "every 2 weeks", is_active: true }] };
      if (path === "/system/ai") return { configured: false };
      if (path === "/system/worker") return { online: true };
      if (path === "/transactions/ai-review/progress") return { state: "idle" };
      throw new Error(`Unexpected request ${path}`);
    },
  });
  await view.flush();
  const runRequests = async () => {
    for (const [id, timer] of [...timers]) {
      if (timer.delay > 250) continue;
      timers.delete(id); timer.callback();
    }
    await view.flush();
  };
  return { view, requests, runRequests };
}

test("transaction search uses all-history totals and pages through the API", async () => {
  const { view, requests, runRequests } = await managerHarness(() => pageResult([deposit], 501));
  await runRequests();
  assert.match(view.text(), /1–1 of 501/);
  assert.match(view.text(), /\+\$4,000\.00/);
  assert.match(view.text(), /Totals include all 501 matching rows/);
  view.find((node) => node.type === "button" && textContent(node) === "Next").props.onClick();
  await view.flush(); await runRequests();
  assert.ok(requests.some(({ path }) => path.includes("offset=50")));
  assert.ok(!requests.some(({ path }) => path.includes("limit=500")));
  view.find((node) => node.props["aria-label"] === "Search transactions").props.onChange({ target: { value: "Ancient" } });
  await view.flush(); await runRequests(); await runRequests();
  assert.ok(requests.at(-1).path.includes("search=Ancient"));
  assert.ok(requests.at(-1).path.includes("offset=0"));
  view.unmount();
});

test("a cancelled old search cannot overwrite a newer response or totals", async () => {
  const old = deferred();
  const { view, requests, runRequests } = await managerHarness((path) => path.includes("search=new") ? pageResult([{ ...deposit, merchant_name: "New result" }], 1) : old.promise);
  await runRequests();
  view.find((node) => node.props["aria-label"] === "Search transactions").props.onChange({ target: { value: "new" } });
  await view.flush(); await runRequests();
  assert.equal(requests.find(({ path }) => path.startsWith("/transactions/search")).init.signal.aborted, true);
  assert.match(view.text(), /New result/);
  old.resolve(pageResult([{ ...deposit, merchant_name: "Stale result" }], 700));
  await view.flush();
  assert.doesNotMatch(view.text(), /Stale result|700 matching/);
  assert.match(view.text(), /1 matching rows/);
  view.unmount();
});

test("deep links fetch their exact transaction independently of the visible page", async () => {
  const { view, requests, runRequests } = await managerHarness(() => pageResult([]), "?transaction_id=old-deposit");
  await runRequests();
  assert.ok(requests.some(({ path }) => path === "/transactions/old-deposit"));
  const editor = view.find((node) => typeof node.type === "function" && node.type.name === "TransactionDialog");
  assert.equal(editor.props.transaction.id, "old-deposit");
  view.unmount();
});

test("eligible deposits expose a paycheck action, pending and transfers do not", async () => {
  const { view, runRequests } = await managerHarness(() => pageResult([deposit, { ...deposit, id: "pending", pending: true }, { ...deposit, id: "transfer", is_transfer: true }]));
  await runRequests();
  const actions = view.all((node) => node.type === "button" && textContent(node) === "Mark as paycheck");
  assert.equal(actions.length, 1);
  actions[0].props.onClick({ stopPropagation() {} });
  await view.flush();
  const editor = view.find((node) => typeof node.type === "function" && node.type.name === "TransactionDialog");
  assert.equal(editor.props.focusPaycheck, true);
  assert.equal(editor.props.transaction.id, deposit.id);
  view.unmount();
});

test("failed paycheck preview blocks mapping and leaves configured income untouched", async () => {
  const writes = [];
  const view = componentHarness("components/transaction-manager.tsx", "TransactionDialog", {
    props: { transaction: deposit, accounts: [{ id: "checking", kind: "asset" }], categories: [], tags: [], incomeSources: [{ id: "alex", name: "Alex", amount: "2000", cadence_label: "every 2 weeks", is_active: true }], onClose() {}, onSaved() {} },
    apiFetch: async (path, init = {}) => { if (!init.method) throw new Error("Preview unavailable"); writes.push(path); },
  });
  view.find((node) => node.props.id === "paycheck-income-source").props.onChange({ target: { value: "alex" } });
  await view.flush();
  assert.match(view.text(), /Preview unavailable/);
  assert.equal(view.find((node) => node.type === "button" && node.props.type === "submit").props.disabled, true);
  await view.find((node) => node.type === "form").props.onSubmit({ preventDefault() {} });
  assert.deepEqual(writes, []);
  view.unmount();
});

test("pending filter requests cannot announce that the household review queue is cleared", async () => {
  const pending = deferred();
  const { view, runRequests } = await managerHarness((path) => path.includes("search=next")
    ? pending.promise : { ...pageResult([deposit]), needs_review: 5 });
  await runRequests();
  assert.match(view.text(), /5 transactions to review/);
  view.find((node) => node.props["aria-label"] === "Search transactions").props.onChange({ target: { value: "next" } });
  await view.flush();
  assert.doesNotMatch(view.text(), /That is everything reviewed/);
  await runRequests();
  assert.doesNotMatch(view.text(), /That is everything reviewed/);
  pending.resolve({ ...pageResult([]), needs_review: 5 });
  await view.flush();
  assert.doesNotMatch(view.text(), /That is everything reviewed/);
  view.unmount();
});

test("failed searches cannot announce an empty review queue", async () => {
  const { view, runRequests } = await managerHarness((path) => {
    if (path.includes("search=broken")) throw new Error("Search unavailable");
    return { ...pageResult([deposit]), needs_review: 5 };
  });
  await runRequests();
  view.find((node) => node.props["aria-label"] === "Search transactions").props.onChange({ target: { value: "broken" } });
  await view.flush(); await runRequests();
  assert.match(view.text(), /Search unavailable/);
  assert.doesNotMatch(view.text(), /That is everything reviewed/);
  view.unmount();
});

test("mapping validation preserves edits and leaves Save available for recovery", async () => {
  const writes = [];
  const view = componentHarness("components/transaction-manager.tsx", "TransactionDialog", {
    props: { transaction: deposit, accounts: [{ id: "checking", kind: "asset" }], categories: [], tags: [], incomeSources: [{ id: "alex", name: "Alex", amount: "2000", cadence_label: "every 2 weeks", is_active: true }], onClose() {}, onSaved() {} },
    apiFetch: async (path, init = {}) => {
      if (!init.method) return { merchant_identity: "payroll", matching_count: 1, matches: [], month: "2020-09-01", income_source_id: "alex", configured_per_check: "2000", transaction_overage: "2000", expected_income_change: "2000" };
      writes.push({ path, body: JSON.parse(init.body) }); return deposit;
    },
  });
  view.find((node) => node.props.id === "paycheck-income-source").props.onChange({ target: { value: "alex" } });
  view.find((node) => node.type === "textarea").props.onChange({ target: { value: "Retain these notes" } });
  await view.flush();
  await view.find((node) => node.type === "form").props.onSubmit({ preventDefault() {} });
  await view.flush();
  assert.match(view.text(), /Save your transaction edits first/);
  assert.equal(view.find((node) => node.type === "textarea").props.value, "Retain these notes");
  assert.equal(view.find((node) => node.type === "button" && node.props.type === "submit").props.disabled, false);
  assert.deepEqual(writes, []);
  view.find((node) => node.props.id === "paycheck-income-source").props.onChange({ target: { value: "" } });
  await view.flush();
  await view.find((node) => node.type === "form").props.onSubmit({ preventDefault() {} });
  await view.flush();
  assert.deepEqual(writes, [{ path: "/transactions/old-deposit", body: { notes: "Retain these notes" } }]);
  view.unmount();
});


test("inline approval retains rows, current page and next-row focus while refreshing totals", async () => {
  const pending = deferred();
  const refreshed = deferred();
  const first = { ...deposit, reviewed: false, category_id: "income" };
  const second = { ...first, id: "next-row", merchant_name: "Next transaction" };
  const focused = [];
  let refresh = false;
  const { view, requests, runRequests } = await managerHarness(
    () => refresh ? refreshed.promise : pageResult([first, second], 90), "",
    { patch: () => pending.promise, focus: (selector, options) => focused.push([selector, options.preventScroll]) },
  );
  await runRequests();
  view.find((node) => node.type === "button" && textContent(node) === "Next").props.onClick();
  await view.flush();
  await runRequests();
  view.find((node) => node.props["aria-label"] === "Approve Payroll").props.onClick({ stopPropagation() {} });
  await view.flush();
  assert.equal(view.find((node) => node.props["data-row-id"] === first.id).type, "tr");
  assert.equal(view.all((node) => node.props["aria-label"] === "Approve Payroll").length, 0);
  assert.deepEqual(JSON.parse(requests.at(-1).init.body), { reviewed: true });
  refresh = true;
  pending.resolve({ ...first, reviewed: true });
  await view.flush();
  await runRequests();
  assert.match(requests.at(-1).path, /offset=50/);
  assert.match(view.text(), /Next transaction/);
  assert.doesNotMatch(view.text(), /Quick keys/);
  assert.deepEqual(focused, [['[data-row-id="next-row"]', true]]);
  refreshed.resolve(pageResult([{ ...first, reviewed: true }, second], 90));
  await view.flush();
  assert.match(view.find((node) => node.props["data-row-id"] === "next-row").props.className, /focused-row/);
  view.unmount();
});

test("a rejected inline category change restores the previous category and shows the error", async () => {
  const first = { ...deposit, reviewed: false, category_id: "before" };
  const pending = deferred();
  const { view, runRequests } = await managerHarness(() => pageResult([first]), "", { patch: () => pending.promise });
  const category = () => view.find((node) => node.props.ariaLabel === "Category for Payroll");
  await runRequests();
  category().props.onChange("after");
  await view.flush();
  assert.equal(category().props.value, "after");
  pending.reject(new Error("Another edit won"));
  await view.flush();
  assert.equal(category().props.value, "before");
  assert.match(view.text(), /Another edit won/);
  view.unmount();
});

test("the needs-review filter asks for the review queue, the same rows the dashboard counts", async () => {
  const { view, requests, runRequests } = await managerHarness(() => pageResult([deposit]), "?review=needs-review");
  await runRequests();
  const searches = requests.filter(({ path }) => path.startsWith("/transactions/search?"));
  assert.ok(searches.length > 0);
  assert.ok(searches.every(({ path }) => path.includes("needs_review=true")));
  assert.ok(!searches.some(({ path }) => path.includes("reviewed=")));
  view.unmount();
});
