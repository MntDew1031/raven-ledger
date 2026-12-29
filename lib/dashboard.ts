export const dashboardWidgets = [
  {
    key: "networth",
    label: "Net worth",
    detail: "Assets, debts, or both",
    width: 1,
  },
  {
    key: "month",
    label: "This month",
    detail: "Recorded income and spending",
    width: 1,
  },
  {
    key: "cash",
    label: "Cash balances",
    detail: "Checking, savings, and cash",
    width: 1,
  },
  {
    key: "forecast",
    label: "Cash forecast",
    detail: "Cash before payday and projected balances",
    width: 3,
  },
  {
    key: "trend",
    label: "Net worth trend",
    detail: "Recorded balance history",
    width: 2,
  },
  {
    key: "accounts",
    label: "Account balances",
    detail: "Your household accounts",
    width: 1,
  },
  {
    key: "cashflow",
    label: "Monthly cash flow",
    detail: "Income and spending by posted date",
    width: 2,
  },
  {
    key: "upcoming",
    label: "Recurring estimates",
    detail: "Upcoming detected bill patterns",
    width: 1,
  },
  {
    key: "budget",
    label: "Budget progress",
    detail: "Actual spending by effective budget month",
    width: 2,
  },
  {
    key: "activity",
    label: "Latest activity",
    detail: "Your most recent transactions",
    width: 1,
  },
  {
    key: "insight",
    label: "Monthly insight",
    detail: "Recorded income minus spending",
    width: 2,
  },
] as const;

export type DashboardWidgetKey = (typeof dashboardWidgets)[number]["key"];
export type DashboardWidget = {
  key: DashboardWidgetKey;
  visible: boolean;
  /** Columns spanned on a wide screen: 1, 2 or the full row. */
  width: DashboardWidgetWidth;
  netWorthView: "both" | "assets" | "debts";
  rows: number;
  range: number;
  horizon: number;
};
export type DashboardWidgetWidth = 1 | 2 | 3;
export const dashboardWidgetWidths: { value: DashboardWidgetWidth; label: string }[] = [
  { value: 1, label: "Small" },
  { value: 2, label: "Wide" },
  { value: 3, label: "Full width" },
];
export type DashboardPreferences = { version: 2; widgets: DashboardWidget[] };
type StorageReader = Pick<Storage, "getItem">;

export function defaultDashboardPreferences(): DashboardPreferences {
  return {
    version: 2,
    widgets: dashboardWidgets.map(({ key, width }) => ({
      key,
      visible: true,
      width,
      netWorthView: "both",
      rows: 5,
      range: key === "trend" ? 90 : 6,
      horizon: 60,
    })),
  };
}

function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function normalizeDashboardPreferences(
  value: unknown,
): DashboardPreferences {
  const defaults = defaultDashboardPreferences();
  if (!record(value) || value.version !== 2 || !Array.isArray(value.widgets))
    return defaults;
  const widgets: DashboardWidget[] = [];
  for (const candidate of value.widgets) {
    if (
      !record(candidate) ||
      widgets.some((item) => item.key === candidate.key)
    )
      continue;
    const fallback = defaults.widgets.find(
      (item) => item.key === candidate.key,
    );
    if (!fallback) continue;
    widgets.push({
      ...fallback,
      visible:
        typeof candidate.visible === "boolean"
          ? candidate.visible
          : fallback.visible,
      width: [1, 2, 3].includes(candidate.width as number)
        ? (candidate.width as DashboardWidgetWidth)
        : fallback.width,
      netWorthView: ["both", "assets", "debts"].includes(
        String(candidate.netWorthView),
      )
        ? (candidate.netWorthView as DashboardWidget["netWorthView"])
        : fallback.netWorthView,
      rows:
        typeof candidate.rows === "number" &&
        [3, 5, 10].includes(candidate.rows)
          ? candidate.rows
          : fallback.rows,
      range:
        typeof candidate.range === "number" &&
        (fallback.key === "trend" ? [30, 90, 365] : [3, 6, 12]).includes(
          candidate.range,
        )
          ? candidate.range
          : fallback.range,
      horizon:
        typeof candidate.horizon === "number" &&
        [30, 60, 90].includes(candidate.horizon)
          ? candidate.horizon
          : fallback.horizon,
    });
  }
  return {
    version: 2,
    widgets: [
      ...widgets,
      ...defaults.widgets.filter(
        (item) => !widgets.some((saved) => saved.key === item.key),
      ),
    ],
  };
}

