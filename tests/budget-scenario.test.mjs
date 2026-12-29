import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness } from "./helpers/component-harness.mjs";

test("from-today projection sends a read-only scenario and displays the dated reserve basis", async () => {
  const calls = [];
  const view = componentHarness("components/budget-scenario.tsx", "BudgetScenario", {
    props: { accounts: [{ id: "cash", name: "Synthetic checking", kind: "asset", type: "checking" }], month: "2026-10-01" },
    apiFetch: async (path, init) => {
      calls.push({ path, ...JSON.parse(init.body) });
      return { as_of_date: "2026-10-23", starting_balance: { account_name: "Synthetic checking", amount: "3000" },
        basis_notice: "All recorded credit-card balances reserved once.", rows: [{ month: "2026-10-01",
          remaining_expected_income: "2000", remaining_planned_spending: "1000", opening_card_reserve: "400", running_balance: "3600" }] };
    },
  });
  assert.equal(calls.length, 0);
  view.find((node) => node.type === "form").props.onSubmit({ preventDefault() {} });
  await view.flush();
  assert.deepEqual(calls, [{ path: "/forecast/budget", start_month: "2026-10", months: 3,
    starting_balance: { account_id: "cash" }, basis: "remaining_from_today" }]);
  assert.match(view.text(), /2026-10-23/);
  assert.match(view.text(), /\$3,600\.00/);
  assert.match(view.text(), /reserved once/);
  view.unmount();
});
