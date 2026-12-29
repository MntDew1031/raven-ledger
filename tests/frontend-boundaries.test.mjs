import assert from "node:assert/strict";
import test from "node:test";
import { safeReturnPath } from "../lib/return-path.ts";
import { transactionEditPatch } from "../lib/transaction-edit.ts";
import { selectModel } from "../lib/select-options.ts";
import { keyboardOwnedByControl } from "../lib/keyboard.ts";
import { cashFlowNodeLabel } from "../lib/cash-flow.ts";
import { connectionRecovery } from "../lib/plaid-errors.ts";

test("return navigation rejects off-origin and browser-normalized authorities", () => {
  for (const value of [
    "//example.invalid", "/\\example.invalid", "\\\\example.invalid",
    "https://example.invalid", "https://raven.invalid/settings",
    "javascript:alert(1)", "data:text/html,test", "settings",
    "/\n/example.invalid", "/\t/example.invalid", "/\r/example.invalid",
    "/safe/..//example.invalid", "/.//example.invalid",
    "/%2fexample.invalid", "/%5cexample.invalid", "/%0a/example.invalid",
    "/path?query=%00", "/path#%7f", "/path#%C2%85", "/bad%escape", null, {}, "",
  ]) {
    assert.equal(safeReturnPath(value, "/settings"), "/settings", String(value));
  }
});

test("cash-flow residual has a distinct label without renaming actual Savings categories", () => {
  const nodes = [
    { kind: "savings", name: "Savings", value: 120 },
    { kind: "group", name: "Savings", value: 80 },
    { kind: "category", name: "Savings", value: 40 },
  ];
  assert.deepEqual(nodes.map(cashFlowNodeLabel), ["Net savings", "Savings", "Savings"]);
  assert.deepEqual(nodes.map((node) => node.value), [120, 80, 40]);
  assert.equal(nodes[0].name, "Savings");
});

