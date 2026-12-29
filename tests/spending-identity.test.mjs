import assert from "node:assert/strict";
import test from "node:test";
import { componentHarness, textContent } from "./helpers/component-harness.mjs";

const categoryId = "11111111-1111-4111-8111-111111111111";
const spending = [
  { category_id: null, name: "Uncategorized", amount: "175", color: "#8d9c92" },
  {
    category_id: categoryId,
    name: "Uncategorized",
    amount: "10",
    color: "#abcdef",
  },
];

for (const savedBudget of [true, false]) {
  test(`dashboard keeps the uncategorized bucket distinct with ${savedBudget ? "a saved plan" : "no saved plan"}`, async () => {
    const view = componentHarness("app/page.tsx", "default", {
      window: {
        localStorage: {
          getItem() {
            return null;
          },
        },
      },
      apiFetch: async (path) => {
        if (path === "/dashboard/summary")
          return {
            assets: "0",
            liabilities: "0",
            net_worth: "0",
            month_income: "2000",
            month_spending: "185",
            savings_rate: "0.9",
            reserved: "0",
            needs_review: 1,
          };
        if (path.startsWith("/reports/spending?")) return spending;
        if (path.startsWith("/budgets/"))
          return {
            saved: savedBudget,
            mode: "category",
            totals: {
              available: savedBudget ? "100" : "0",
              actual: "185",
              remaining: savedBudget ? "-85" : "-185",
              uncategorized_actual: "175",
            },
            categories: [
              {
                category_id: categoryId,
                category_name: "Uncategorized",
                available: savedBudget ? "100" : "0",
                actual: "10",
              },
            ],
          };
        if (path.startsWith("/categories"))
          return [{ id: categoryId, name: "Uncategorized", color: "#abcdef" }];
        return [];
      },
    });
    await view.flush();
    const rows = view.all((node) => node.props.className === "budget-row");
    assert.equal(rows.length, 2);
    assert.equal(new Set(rows.map((row) => row.key)).size, 2);
    const loose = rows.find((row) => row.key === "uncategorized");
    const categorized = rows.find((row) => row.key === categoryId);
    assert.match(textContent(loose), /\$175\.00/);
    assert.doesNotMatch(
      textContent(loose),
      / of /,
      "Uncategorized spending must not inherit a same-named category's plan",
    );
    assert.match(
      textContent(categorized),
      savedBudget ? /\$10\.00 of \$100\.00/ : /\$10\.00/,
    );
    assert.equal(
      view.find((node) => node.props.className === "category-dot", loose).props
        .style.backgroundColor,
      "#7f8b81",
    );
    assert.equal(
      view.find((node) => node.props.className === "category-dot", categorized)
        .props.style.backgroundColor,
      "#abcdef",
    );
    view.unmount();
  });
}

test("report legend and donut preserve IDs for a same-named category and uncategorized bucket", async () => {
  const view = componentHarness(
    "components/reports-manager.tsx",
    "ReportsManager",
    {
      window: {
        localStorage: {
          getItem() {
            return null;
          },
        },
      },
      apiFetch: async (path) =>
        path.startsWith("/reports/spending?") ? spending : [],
    },
  );
  await view.flush();
  const legend = view.find(
    (node) => node.props.className === "spending-legend",
  );
  const entries = view.all((node) => node.type === "span", legend);
  assert.deepEqual(
    entries.map((node) => node.key),
    ["uncategorized", categoryId],
  );
  assert.match(textContent(entries[0]), /\$175\.00/);
  assert.match(textContent(entries[1]), /\$10\.00/);
  const data = view.find((node) => node.type === "SpendingDonut").props.data;
  assert.deepEqual(
    Array.from(data, (row) => row.category_id),
    [null, categoryId],
  );

  const chart = componentHarness(
    "components/financial-charts.tsx",
    "SpendingDonut",
    {
      props: { data },
      mocks: {
        recharts: new Proxy({}, { get: (_target, key) => String(key) }),
      },
    },
  );
  const cells = chart.all((node) => node.type === "Cell");
  assert.deepEqual(
    cells.map((node) => node.key),
    ["uncategorized", categoryId],
  );
  const pie = chart.find((node) => node.type === "Pie");
  assert.deepEqual(
    Array.from(pie.props.data, (row) => row.value),
    [175, 10],
  );
  chart.unmount();
  view.unmount();
});
