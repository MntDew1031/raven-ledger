import assert from "node:assert/strict";
import test from "node:test";
import {
  dashboardPreferenceKey,
  defaultDashboardPreferences,
  loadDashboardPreferences,
  moveDashboardWidget,
  normalizeDashboardPreferences,
  previousMonthSnapshot,
  saveDashboardPreferences,
  upcomingDetectedBills,
} from "../lib/dashboard.ts";
import { componentHarness, textContent } from "./helpers/component-harness.mjs";

function storage(initial = []) {
  const values = new Map(initial);
  return {
    values,
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, value),
    removeItem: (key) => values.delete(key),
  };
}

test("dashboard preferences validate data, deduplicate widgets and add new defaults", () => {
  const preferences = normalizeDashboardPreferences({
    version: 2,
    widgets: [
      {
        key: "networth",
        visible: "false",
        netWorthView: "debts",
        rows: 999,
        horizon: "90",
        range: -3,
      },
      { key: "networth", visible: false },
      { key: "untrusted", visible: true },
      null,
    ],
  });
  assert.equal(preferences.widgets.length, 11);
  assert.equal(
    new Set(preferences.widgets.map((widget) => widget.key)).size,
    11,
  );
  assert.equal(preferences.widgets[0].visible, true);
  assert.equal(preferences.widgets[0].netWorthView, "debts");
  assert.equal(preferences.widgets[0].rows, 5);
  assert.equal(preferences.widgets[0].horizon, 60);
  for (const input of [
    null,
    "garbage",
    [],
    { version: 99, widgets: [] },
    { version: 2, widgets: {} },
  ]) {
    assert.deepEqual(
      normalizeDashboardPreferences(input),
      defaultDashboardPreferences(),
    );
  }
});

test("dashboard legacy layout migrates overview into independent widgets without duplicate positions", () => {
  const saved = storage([
    [
      "raven-dashboard-widgets",
      JSON.stringify({
        overview: false,
        activity: false,
        trend: "not a boolean",
      }),
    ],
    [
      "raven-dashboard-order",
      JSON.stringify(["activity", "activity", "unknown", "overview"]),
    ],
  ]);
  const preferences = loadDashboardPreferences(
    saved,
    dashboardPreferenceKey("person", "household"),
  );
  assert.deepEqual(
    preferences.widgets.slice(0, 5).map((widget) => widget.key),
    ["activity", "networth", "month", "cash", "forecast"],
  );
  for (const key of ["activity", "networth", "month", "cash"])
    assert.equal(
      preferences.widgets.find((widget) => widget.key === key).visible,
      false,
    );
  assert.equal(
    preferences.widgets.find((widget) => widget.key === "forecast").visible,
    true,
  );
  assert.equal(saveDashboardPreferences(saved, "new-scope", preferences), true);
  assert.equal(saved.values.has("raven-dashboard-order"), false);
  assert.deepEqual(loadDashboardPreferences(saved, "new-scope"), preferences);
});

test("dashboard storage is scoped by both user and household, and failures stay usable", () => {
  const saved = storage();
  const scope = dashboardPreferenceKey("person", "household");
  const preferences = defaultDashboardPreferences();
  preferences.widgets[0].netWorthView = "assets";
  assert.equal(saveDashboardPreferences(saved, scope, preferences), true);
  assert.equal(
    loadDashboardPreferences(saved, scope).widgets[0].netWorthView,
    "assets",
  );
  assert.equal(
    loadDashboardPreferences(
      saved,
      dashboardPreferenceKey("other", "household"),
    ).widgets[0].netWorthView,
    "both",
  );
  assert.equal(
    loadDashboardPreferences(saved, dashboardPreferenceKey("person", "other"))
      .widgets[0].netWorthView,
    "both",
  );
  saved.setItem(scope, "{broken");
  assert.deepEqual(
    loadDashboardPreferences(saved, scope),
    defaultDashboardPreferences(),
  );
  const blocked = {
    getItem() {
      throw Error("blocked");
    },
    setItem() {
      throw Error("quota");
    },
    removeItem() {
      throw Error("blocked");
    },
  };
  assert.deepEqual(
    loadDashboardPreferences(blocked, scope),
    defaultDashboardPreferences(),
  );
  assert.equal(saveDashboardPreferences(blocked, scope, preferences), false);
});

test("dashboard moves use actual ordered widgets and reject invalid indices", () => {
  const before = defaultDashboardPreferences();
  const after = moveDashboardWidget(before, 0, 4);
  assert.equal(after.widgets[4].key, "networth");
  assert.equal(after.widgets[0].key, "month");
  assert.equal(before.widgets[0].key, "networth");
  for (const [from, to] of [
    [-1, 2],
    [0, 11],
    [0.5, 3],
    [0, 0],
  ])
    assert.equal(moveDashboardWidget(before, from, to), before);
});