export function dashboardPreferenceKey(
  userId: string,
  householdId: string,
): string {
  return `raven-dashboard:v2:${encodeURIComponent(userId)}:${encodeURIComponent(householdId)}`;
}

export function loadDashboardPreferences(
  storage: StorageReader,
  key: string,
): DashboardPreferences {
  try {
    const saved = storage.getItem(key);
    if (saved !== null) return normalizeDashboardPreferences(JSON.parse(saved));
    const visibility = JSON.parse(
      storage.getItem("raven-dashboard-widgets") ?? "null",
    ) as unknown;
    const order = JSON.parse(
      storage.getItem("raven-dashboard-order") ?? "null",
    ) as unknown;
    const defaults = defaultDashboardPreferences();
    const oldKeys = Array.isArray(order)
      ? order.filter((item): item is string => typeof item === "string")
      : [];
    const oldOrder = [
      ...new Set([
        ...oldKeys,
        "overview",
        "trend",
        "accounts",
        "cashflow",
        "upcoming",
        "budget",
        "activity",
        "insight",
      ]),
    ];
    const migrated: DashboardWidget[] = [];
    for (const oldKey of oldOrder) {
      const keys =
        oldKey === "overview" ? ["networth", "month", "cash"] : [oldKey];
      for (const widgetKey of keys) {
        const item = defaults.widgets.find(
          (widget) => widget.key === widgetKey,
        );
        if (item && !migrated.some((widget) => widget.key === item.key)) {
          migrated.push({
            ...item,
            visible:
              record(visibility) && typeof visibility[oldKey] === "boolean"
                ? visibility[oldKey]
                : true,
          });
        }
      }
      if (oldKey === "overview")
        migrated.push(
          defaults.widgets.find((widget) => widget.key === "forecast")!,
        );
    }
    return normalizeDashboardPreferences({ version: 2, widgets: migrated });
  } catch {
    return defaultDashboardPreferences();
  }
}

export function saveDashboardPreferences(
  storage: Pick<Storage, "setItem" | "removeItem">,
  key: string,
  preferences: DashboardPreferences,
): boolean {
  try {
    storage.setItem(
      key,
      JSON.stringify(normalizeDashboardPreferences(preferences)),
    );
  } catch {
    return false;
  }
  try {
    storage.removeItem("raven-dashboard-widgets");
    storage.removeItem("raven-dashboard-order");
  } catch {
    // The scoped preference is already saved; legacy cleanup is optional.
  }
  return true;
}

export function moveDashboardWidget(
  preferences: DashboardPreferences,
  from: number,
  to: number,
): DashboardPreferences {
  if (
    !Number.isInteger(from) ||
    !Number.isInteger(to) ||
    from < 0 ||
    to < 0 ||
    from >= preferences.widgets.length ||
    to >= preferences.widgets.length ||
    from === to
  )
    return preferences;
  const widgets = [...preferences.widgets];
  widgets.splice(to, 0, widgets.splice(from, 1)[0]);
  return { ...preferences, widgets };
}

export function previousMonthSnapshot<T extends { snapshot_date: string }>(
  snapshots: T[],
  today: string,
): T | null {
  const current = new Date(`${today}T12:00:00`);
  const previous = new Date(current.getFullYear(), current.getMonth() - 1, 1);
  const prefix = `${previous.getFullYear()}-${String(previous.getMonth() + 1).padStart(2, "0")}`;
  return (
    snapshots
      .filter((item) => item.snapshot_date.startsWith(`${prefix}-`))
      .sort((a, b) => b.snapshot_date.localeCompare(a.snapshot_date))[0] ?? null
  );
}

export function upcomingDetectedBills<
  T extends {
    direction: string;
    is_active: boolean;
    is_stale?: boolean;
    next_due: string;
  },
>(items: T[], today: string): T[] {
  const horizon = new Date(`${today}T12:00:00`);
  horizon.setDate(horizon.getDate() + 30);
  const end = `${horizon.getFullYear()}-${String(horizon.getMonth() + 1).padStart(2, "0")}-${String(horizon.getDate()).padStart(2, "0")}`;
  return items
    .filter(
      (item) =>
        item.is_active &&
        item.direction === "outflow" &&
        item.is_stale === false &&
        item.next_due >= today &&
        item.next_due <= end,
    )
    .sort((a, b) => a.next_due.localeCompare(b.next_due));
}