test("sync conflicts explain the supported recovery without treating them as login failures", () => {
  const identity = connectionRecovery("SYNC_IDENTITY_CONFLICT");
  assert.match(identity.detail, /operator to run the reconnected-account repair in dry-run mode/);
  assert.match(identity.detail, /resolve them before retrying Sync now/);
  assert.match(identity.detail, /Do not approve duplicates, delete reviewed history, or add this bank again/);
  const split = connectionRecovery("SYNC_SPLIT_AMOUNT_CHANGED");
  assert.match(split.detail, /Remove the affected split, sync again/);
  assert.match(split.detail, /Do not edit the split parent's amount directly/);
  const rule = connectionRecovery("RULE_PATTERN_UNSUPPORTED:00000000-0000-4000-8000-000000000123");
  assert.match(rule.detail, /00000000-0000-4000-8000-000000000123/);
  assert.match(rule.detail, /Edit or disable that rule in Automation → Rules/);
  const sandbox = connectionRecovery("SANDBOX_BANK_SYNC_DISABLED");
  assert.match(sandbox.detail, /real household for bank operations/);
  assert.match(sandbox.detail, /disconnected or cleaned up/);
  assert.equal(connectionRecovery("RULE_PATTERN_UNSUPPORTED:"), null);
  for (const code of ["ITEM_LOGIN_REQUIRED", "PENDING_EXPIRATION", "PENDING_DISCONNECT"]) {
    const recovery = connectionRecovery(code);
    assert.equal(recovery.needsReconnect, true);
    assert.equal(recovery.title, "Needs reconnect");
    assert.match(recovery.detail, /existing connection/);
    assert.match(recovery.detail, /Do not add the bank again/);
  }
  assert.equal(connectionRecovery(null), null);
});

test("legitimate return paths preserve queries and fragments after normalization", () => {
  for (const [value, expected] of [
    ["/", "/"],
    ["/transactions?review=needs-review#rows", "/transactions?review=needs-review#rows"],
    ["/accounts?name=Joint%20checking", "/accounts?name=Joint%20checking"],
    ["/settings/../budgets?month=2026-08#plan", "/budgets?month=2026-08#plan"],
    ["/transactions?q=https%3A%2F%2Fexample.invalid", "/transactions?q=https%3A%2F%2Fexample.invalid"],
    ["/folder/a b", "/folder/a%20b"],
  ]) {
    assert.equal(safeReturnPath(value), expected);
    assert.equal(new URL(safeReturnPath(value), "https://ledger.example").origin, "https://ledger.example");
  }
  assert.equal(safeReturnPath(null, "/reports?period=month"), "/reports?period=month");
  assert.equal(safeReturnPath(null, "/\\example.invalid"), "/");
});

const original = {
  merchant_name: "Corner shop", account_id: "account-1", posted_date: "2026-08-29",
  amount: -24.5, category_id: "groceries", notes: null, reviewed: false,
  excluded_from_budget: false, budget_month: null, tag_ids: ["shared", "home"],
};

test("notes-only edits preserve newer approval, category, tags and budget organization", () => {
  const patch = transactionEditPatch(original, { ...original, notes: "Receipt saved" }, true);
  assert.deepEqual(patch, { notes: "Receipt saved" });
  const newerServerRow = {
    ...original, reviewed: true, category_id: "dining", tag_ids: ["work"],
    excluded_from_budget: true, budget_month: "2026-09-01",
  };
  assert.deepEqual({ ...newerServerRow, ...patch }, { ...newerServerRow, notes: "Receipt saved" });
});

test("explicit edits and clears remain expressible without resending unchanged fields", () => {
  assert.deepEqual(transactionEditPatch(original, { ...original, reviewed: true }, false), { reviewed: true });
  assert.deepEqual(
    transactionEditPatch({ ...original, reviewed: true }, original, true),
    { reviewed: false },
  );
  assert.deepEqual(
    transactionEditPatch(original, { ...original, category_id: null, tag_ids: [] }, false),
    { category_id: null, tag_ids: [] },
  );
  assert.deepEqual(transactionEditPatch(original, { ...original, tag_ids: ["home", "shared"] }, true), {});
  assert.deepEqual(transactionEditPatch(original, { ...original, amount: -12 }, false), {});
  assert.deepEqual(transactionEditPatch(original, { ...original, amount: -12 }, true), { amount: -12 });
  // A synced merchant can be renamed (Plaid misreads some bank lines); its date cannot.
  assert.deepEqual(
    transactionEditPatch(original, { ...original, merchant_name: "U-Haul", posted_date: "2026-01-01" }, false),
    { merchant_name: "U-Haul" },
  );
});

test("interleaved groups use one display order for keyboard indices and values", () => {
  const a1 = { value: "a1", label: "A first", group: "A" };
  const b1 = { value: "b1", label: "B first", group: "B" };
  const a2 = { value: "a2", label: "A second", group: "A" };
  const model = selectModel([a1, b1, a2]);
  assert.deepEqual(model.options.map((option) => option.value), ["a1", "a2", "b1"]);
  assert.equal(model.options[1].value, model.groups[0][1][1].value);
  assert.equal(model.options.findIndex((option) => option.value === "b1"), 2);
  assert.deepEqual(selectModel([]), { groups: [], options: [] });
});

test("global shortcuts defer to handled events, composing text and interactive controls", () => {
  const event = { defaultPrevented: false, isComposing: false, metaKey: false, ctrlKey: false, altKey: false, target: null };
  assert.equal(keyboardOwnedByControl(event), false);
  for (const field of ["defaultPrevented", "isComposing", "metaKey", "ctrlKey", "altKey"]) {
    assert.equal(keyboardOwnedByControl({ ...event, [field]: true }), true);
  }
  assert.equal(keyboardOwnedByControl({ ...event, target: { isContentEditable: true } }), true);
  for (const selector of ["button", '[role="combobox"]', '[role="listbox"]', '[role="option"]', "input"]) {
    const target = { closest: (selectors) => selectors.split(", ").includes(selector) ? target : null };
    assert.equal(keyboardOwnedByControl({ ...event, target }), true, selector);
  }
});