test("net worth comparison requires a real prior calendar month snapshot", () => {
  const recent = { snapshot_date: "2026-10-18", net_worth: "123" };
  assert.equal(previousMonthSnapshot([recent], "2026-10-23"), null);
  const older = { snapshot_date: "2026-09-02", net_worth: "456" };
  const latest = { snapshot_date: "2026-09-28", net_worth: "789" };
  assert.equal(
    previousMonthSnapshot([recent, latest, older], "2026-10-23"),
    latest,
  );
  assert.equal(
    previousMonthSnapshot([{ snapshot_date: "2025-12-31" }], "2026-01-01")
      .snapshot_date,
    "2025-12-31",
  );
});

test("recurring dashboard estimates omit stale, past, inactive and unverified patterns", () => {
  const baseline = {
    direction: "outflow",
    is_active: true,
    is_stale: false,
    next_due: "2026-10-24",
  };
  const result = upcomingDetectedBills(
    [
      { ...baseline, id: "later", next_due: "2026-10-28" },
      { ...baseline, id: "earlier" },
      { ...baseline, id: "stale", is_stale: true },
      { ...baseline, id: "past", next_due: "2026-10-20" },
      { ...baseline, id: "inactive", is_active: false },
      { ...baseline, id: "future", next_due: "2026-12-23" },
      { ...baseline, id: "income", direction: "inflow" },
      { ...baseline, id: "unknown", is_stale: undefined },
    ],
    "2026-10-23",
  );
  assert.deepEqual(
    result.map((item) => item.id),
    ["earlier", "later"],
  );
});

async function dashboard({ saved = storage(), writeError = false } = {}) {
  const calls = [];
  const view = componentHarness("app/page.tsx", "default", {
    window: {
      localStorage: writeError
        ? {
            ...saved,
            setItem() {
              throw Error("quota");
            },
          }
        : saved,
    },
    apiFetch: async (path) => {
      calls.push(path);
      if (path === "/auth/me")
        return { user: { id: "person" }, household_id: "household" };
      if (path === "/dashboard/summary")
        return {
          month: "2026-10-01",
          as_of_date: "2026-10-23",
          assets: "10000",
          liabilities: "3000",
          net_worth: "7000",
          month_income: "2000",
          month_spending: "500",
          savings_rate: ".75",
          needs_review: 0,
        };
      if (path.startsWith("/budgets/"))
        return {
          saved: true,
          mode: "category",
          totals: {
            available: "1500",
            actual: "125",
            remaining: "1375",
            uncategorized_actual: "25",
          },
          categories: [
            {
              category_id: "housing",
              category_name: "Housing",
              available: "1000",
              actual: "100",
            },
          ],
        };
      if (path === "/system/worker")
        return {
          online: false,
          last_seen_at: null,
          queued_jobs: 0,
          web_backups_enabled: false,
        };
      if (path === "/dashboard/net-worth")
        return [{ snapshot_date: "2026-09-30", net_worth: "6500" }];
      if (path.startsWith("/reports/cash-flow"))
        return [
          { month: "2026-01-01", income: "1000", spending: "100" },
          { month: "2026-08-01", income: "2000", spending: "200" },
          { month: "2026-10-01", income: "3000", spending: "300" },
        ];
      return [];
    },
  });
  await view.flush();
  return { view, calls };
}
const button = (view, label) =>
  view.find(
    (node) => node.type === "button" && textContent(node).includes(label),
  );
const widgets = (view) => view.all((node) => node.type === "DashboardSortable");

test("dashboard edit draft supports real order, hide, save, reload and cancel", async () => {
  const saved = storage();
  let { view } = await dashboard({ saved });
  assert.equal(widgets(view).length, 11);
  button(view, "Customize").props.onClick();
  await view.flush();
  widgets(view)[0].props.onMove(0, 2);
  await view.flush();
  assert.deepEqual(
    widgets(view)
      .slice(0, 3)
      .map((widget) => widget.key),
    ["month", "cash", "networth"],
  );
  widgets(view)[0].props.onToggle();
  await view.flush();
  assert.equal(widgets(view)[0].props.widget.visible, false);
  button(view, "Cancel").props.onClick();
  await view.flush();
  assert.equal(widgets(view)[0].key, "networth");
  button(view, "Customize").props.onClick();
  await view.flush();
  const select = view.find(
    (node) => node.props["aria-label"] === "Net worth display",
  );
  select.props.onChange({ target: { value: "assets" } });
  await view.flush();
  let value = view.find(
    (node) =>
      node.type === "AnimatedCurrency" &&
      node.props.className.startsWith("hero-value"),
  );
  assert.equal(value.props.value, 10000);
  assert.doesNotMatch(textContent(widgets(view)[0]), /since|\$500\.00/);
  button(view, "Save dashboard").props.onClick();
  await view.flush();
  assert.equal(
    JSON.parse(saved.getItem(dashboardPreferenceKey("person", "household")))
      .widgets[0].netWorthView,
    "assets",
  );
  view.unmount();
  ({ view } = await dashboard({ saved }));
  value = view.find(
    (node) =>
      node.type === "AnimatedCurrency" &&
      node.props.className.startsWith("hero-value"),
  );
  assert.equal(value.props.value, 10000);
  view.unmount();
});

test("dashboard reports budget-month server totals separately from posted cash flow", async () => {
  const { view, calls } = await dashboard();
  const budget = widgets(view).find((widget) => widget.key === "budget");
  assert.match(textContent(budget), /\$125\.00/);
  assert.match(textContent(budget), /\$1,375\.00/);
  assert.match(textContent(budget), /effective budget months/);
  assert.ok(calls.includes("/budgets/2026-10-01/status"));
  assert.ok(!calls.some((path) => path.startsWith("/reports/spending")));
  assert.ok(
    !calls.includes("/system/backups"),
    "non-operators must not request instance-wide backup details",
  );
  assert.doesNotMatch(view.text(), /Dashboard loaded|Open diagnostics/);
  assert.ok(!calls.includes("/system/worker"));
  assert.equal(view.find((node) => node.props.href === "/settings#bank-connections").type, "a");
  view.unmount();
});

test("dashboard blocked storage still applies edits and clearly reports their limited lifetime", async () => {
  const { view } = await dashboard({ writeError: true });
  button(view, "Customize").props.onClick();
  await view.flush();
  const select = view.find(
    (node) => node.props["aria-label"] === "Net worth display",
  );
  select.props.onChange({ target: { value: "debts" } });
  await view.flush();
  button(view, "Save dashboard").props.onClick();
  await view.flush();
  assert.equal(
    view.find(
      (node) =>
        node.type === "AnimatedCurrency" &&
        node.props.className.startsWith("hero-value"),
    ).props.value,
    3000,
  );
  assert.match(view.text(), /Browser storage is unavailable/);
  view.unmount();
});

test("sortable controls bind library handle and preserve keyboard alternatives", () => {
  const calls = [];
  const ref = () => undefined;
  const view = componentHarness(
    "components/dashboard-sortable.tsx",
    "EditableDashboardTile",
    {
      props: {
        widget: defaultDashboardPreferences().widgets[0],
        index: 0,
        count: 11,
        editing: true,
        onMove: (...args) => calls.push(args),
        onToggle: () => calls.push("toggle"),
        children: "Widget content",
      },
      mocks: {
        "@dnd-kit/react": { DragDropProvider: "DragDropProvider" },
        "@dnd-kit/react/sortable": {
          useSortable: () => ({ ref, handleRef: ref, isDragSource: false }),
        },
      },
    },
  );
  assert.equal(
    view.find((node) => node.props["aria-label"] === "Drag Net worth").props
      .ref,
    ref,
  );
  assert.equal(
    view.find((node) => node.props["aria-label"] === "Move Net worth up").props
      .disabled,
    true,
  );
  view
    .find((node) => node.props["aria-label"] === "Move Net worth down")
    .props.onClick();
  view
    .find((node) => node.props["aria-label"] === "Hide Net worth")
    .props.onClick();
  assert.deepEqual(calls, [[0, 1], "toggle"]);
  view.unmount();
});

test("normal dashboard tiles never register a draggable or disable their content", () => {
  let clicks = 0;
  const child = {
    type: "button",
    props: {
      children: "Plan ahead",
      onClick: () => {
        clicks += 1;
      },
    },
  };
  const view = componentHarness(
    "components/dashboard-sortable.tsx",
    "DashboardSortable",
    {
      props: {
        widget: defaultDashboardPreferences().widgets[0],
        index: 0,
        count: 11,
        editing: false,
        onMove() {},
        onToggle() {},
        children: child,
      },
      mocks: {
        "@dnd-kit/react": { DragDropProvider: "DragDropProvider" },
        "@dnd-kit/react/sortable": {
          useSortable() {
            throw Error("Normal content must not register drag behavior");
          },
        },
      },
    },
  );
  const section = view.find((node) => node.type === "section");
  for (const name of [
    "role",
    "tabIndex",
    "aria-disabled",
    "aria-roledescription",
  ])
    assert.equal(section.props[name], undefined);
  view.find((node) => node.type === "button").props.onClick();
  assert.equal(clicks, 1);
  view.unmount();
});

test("hidden widgets disappear in display mode and reset remains a cancellable draft", async () => {
  const saved = storage();
  let { view } = await dashboard({ saved });
  button(view, "Customize").props.onClick();
  await view.flush();
  widgets(view)[0].props.onToggle();
  await view.flush();
  button(view, "Save dashboard").props.onClick();
  await view.flush();
  assert.equal(widgets(view).length, 10);
  assert.ok(!widgets(view).some((widget) => widget.key === "networth"));
  view.unmount();
  ({ view } = await dashboard({ saved }));
  assert.equal(widgets(view).length, 10);
  button(view, "Customize").props.onClick();
  await view.flush();
  assert.equal(widgets(view).length, 11);
  button(view, "Reset layout").props.onClick();
  await view.flush();
  button(view, "Cancel").props.onClick();
  await view.flush();
  assert.equal(widgets(view).length, 10);
  button(view, "Customize").props.onClick();
  await view.flush();
  button(view, "Reset layout").props.onClick();
  await view.flush();
  button(view, "Save dashboard").props.onClick();
  await view.flush();
  assert.equal(widgets(view).length, 11);
  view.unmount();
});

test("cash-flow history uses calendar months and the server's household date", async () => {
  const { view, calls } = await dashboard();
  assert.ok(
    calls.includes("/reports/cash-flow?start=2025-11-01&end=2026-10-23"),
  );
  const chart = view.find((node) => node.type === "CashFlowChart");
  assert.deepEqual(
    Array.from(chart.props.data, (row) => row.month),
    ["Aug", "Oct"],
  );
  view.unmount();
});

test("cash forecast requests the chosen horizon and labels its estimates", async () => {
  const calls = [];
  const view = componentHarness(
    "components/cash-forecast.tsx",
    "CashForecast",
    {
      props: { days: 90 },
      mocks: {
        recharts: new Proxy({}, { get: (_target, key) => String(key) }),
      },
      apiFetch: async (path) => {
        calls.push(path);
        return {
          balance: "1000",
          safe_to_spend: "900",
          next_payday: "2026-10-30",
          days_until_payday: 7,
          committed_before_payday: "-100",
          bills_before_payday: [
            { label: "Power", amount: "-100", date: "2026-10-25" },
          ],
          low_point: { date: "2026-10-25", balance: "900" },
          timeline: [{ date: "2026-10-25", balance: "900", events: [] }],
          has_income_sources: true,
          has_bills: true,
        };
      },
    },
  );
  assert.match(view.text(), /Loading cash estimate/);
  await view.flush();
  assert.deepEqual(calls, ["/forecast?days=90"]);
  assert.match(view.text(), /Next 90 days · estimated/);
  assert.match(view.text(), /Before-payday cash estimate/);
  assert.match(view.text(), /not every future purchase/);
  view.unmount();
});

test("drag completion ignores cancellation and applies library sortable positions", () => {
  const moves = [];
  const view = componentHarness(
    "components/dashboard-sortable.tsx",
    "DashboardDragProvider",
    {
      props: { children: "Widgets", onMove: (...args) => moves.push(args) },
      mocks: {
        "@dnd-kit/react": { DragDropProvider: "DragDropProvider" },
        "@dnd-kit/react/sortable": {
          isSortable: (source) => Boolean(source?.sortable),
        },
      },
    },
  );
  const provider = view.find((node) => node.type === "DragDropProvider");
  provider.props.onDragEnd({
    canceled: true,
    operation: { source: { sortable: true, initialIndex: 0, index: 2 } },
  });
  provider.props.onDragEnd({ canceled: false, operation: { source: null } });
  provider.props.onDragEnd({
    canceled: false,
    operation: { source: { sortable: true, initialIndex: 0, index: 2 } },
  });
  assert.deepEqual(moves, [[0, 2]]);
  view.unmount();
});

test("each widget keeps its own saved size, and bad sizes fall back to the default", () => {
  const preferences = normalizeDashboardPreferences({
    version: 2,
    widgets: [
      { key: "networth", visible: true, width: 3 },
      { key: "accounts", visible: true, width: 7 },
      { key: "cashflow", visible: true },
    ],
  });
  const width = (key) => preferences.widgets.find((widget) => widget.key === key).width;
  assert.equal(width("networth"), 3);
  assert.equal(width("accounts"), 1);
  assert.equal(width("cashflow"), 2);
  assert.equal(width("trend"), 2);
});

test("a saved size survives a save and reload", () => {
  const store = storage();
  const key = dashboardPreferenceKey("user", "household");
  const preferences = defaultDashboardPreferences();
  preferences.widgets.find((widget) => widget.key === "budget").width = 1;
  assert.equal(saveDashboardPreferences(store, key, preferences), true);
  assert.equal(
    loadDashboardPreferences(store, key).widgets.find((widget) => widget.key === "budget").width,
    1,
  );
});

test("the packed dashboard layout does not depend on a style-attribute :has() match", async () => {
  const { readFileSync } = await import("node:fs");
  const css = readFileSync(new URL("../components/dashboard.css", import.meta.url), "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "");
  assert.doesNotMatch(css, /:has\([^)]*\[style/);
});
