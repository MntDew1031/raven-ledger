"use client";

import {
  CalendarRange,
  ChevronLeft,
  ChevronRight,
  Copy,
  LoaderCircle,
  PiggyBank,
  Save,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiFetch } from "@/lib/api";
import { Budget, BudgetLine, Category } from "@/lib/finance";
import { currency } from "@/lib/format";
import { GoalsManager } from "@/components/goals-manager";
import { IncomeSources } from "@/components/income-sources";
import { PlannedObligations } from "@/components/planned-obligations";
import { CollapsibleSection } from "@/components/collapsible-section";
import { RequestScope } from "@/lib/request-scope";
import { budgetDraftSignature, type BudgetDraft } from "@/lib/budget-draft";
import { BudgetExplanation, type BudgetMetric, type BudgetMetricSnapshot } from "@/components/budget-explanation";

type SpendingRow = {
  category_id: string | null;
  name: string;
  amount: string | number;
};

type IncomeRow = {
  id: string;
  name: string;
  amount: string | number;
  cadence: string;
  // null when no pay anchor is set, which means the figure beside it is the
  // yearly average rather than a count of this month's paydays.
  payments: number | null;
  baseline_payments: number;
  month_amount: string | number;
  monthly_average: string | number;
  has_paycheck_identity: boolean;
};

type CardRow = {
  account_id: string;
  name: string;
  // Null means shared — grouped alongside individual card owners.
  owner_name: string | null;
  // Null when no statement day is set: the card still owes what it owes, it
  // just has no cycle to report.
  statement_day: number | null;
  closes_on: string | null;
  covers_from: string | null;
  amount: string | number;
  paid: boolean;
  outstanding: string | number;
  // The slice of `outstanding` charged before this budget month, so still to
  // find cash for. The rest of the statement is already inside SPENT.
  unbudgeted: string | number;
  provisional: boolean;
  current_balance: string | number;
  balance_owed: string | number;
  paid_amount?: string | number;
  statement_outstanding?: string | number;
  prior_statement_outstanding?: string | number;
  allocation_estimated?: boolean;
  allocation_notice?: string;
};

type MonthContext = {
  revision?: string;
  recurring_month_income: string | number;
  one_time_income: string | number;
  one_time_income_label: string | null;
  baseline_month_expected_income: string | number;
  actual_categorized_income: string | number;
  adaptive_income_adjustment: string | number;
  paycheck_overage: string | number;
  other_categorized_income: string | number;
  unmapped_recurring_income_floor: string | number;
  matched_paycheck_income: string | number;
  unmatched_categorized_income: string | number;
  month_expected_income: string | number;
  income: {
    month_total: string | number;
    average_total: string | number;
    sources: IncomeRow[];
    exact: boolean;
    has_extra_paycheque: boolean;
  };
  cards: {
    cards: CardRow[];
    due_total: string | number;
    unpaid_total: string | number;
    // The part of what is still to pay that this month's plan has *not*
    // already counted as spending. The only one of these totals that may be
    // subtracted from Remaining — see `afterCards`.
    unbudgeted_total: string | number;
    // What is owed across every card right now. Never added to the budget —
    // each charge is already counted as spending in the month it was made.
    balance_total: string | number;
    unconfigured: number;
  };
};

type ContextSelection = { month: string; extraPaycheque: boolean | null };

function dateParam(date: Date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

function monthKey(date: Date) {
  return dateParam(new Date(date.getFullYear(), date.getMonth(), 1));
}

function emptyLine(categoryId: string): BudgetLine {
  return {
    category_id: categoryId,
    planned_amount: 0,
    rollover_enabled: false,
    rollover_amount: 0,
    non_monthly_target: null,
    non_monthly_due_date: null,
    is_temporary: false,
    known_cost: null,
    expected_date: null,
    notes: null,
  };
}

function describeLine(line: BudgetLine | undefined): string {
  if (!line) return "No line";
  return [
    currency(Number(line.planned_amount || 0)), line.rollover_enabled ? "carry on" : "carry off",
    line.non_monthly_target != null ? `target ${currency(Number(line.non_monthly_target))}` : "",
    line.non_monthly_due_date ? `target due ${line.non_monthly_due_date}` : "",
    line.is_temporary ? "one-time cost" : "recurring plan",
    line.known_cost != null ? `known cost ${currency(Number(line.known_cost))}` : "",
    line.expected_date ? `expected ${line.expected_date}` : "", line.notes,
  ].filter(Boolean).join(" · ");
}

export function BudgetManager() {
  const [month, setMonth] = useState(
    new Date(new Date().getFullYear(), new Date().getMonth(), 1),
  );
  const [categories, setCategories] = useState<Category[]>([]);
  const [lines, setLines] = useState<Record<string, BudgetLine>>({});
  const [spending, setSpending] = useState<Record<string, number>>({});
  const [uncategorizedSpend, setUncategorizedSpend] = useState(0);
  const [focus, setFocus] = useState<"all" | "funded" | "attention">("all");
  const [expectedIncome, setExpectedIncome] = useState("0");
  const [additionalIncome, setAdditionalIncome] = useState("0");
  const [additionalIncomeLabel, setAdditionalIncomeLabel] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  // Tri-state, mirroring the column: null lets the pay dates decide.
  const [extraPaycheque, setExtraPaycheque] = useState<boolean | null>(null);
  const [loadedContext, setLoadedContext] = useState<(ContextSelection & { value: MonthContext }) | null>(null);
  const [failedContext, setFailedContext] = useState<(ContextSelection & { message: string }) | null>(null);
  const [contextRetry, setContextRetry] = useState(0);
  const [loadedMonth, setLoadedMonth] = useState<string | null>(null);
  const [reloadVersion, setReloadVersion] = useState(0);
  const [revision, setRevision] = useState("absent");
  const [savedSignature, setSavedSignature] = useState("");
  const [conflict, setConflict] = useState<{ budget: Budget | null; revision: string } | null>(null);
  const [conflictLoading, setConflictLoading] = useState(false);
  const [explanation, setExplanation] = useState<{ metric: BudgetMetric; snapshot: BudgetMetricSnapshot } | null>(null);
  const requests = useRef(new RequestScope());
  const contextRequests = useRef(new RequestScope());
  const mutationInFlight = useRef(false);
  const ready = !loading && loadedMonth === monthKey(month);
  const editDisabled = !ready || saving;
  const context = loadedContext?.month === monthKey(month) ? loadedContext.value : null;
  const contextReady = ready && loadedContext?.month === monthKey(month) &&
    loadedContext.extraPaycheque === extraPaycheque;
  const contextError = failedContext?.month === monthKey(month) &&
    failedContext.extraPaycheque === extraPaycheque ? failedContext.message : "";

  useEffect(() => {
    const scope = requests.current;
    const isCurrent = scope.begin();
    const start = monthKey(month);
    const end = dateParam(
      new Date(month.getFullYear(), month.getMonth() + 1, 0),
    );
    Promise.all([
      apiFetch<Category[]>("/categories?include_archived=true"),
      /* `use_budget_month` is what makes rent land in the month that paid for
         it. The budget is the only page that asks this — every report stays
         on the posted date, because a report is history. */
      apiFetch<SpendingRow[]>(
        `/reports/spending?start=${start}&end=${end}&use_budget_month=true`,
      ),
      apiFetch<Budget & MonthContext>(`/budgets/${start}`)
        .then((budget) => ({ budget, context: budget }))
        .catch(async (reason: unknown) => {
          if (!(reason instanceof ApiError && reason.status === 404)) throw reason;
          // Saved budgets already include context for their paycheck override.
          // Only an unsaved month needs the standalone calendar-based context.
          const context = await apiFetch<MonthContext>(`/budgets/${start}/context`);
          if (context.revision && context.revision !== "absent") throw new ApiError("A budget was created in another session. Retry this month to review it.", 409);
          return { budget: null, context };
        }),
    ])
      .then(([categoryResult, spendingResult, { budget: budgetResult, context: contextResult }]) => {
        if (!isCurrent()) return;
        const savedLines = new Map(
          (budgetResult?.lines ?? []).map((line) => [line.category_id, line]),
        );
        const spendingByCategory = Object.fromEntries(
          spendingResult.filter((item) => item.category_id !== null)
            .map((item) => [item.category_id, Number(item.amount)]),
        );
        // Income categories have nothing to plan, and an excluded category by
        // definition contributes nothing — planning against either produces a
        // row whose Spent can only ever be zero.
        // Archived categories still belong to this month when they have a
        // saved line or spending, matching budget status and preserving saves.
        const expenseCategories = categoryResult.filter(
          (category) =>
            !category.group_is_income && !category.excluded_from_budget &&
            (!category.is_archived || savedLines.has(category.id) || spendingByCategory[category.id] > 0),
        );
        setCategories(expenseCategories);
        setSpending(spendingByCategory);
        setUncategorizedSpend(Number(spendingResult.find((item) => item.category_id === null)?.amount ?? 0));
        setExtraPaycheque(budgetResult?.extra_paycheque ?? null);
        setLoadedContext({ month: start, extraPaycheque: budgetResult?.extra_paycheque ?? null, value: contextResult });
        setFailedContext(null);
        setExpectedIncome(String(budgetResult?.expected_income ?? 0));
        setAdditionalIncome(String(budgetResult?.additional_income ?? 0));
        setAdditionalIncomeLabel(budgetResult?.additional_income_label ?? "");
        const loadedLines = Object.fromEntries(
            expenseCategories.map((category) => [
              category.id,
              savedLines.get(category.id) ?? emptyLine(category.id),
            ]),
          );
        setLines(loadedLines);
        setRevision(contextResult.revision ?? "absent");
        setSavedSignature(budgetDraftSignature({
          expected_income: budgetResult?.expected_income ?? 0,
          additional_income: budgetResult?.additional_income ?? 0, additional_income_label: budgetResult?.additional_income_label ?? null,
          extra_paycheque: budgetResult?.extra_paycheque ?? null,
          lines: Object.values(loadedLines),
        }));
        setConflict(null);
        setError("");
        setLoadedMonth(start);
      })
      .catch((reason: unknown) => {
        if (isCurrent()) {
          setError(
            reason instanceof Error ? reason.message : "Could not load budget",
          );
        }
      })
      .finally(() => {
        if (isCurrent()) setLoading(false);
      });
    return () => {
      scope.invalidate();
    };
  }, [month, reloadVersion]);

  // The override changes the answer, so the answer has to be re-asked. Kept out
  // of the main load effect so flipping the toggle does not refetch categories
  // and spending as well.
  useEffect(() => {
    if (!ready || contextReady) return;
    const scope = contextRequests.current;
    const isContextCurrent = scope.begin();
    const isMonthCurrent = requests.current.capture();
    const selection = { month: monthKey(month), extraPaycheque };
    const query =
      extraPaycheque === null ? "" : `?extra_paycheque=${extraPaycheque}`;
    apiFetch<MonthContext>(`/budgets/${selection.month}/context${query}`)
      .then((result) => {
        if (!isContextCurrent() || !isMonthCurrent()) return;
        setLoadedContext({ ...selection, value: result });
        setFailedContext(null);
      })
      .catch((reason: unknown) => {
        if (!isContextCurrent() || !isMonthCurrent()) return;
        setFailedContext({
          ...selection,
          message: reason instanceof Error ? reason.message : "Paycheck totals could not be refreshed.",
        });
      });
    return () => {
      scope.invalidate();
    };
  }, [extraPaycheque, month, ready, contextReady, contextRetry]);

  const planned = useMemo(
    () =>
      Object.values(lines).reduce(
        (total, line) => total + Number(line.planned_amount || 0),
        0,
      ),
    [lines],
  );
  // Include eligible uncategorized outflows, just like backend budget status.
  // They have no plan or rollover cover and are shown explicitly below.
  const spent = categories.reduce(
    (total, category) => total + (spending[category.id] ?? 0),
    uncategorizedSpend,
  );
  /**
   * **Spending that no plan reserved money for.**
   *
   * Measured per category and clamped at zero, because underspending Food does
   * not pay for overspending Fun Money — a plan is a set of promises, not one
   * pot. Rollover counts as cover, since that is money carried in rather than
   * earned this month.
   *
   * Example for Alex: Fun Money $850.00 against no plan, General Needs
   * $100.00, Dining $50.00 — $1,000.00 of the month nobody budgeted for.
   */
  const unplannedSpend = categories.reduce((total, category) => {
    const line = lines[category.id];
    const cover =
      Number(line?.planned_amount || 0) + Number(line?.rollover_amount || 0);
    return total + Math.max(0, (spending[category.id] ?? 0) - cover);
  }, uncategorizedSpend);
  const rollover = Object.values(lines).reduce(
    (total, line) => total + Number(line.rollover_amount || 0),
    0,
  );
  // **What arrives this month, not one twelfth of the year.** Being paid every
  // two weeks means ten months hold two cheques and two hold three; showing
  // the average in a two-cheque month plans money that will not turn up. The
  // stored `expected_income` stays as a manual override for anyone who wants
  // one, but the counted figure leads when the pay dates are known.
  const recurringIncome = context
    ? Number(
        context.recurring_month_income ??
          (context.income.exact
            ? context.income.month_total
            : expectedIncome || 0),
      )
    : null;
  const draftOneTimeIncome = Number(additionalIncome || 0);
  const paycheckOverage = Number(context?.paycheck_overage ?? 0);
  const unmatchedCategorizedIncome = Number(
    context?.unmatched_categorized_income ?? 0,
  );
  const unmappedRecurringFloor = Number(
    context?.unmapped_recurring_income_floor ?? 0,
  );
  const otherCategorizedIncome = context
    ? Math.max(
        0,
        unmatchedCategorizedIncome - unmappedRecurringFloor - draftOneTimeIncome,
      )
    : 0;
  const adaptiveAdjustment = context
    ? paycheckOverage + otherCategorizedIncome
    : 0;
  const additionalIncomeTotal =
    draftOneTimeIncome + paycheckOverage + otherCategorizedIncome;
  const adaptiveIncome = context
    ? Number(recurringIncome) + draftOneTimeIncome + adaptiveAdjustment
    : null;
  const income = adaptiveIncome ?? Number(expectedIncome || 0);
  /* The card panel and the category plan answer different questions and were
     stacked on one page, so reading either meant scrolling past the other.
     Tabs rather than a second page: it is still the budget, and the month
     picker and totals above belong to both. */
  const [tab, setTab] = useState<"plan" | "cards">("plan");

  const cards = context?.cards;
  const cardsUnpaid = Number(cards?.unpaid_total ?? 0);
  const cardsUnbudgeted = Number(cards?.unbudgeted_total ?? 0);
  const cardsOwed = Number(cards?.balance_total ?? 0);

  /**
   * Cards grouped the way his spreadsheet grouped them: his, hers, shared.
   *
   * Shared last and always present when it has cards, because "whose is this"
   * is the question the grouping exists to answer — two of these are called
   * "Rewards Card" and two "Cashback Card", and the name alone cannot tell them
   * apart. Owner order follows the data rather than a hardcoded pair, so a
   * third person joining does not need code.
   */
  const cardGroups = useMemo(() => {
    const rows = cards?.cards ?? [];
    const byOwner = new Map<string, CardRow[]>();
    for (const card of rows) {
      const key = card.owner_name ?? "";
      const bucket = byOwner.get(key);
      if (bucket) bucket.push(card);
      else byOwner.set(key, [card]);
    }
    return [...byOwner.entries()]
      .sort(([a], [b]) => (a === "" ? 1 : b === "" ? -1 : a.localeCompare(b)))
      .map(([owner, items]) => ({
        owner: owner || "Shared",
        cards: items,
        owed: items.reduce((sum, item) => sum + Number(item.balance_owed), 0),
      }));
  }, [cards]);
  const spendingTarget = planned + rollover;
  const remaining = spendingTarget - spent;
  // Nothing planned at all is its own state, not 100% of nothing. It used to
  // fall through to "100% used" beside "Plan needs attention" in red, which
  // accused you of overspending a budget you had not written yet — and did it
  // on day one of the month, when the honest message is "let's set one".
  // Beside Remaining, never inside it. Every one of those charges is already
  // counted as spending in the month it was made — folding the statement into
  // `spent` would count the same money twice. This is the *cash* question:
  // what still has to leave the account before the month is out.
  //
  // **And it subtracts `unbudgeted_total`, not `unpaid_total`.** Subtracting
  // the whole statement made exactly the double-count the line above warns
  // about, from the other side: a statement spans two budget months, and the
  // half that falls in *this* one is already inside `spent`. Alex caught it —
  // "$100.00 after card payments" on a month he knew had about $1,500 left.
  // What remains after cards is what is left of the plan, less only the card
  // money this month has not already planned for.
  const afterCards = remaining - cardsUnbudgeted;
  /**
   * **How much money is left, which is not what Remaining answers.**
   *
   * Remaining is how much of the plan is unspent: `planned − spent`. It never
   * looks at income, so on a month where the plan is smaller than the pay it
   * cannot tell you what is genuinely spare. Alex asked for both, in his own
   * arithmetic:
   *
   *   "we roughly have $2,500 left over each month" — income less the plan
   *   "we had to spend roughly $1,000.00 of unplanned money"
   *   "that number should be closer to $1,500"
   *
   * So: what came in, less what the plan has already claimed, less what got
   * spent that the plan never claimed. Money inside a category's plan is not
   * subtracted twice — the plan reserved it the moment it was written.
   *
   * Example: $6,500.00 − $4,000.00 − $1,000.00 = $1,500.00.
   */
  const leftOver = income - planned - unplannedSpend;
  // "2 of Alex's paydays land in August" reads as an answer; "biweekly x 26 /
  // 12" reads as a formula somebody has to check.
  const payLine = (() => {
    const counted = context?.income.sources.filter(
      (row) => row.payments !== null,
    );
    if (!counted?.length) return "Editable monthly estimate";
    return counted
      .map((row) => `${row.payments} × ${row.name}`)
      .join(" · ");
  })();
  // Only offer the override where the question exists. Twice a month is twice
  // in every month; there is nothing to toggle.
  const hasExtraCadence = Boolean(
    context?.income.sources.some(
      (row) =>
        row.payments !== null &&
        (row.cadence === "biweekly" || row.cadence === "weekly"),
    ),
  );
  const unplanned = spendingTarget <= 0;
  const budgetUsed = unplanned ? 0 : (spent / spendingTarget) * 100;
  const monthProgress = (() => {
    const now = new Date();
    if (
      now.getFullYear() !== month.getFullYear() ||
      now.getMonth() !== month.getMonth()
    ) return null;
    return (now.getDate() / new Date(now.getFullYear(), now.getMonth() + 1, 0).getDate()) * 100;
  })();
  const visibleCategories = useMemo(
    () =>
      categories.filter((category) => {
        if (focus === "all") return true;
        const line = lines[category.id] ?? emptyLine(category.id);
        const categorySpent = spending[category.id] ?? 0;
        const available =
          Number(line.planned_amount || 0) +
          Number(line.rollover_amount || 0) -
          categorySpent;
        if (focus === "attention") {
          return available < 0 || (categorySpent > 0 && !line.planned_amount);
        }
        return (
          Number(line.planned_amount || 0) > 0 ||
          Number(line.rollover_amount || 0) > 0 ||
          categorySpent > 0
        );
      }),
    [categories, focus, lines, spending],
  );

  const draft: BudgetDraft = {
    expected_income: expectedIncome, additional_income: additionalIncome,
    additional_income_label: additionalIncomeLabel,
    extra_paycheque: extraPaycheque, lines: Object.values(lines),
  };
  const draftSignature = budgetDraftSignature(draft);
  const dirty = ready && savedSignature !== draftSignature;

  useEffect(() => {
    if (!dirty) return;
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ""; };
    const leaveLink = (event: MouseEvent) => {
      const link = (event.target as Element | null)?.closest?.("a[href]") as HTMLAnchorElement | null;
      if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || link.target === "_blank" || link.hasAttribute("download")) return;
      if (link.getAttribute("href")?.startsWith("#")) return;
      if (!window.confirm("Leave this page and discard your unsaved budget edits?")) { event.preventDefault(); event.stopPropagation(); }
    };
    // shortcut: same-document Back needs Navigation API; add router draft recovery for older browsers.
    const navigation = (window as Window & { navigation?: EventTarget }).navigation;
    const traverse = (event: Event) => {
      const change = event as Event & { navigationType?: string; destination?: { sameDocument: boolean } };
      if (change.navigationType === "traverse" && change.destination?.sameDocument && change.cancelable &&
          !window.confirm("Leave this page and discard your unsaved budget edits?")) change.preventDefault();
    };
    window.addEventListener("beforeunload", beforeUnload);
    document.addEventListener("click", leaveLink, true);
    navigation?.addEventListener("navigate", traverse);
    return () => { window.removeEventListener("beforeunload", beforeUnload); document.removeEventListener("click", leaveLink, true); navigation?.removeEventListener("navigate", traverse); };
  }, [dirty]);

  function explain(metric: BudgetMetric) {
    setExplanation({ metric, snapshot: {
      month: monthKey(month), dirty, income, recurring: Number(recurringIncome ?? 0),
      oneTime: draftOneTimeIncome, overage: paycheckOverage, other: otherCategorizedIncome,
      unmatched: unmatchedCategorizedIncome, unmappedFloor: unmappedRecurringFloor,
      planned, rollover,
      spent, remaining, leftOver, unplanned: unplannedSpend,
      sources: context?.income.sources ?? [],
      categories: categories.map((category) => ({ id: category.id, name: category.name,
        planned: Number(lines[category.id]?.planned_amount || 0), rollover: Number(lines[category.id]?.rollover_amount || 0), actual: spending[category.id] ?? 0 })),
      uncategorized: uncategorizedSpend,
    } });
  }

  const refreshIncomeContext = useCallback(() => {
    contextRequests.current.invalidate();
    setLoadedContext(null);
    setFailedContext(null);
    setContextRetry((current) => current + 1);
  }, []);

  function updateLine(categoryId: string, patch: Partial<BudgetLine>) {
    if (editDisabled) return;
    setLines((current) => ({
      ...current,
      [categoryId]: { ...current[categoryId], ...patch },
    }));
  }

  function moveMonth(offset: number) {
    if (saving || (dirty && !window.confirm("Change months and discard your unsaved budget edits?"))) return;
    requests.current.invalidate();
    contextRequests.current.invalidate();
    mutationInFlight.current = false;
    setFailedContext(null);
    setLoadedMonth(null);
    setSaving(false);
    setError("");
    setNotice("");
    setLoading(true);
    setMonth(
      (current) =>
        new Date(current.getFullYear(), current.getMonth() + offset, 1),
    );
  }

  function choosePaycheckCount(value: boolean | null) {
    if (editDisabled || value === extraPaycheque) return;
    contextRequests.current.invalidate();
    setFailedContext(null);
    setNotice("");
    setExtraPaycheque(value);
  }

  function retryContext() {
    if (!ready || saving) return;
    contextRequests.current.invalidate();
    setFailedContext(null);
    setContextRetry((current) => current + 1);
  }

  async function reviewConflict() {
    const isCurrent = requests.current.capture();
    setConflictLoading(true);
    try {
      const current = await apiFetch<Budget>(`/budgets/${monthKey(month)}`).catch((reason: unknown) => {
        if (reason instanceof ApiError && reason.status === 404) return null;
        throw reason;
      });
      if (isCurrent()) setConflict({ budget: current, revision: current?.revision ?? "absent" });
    } catch (reason: unknown) {
      if (isCurrent()) setError(reason instanceof Error ? reason.message : "Could not load the saved plan. Your edits are kept.");
    } finally { if (isCurrent()) setConflictLoading(false); }
  }

  async function save() {
    if (editDisabled || !contextReady || conflict || mutationInFlight.current || !loadedMonth) return;
    mutationInFlight.current = true;
    const isCurrent = requests.current.capture();
    setSaving(true);
    setError("");
    setNotice("");
    const monthValue = loadedMonth;
    try {
      const result = await apiFetch<{ revision?: string }>(`/budgets/${monthValue}`, {
        method: "PUT",
        body: JSON.stringify({
          month: monthValue,
          expected_revision: revision,
          mode: "category",
          // Persist the selected month's exact recurring plan when Raven can
          // count it. The saved value is only a fallback for unknown months;
          // writing the annual average here resurrected it on later loads.
          expected_income: Number(
            recurringIncome ?? Number(expectedIncome || 0),
          ),
          additional_income: Number(additionalIncome || 0),
          additional_income_label: additionalIncomeLabel.trim() || null,
          extra_paycheque: extraPaycheque,
          lines: categories.map((category) => {
            const line = lines[category.id] ?? emptyLine(category.id);
            return {
              category_id: category.id,
              planned_amount: Number(line.planned_amount || 0),
              rollover_enabled: line.rollover_enabled,
              non_monthly_target:
                line.non_monthly_target === null ||
                line.non_monthly_target === ""
                  ? null
                  : Number(line.non_monthly_target),
              non_monthly_due_date: line.non_monthly_due_date || null,
              is_temporary: line.is_temporary,
              known_cost:
                line.known_cost === null || line.known_cost === ""
                  ? null
                  : Number(line.known_cost),
              expected_date: line.expected_date || null,
              notes: line.notes?.trim() || null,
            };
          }),
        }),
      });
      if (isCurrent()) {
        setRevision(result.revision ?? revision);
        setSavedSignature(draftSignature);
        setNotice("Monthly budget saved.");
      }
    } catch (reason) {
      if (!isCurrent()) return;
      setError(
        reason instanceof Error ? reason.message : "Could not save budget",
      );
      if (reason instanceof ApiError && reason.status === 409) {
        setConflict({ budget: null, revision: "" });
        await reviewConflict();
      }
    } finally {
      if (isCurrent()) {
        mutationInFlight.current = false;
        setSaving(false);
      }
    }
  }

  async function copyPreviousMonth() {
    if (editDisabled || mutationInFlight.current) return;
    mutationInFlight.current = true;
    const isCurrent = requests.current.capture();
    setSaving(true);
    setError("");
    setNotice("");
    const previous = new Date(month.getFullYear(), month.getMonth() - 1, 1);
    try {
      const previousBudget = await apiFetch<Budget>(`/budgets/${monthKey(previous)}`);
      if (!isCurrent()) return;
      const previousLines = new Map(
        previousBudget.lines.map((line) => [line.category_id, line]),
      );
      setExpectedIncome(String(previousBudget.expected_income ?? 0));
      // One-time income and temporary costs belong only to their original
      // month; copying a recurring baseline must not make them recur.
      setAdditionalIncome("0");
      setAdditionalIncomeLabel("");
      setLines(
        Object.fromEntries(
          categories.map((category) => {
            const source = previousLines.get(category.id);
            return [
              category.id,
              source && !source.is_temporary
                ? {
                    ...source,
                    id: undefined,
                    category_id: category.id,
                    rollover_amount: 0,
                  }
                : emptyLine(category.id),
            ];
          }),
        ),
      );
      setFocus("funded");
      setNotice(
        `${new Intl.DateTimeFormat("en-US", { month: "long" }).format(previous)} plan copied. Review it, then save this month.`,
      );
    } catch (reason) {
      if (!isCurrent()) return;
      setError(
        reason instanceof ApiError && reason.status === 404
          ? "The previous month does not have a saved budget yet."
          : reason instanceof Error
            ? reason.message
            : "Could not copy the previous month",
      );
    } finally {
      if (isCurrent()) {
        mutationInFlight.current = false;
        setSaving(false);
      }
    }
  }

  const monthLabel = new Intl.DateTimeFormat("en-US", {
    month: "long",
    year: "numeric",
  }).format(month);

  return (
    <>
      <div className="page-heading budget-heading">
        <div>
          <p className="eyebrow">Budget</p>
          <h1>{monthLabel}</h1>
          <p className="subtle">
            Plan what you expect to spend in each category.
          </p>
        </div>
        <div className="heading-actions">
          <button className="ghost-button" disabled={editDisabled} onClick={() => void copyPreviousMonth()} type="button">
            <Copy size={15} /> Copy previous month
          </button>
          <button className="primary-button" disabled={editDisabled || !contextReady || Boolean(conflict)} onClick={save}>
            {saving ? (
              <LoaderCircle className="spin" size={15} />
            ) : (
              <Save size={16} />
            )}
            Save month
          </button>
        </div>
      </div>

      <div className="toolbar budget-toolbar">
        <div className="month-switcher">
          <button aria-label="Previous month" onClick={() => moveMonth(-1)}>
            <ChevronLeft size={15} />
          </button>
          <span>
            <CalendarRange size={14} /> {monthLabel}
          </span>
          <button aria-label="Next month" onClick={() => moveMonth(1)}>
            <ChevronRight size={15} />
          </button>
        </div>
      </div>

      {error && (
        <div className="page-error" role="alert">
          <span>{error}</span>
          {!ready && !loading && (
            <button className="ghost-button" type="button" onClick={() => {
              requests.current.invalidate();
              setLoadedMonth(null);
              setLoading(true);
              setError("");
              setReloadVersion((current) => current + 1);
            }}>Retry this month</button>
          )}
        </div>
      )}
      {notice && (
        <div className="settings-notice">
          <Save size={14} /> {notice}
        </div>
      )}
      {dirty && <div className="settings-notice budget-dirty-notice" role="status"><Save size={14} /> Unsaved budget changes. Your displayed totals include these edits.</div>}
      {conflict && <section className="budget-conflict" aria-labelledby="budget-conflict-title">
        <h2 id="budget-conflict-title">Review the other saved changes</h2>
        <p>Your edits are kept. Another session changed this month. Compare the current saved plan before choosing what to keep.</p>
        {conflictLoading ? <p role="status">Loading current saved plan…</p> : conflict.revision ? <>
          <table><thead><tr><th scope="col">Setting</th><th scope="col">Saved now</th><th scope="col">Your draft</th></tr></thead><tbody>
            <tr><th scope="row">Recurring estimate</th><td>{currency(Number(conflict.budget?.expected_income ?? 0))}</td><td>{currency(Number(recurringIncome ?? expectedIncome))}</td></tr>
            <tr><th scope="row">One-time income</th><td>{currency(Number(conflict.budget?.additional_income ?? 0))} {conflict.budget?.additional_income_label}</td><td>{currency(draftOneTimeIncome)} {additionalIncomeLabel}</td></tr>
            <tr><th scope="row">Paycheck override</th><td>{conflict.budget?.extra_paycheque == null ? "Auto" : conflict.budget.extra_paycheque ? "Three" : "Two"}</td><td>{extraPaycheque == null ? "Auto" : extraPaycheque ? "Three" : "Two"}</td></tr>
            {[...new Set([...categories.map((category) => category.id), ...(conflict.budget?.lines ?? []).map((line) => line.category_id)])].map((id) => {
              const saved = conflict.budget?.lines.find((line) => line.category_id === id);
              const local = lines[id];
              return <tr key={id}><th scope="row">{categories.find((category) => category.id === id)?.name ?? saved?.category_name ?? "Category"}</th><td>{describeLine(saved)}</td><td>{describeLine(local)}</td></tr>;
            })}
          </tbody></table>
          <div className="heading-actions"><button className="ghost-button" type="button" onClick={() => { setConflict(null); setLoading(true); setReloadVersion((current) => current + 1); }}>Discard my draft and load saved plan</button><button className="primary-button" type="button" onClick={() => { setRevision(conflict.revision); setConflict(null); setError(""); setNotice("Saved changes reviewed. Your draft is kept. Save month to replace the reviewed plan."); }}>Keep my draft after reviewing</button></div>
        </> : <button className="ghost-button" type="button" onClick={() => void reviewConflict()}>Retry loading saved plan</button>}
      </section>}
      {ready && !contextReady && (
        <div className={contextError ? "page-error" : "settings-notice"} role={contextError ? "alert" : "status"}>
          <span>
            {contextError
              ? `${contextError} Your budget edits are kept. Retry paycheck totals before saving.`
              : "Updating paycheck totals before saving. Your budget edits are kept."}
          </span>
          {contextError && (
            <button className="ghost-button" disabled={saving} onClick={retryContext} type="button">
              Retry paycheck totals
            </button>
          )}
        </div>
      )}

      {loading ? (
        <section className="budget-loading" aria-label="Loading monthly plan" aria-busy="true">
          <p className="subtle" role="status">Loading monthly plan…</p>
          <div className="metric-grid budget-metrics" aria-hidden="true">
            {Array.from({ length: 5 }, (_, index) => (
              <article className="metric-card budget-metric" key={index}>
                <span className="budget-skeleton-line" />
                <strong className="budget-skeleton-line value" />
                <small className="budget-skeleton-line" />
              </article>
            ))}
          </div>
          <div className="panel" aria-hidden="true">
            {Array.from({ length: 3 }, (_, index) => <div className="budget-skeleton-row" key={index} />)}
          </div>
        </section>
      ) : ready ? (
        <fieldset className="budget-editing-controls" disabled={saving} aria-label="Monthly plan">
          <section aria-label="Monthly budget fundamentals" className="metric-grid budget-metrics">
            <article className="metric-card neutral budget-metric income">
              <span>Expected income</span>
              <strong>{contextReady ? currency(income) : "—"}</strong>
              {!contextReady ? (
                <small>Waiting for paycheck totals</small>
              ) : context?.income.exact ? (
                <small className="metric-note income-metric-note">
                  <span>{payLine}</span>
                  {additionalIncomeTotal > 0 && (
                    <span className="income-additional-line">
                      <b>+{currency(additionalIncomeTotal)} additional income</b>
                      <em>
                        {[
                          draftOneTimeIncome > 0
                            ? `One-time income ${currency(draftOneTimeIncome)}`
                            : "",
                          paycheckOverage > 0
                            ? `Paycheck overage ${currency(paycheckOverage)}`
                            : "",
                          otherCategorizedIncome > 0
                            ? `Other categorized income ${currency(otherCategorizedIncome)}`
                            : "",
                        ]
                          .filter(Boolean)
                          .join(" · ")}
                      </em>
                    </span>
                  )}
                </small>
              ) : (
                <small className="metric-note income-metric-note">
                  <span>Editable monthly estimate</span>
                  {additionalIncomeTotal > 0 && (
                    <span className="income-additional-line">
                      <b>+{currency(additionalIncomeTotal)} additional income</b>
                    </span>
                  )}
                </small>
              )}
              <button className="budget-details-button" type="button" disabled={!contextReady} onClick={() => explain("Expected income")}>Explain expected income</button>
            </article>
            <article className="metric-card red budget-metric planned">
              <span>Planned</span>
              <strong>
                {currency(
                  planned,
                )}
              </strong>
              <small>
                {!contextReady
                  ? "Waiting for paycheck totals"
                  : income
                  ? `${Math.round((planned / income) * 100)}% of income`
                  : "Add expected income"}
              </small>
            </article>
            <article className="metric-card orange budget-metric spent">
              <span>Spent</span>
              <strong>{currency(spent)}</strong>
              <small>Eligible spending{uncategorizedSpend > 0 ? ` · ${currency(uncategorizedSpend)} uncategorized` : ""}</small>
              <button className="budget-details-button" type="button" onClick={() => explain("Spent")}>Explain spending</button>
            </article>
            {/* The tone follows the number. A negative figure in a green card
                says "fine" and "not fine" at the same time. */}
            <article className={`metric-card budget-metric remaining ${remaining < 0 ? "red" : "green"}`}>
              <span>Remaining</span>
              <strong>{currency(remaining)}</strong>
              {/* Only when there is something to say. A statement whose
                  charges all fall in this month is fully budgeted for, and
                  repeating Remaining underneath itself with a different label
                  invites the reader to look for a difference that is not
                  there. */}
              {cardsUnbudgeted > 0 ? (
                <small>
                  <b className={afterCards < 0 ? "negative" : ""}>
                    {currency(afterCards)}
                  </b>{" "}
                  after last month&rsquo;s card charges
                </small>
              ) : (
                <small>{currency(rollover)} of the plan carried forward</small>
              )}
              <button className="budget-details-button" type="button" onClick={() => explain("Remaining")}>Explain remaining</button>
            </article>
            {/* **Deliberately the second green card**, sitting beside
                Remaining rather than replacing it. They are different
                questions and Alex asked to see both: Remaining is how much of
                the plan is unspent, this is how much money is actually spare.
                Labelling one of them "Remaining" and hiding the other is what
                made the page unreadable — he could not get it to agree with
                his own arithmetic because it was never answering him. */}
            <article
              className={`metric-card budget-metric leftover ${!income ? "neutral" : leftOver < 0 ? "red" : "green"}`}
            >
              <span>Left over</span>
              {/* No income figure means no answer, not an answer of minus the
                  whole plan. Showing −$1,500 in red because nobody has entered
                  a paycheck yet is a false alarm about a month that may be
                  perfectly funded. */}
              <strong className="ledger-total">{contextReady && income ? currency(leftOver) : "—"}</strong>
              <small className="metric-note leftover-metric-note">
                {!contextReady
                  ? "Waiting for paycheck totals"
                  : income
                  ? (
                    <>
                      {additionalIncomeTotal > 0 && (
                        <span>
                          Includes {currency(additionalIncomeTotal)} additional income
                        </span>
                      )}
                      <span>
                        {unplannedSpend > 0
                          ? `Expected income minus the plan minus ${currency(unplannedSpend)} in unplanned spending`
                          : "Expected income minus the plan; no unplanned spending"}
                      </span>
                    </>
                  )
                  : "Add expected income to see this"}
              </small>
              <button className="budget-details-button" type="button" disabled={!contextReady || !income} onClick={() => explain("Left over")}>Explain left over</button>
            </article>
          </section>

          {context?.income.exact && hasExtraCadence && (
            <CollapsibleSection
              storageKey="paycheques"
              summary={
                !contextReady ? "updating totals" : context.income.has_extra_paycheque
                  ? "three this month"
                  : "two this month"
              }
              title="Paychecks"
            >
            <section className="paycheque-toggle" aria-busy={!contextReady}>
              <div>
                <strong>
                  {!contextReady
                    ? "Refreshing this month’s paycheck totals"
                    : context.income.has_extra_paycheque
                    ? `${monthLabel} is a three-paycheck month`
                    : `${monthLabel} is an ordinary two-paycheck month`}
                </strong>
                <p>
                  Worked out from the paydays on file. Override it for this
                  month if a check lands a day on either side of the boundary and
                  the bank disagrees with the calendar.
                </p>
              </div>
              <div className="paycheque-options" role="group" aria-label="Paycheck count">
                {[
                  { value: null, label: "Auto" },
                  { value: false, label: "Two" },
                  { value: true, label: "Three" },
                ].map((option) => (
                  <button
                    aria-pressed={extraPaycheque === option.value}
                    className={extraPaycheque === option.value ? "selected" : ""}
                    key={String(option.value)}
                    onClick={() => choosePaycheckCount(option.value)}
                    type="button"
                  >
                    {option.label}
                  </button>
                ))}
              </div>
            </section>
            </CollapsibleSection>
          )}

          {cards && cards.cards.length > 0 && (
            <nav className="budget-tabs" aria-label="Budget sections">
              <button
                aria-current={tab === "plan"}
                className={tab === "plan" ? "active" : ""}
                onClick={() => setTab("plan")}
                type="button"
              >
                Plan
              </button>
              <button
                aria-current={tab === "cards"}
                className={tab === "cards" ? "active" : ""}
                onClick={() => setTab("cards")}
                type="button"
              >
                Credit cards
                <span>{currency(cardsOwed)}</span>
              </button>
            </nav>
          )}

          {tab === "cards" && cards && cards.cards.length > 0 && (
            /* Shown, never added in. Each of these charges is already counted
               as spending in the month it happened; the panel answers a
               different question — what still has to leave the account. */
            <section className="card-obligations">
              <div className="panel-heading">
                <div>
                  <p className="eyebrow">Statements this month</p>
                  <h2>Credit cards</h2>
                </div>
                {/* The headline is what is owed across every card — the
                    figure his spreadsheet totalled and then added to rent.
                    What is still to pay this month rides underneath it,
                    because that is a different question and conflating the two
                    is how you end up paying the wrong number. */}
                <span className="card-obligations-total">
                  <small>Owed across {cards.cards.length} card{cards.cards.length === 1 ? "" : "s"}</small>
                  <strong className={cardsOwed > 0 ? "negative" : "positive"}>
                    {currency(cardsOwed)}
                  </strong>
                  {/* Not "of it". The statement total and the balance are
                      different quantities — a month of charges can exceed what
                      is currently owed, because payments have been made
                      against it — and "$1,600.00 of $600.00" reads as an
                      arithmetic error. */}
                  <em>
                    {/* "billed" was wrong once `unpaid_total` started being
                        clamped by the real balance: a card can be billed
                        $1,300 and still owe $300 because the rest was paid
                        mid-cycle. This is what is left to pay, and it now says
                        so. The per-card rows still show what was billed. */}
                    {cardsUnpaid > 0
                      ? `${currency(cardsUnpaid)} still to pay`
                      : "statements all settled"}
                  </em>
                </span>
              </div>
              {cardGroups.map((group) => (
                <div className="card-owner-group" key={group.owner}>
                  <p className="card-owner-heading">
                    <span>{group.owner}</span>
                    <strong>{currency(group.owed)}</strong>
                  </p>
                  <ul>
                    {group.cards.map((card) => (
                      <li className={card.paid ? "settled" : ""} key={card.account_id}>
                        <div>
                          <strong>{card.name}</strong>
                          <small>
                            {card.closes_on ? (
                              <>
                                Closes {new Intl.DateTimeFormat("en-US", {
                                  month: "short",
                                  day: "numeric",
                                }).format(new Date(`${card.closes_on}T12:00:00`))}
                                {" · covers "}
                                {new Intl.DateTimeFormat("en-US", {
                                  month: "short",
                                  day: "numeric",
                                }).format(new Date(`${card.covers_from}T12:00:00`))}
                                {" onward"}
                                {/* "Still open" and "paid" together reads as a
                                    contradiction. Once they have paid it, the
                                    cycle being technically unfinished is not
                                    the story. */}
                                {card.provisional && !card.paid && " · still open"}
                              </>
                            ) : (
                              "No statement day set — balance counts, timing unknown"
                            )}
                          </small>
                          {card.closes_on && card.statement_outstanding !== undefined && <details className="budget-card-details">
                            <summary>Statement and payment breakdown{card.allocation_estimated ? " · estimated" : ""}</summary>
                            <dl>
                              <dt>This cycle’s statement</dt><dd>{currency(Number(card.amount))}</dd>
                              <dt>Payments applied to this cycle</dt><dd>{currency(Number(card.paid_amount ?? 0))}</dd>
                              <dt>This cycle still outstanding</dt><dd>{currency(Number(card.statement_outstanding))}</dd>
                              <dt>Earlier unpaid cycles</dt><dd>{currency(Number(card.prior_statement_outstanding ?? 0))}</dd>
                              <dt>Outstanding already in this month’s spending</dt><dd>{currency(Math.max(0, Number(card.outstanding) - Number(card.unbudgeted)))}</dd>
                              <dt>Outstanding from other budget months</dt><dd>{currency(Number(card.unbudgeted))}</dd>
                            </dl>
                            <p>{card.allocation_notice ?? "Completed payments are allocated to oldest charges first. Closing day is an assumed payment date; no bank due date is configured."}</p>
                          </details>}
                        </div>
                        <span className="card-obligation-amount">
                          <strong>{currency(Number(card.balance_owed))}</strong>
                          {/* The figure above is always the balance, so the
                              caption only earns its place when the statement
                              says something different. "$0.00 due" beside
                              "$5.00" is a riddle, not information. */}
                          <small>
                            {card.paid
                              ? "paid"
                              : Number(card.amount) > 0
                                ? `${currency(Number(card.amount))} billed`
                                : "balance"}
                          </small>
                          {/* Where the Remaining caption's number comes from.
                              Without this the budget says "$X after last
                              month's card charges" and no row on the page adds
                              up to X. */}
                          {!card.paid && Number(card.unbudgeted) > 0 && (
                            <small className="card-obligation-carried">
                              {currency(Number(card.unbudgeted))} from last month
                            </small>
                          )}
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              ))}
              <p className="card-obligations-note">
                Not added to Spent — every charge above is already counted in
                the month it was made. This is what you owe, not extra spending.
                {cards.unconfigured > 0 &&
                  ` ${cards.unconfigured} card${cards.unconfigured === 1 ? "" : "s"} ${cards.unconfigured === 1 ? "has" : "have"} no statement day, so ${cards.unconfigured === 1 ? "its" : "their"} balance is counted but not dated.`}
              </p>
            </section>
          )}

          {tab === "plan" && (
          <>
          <section
            className={`budget-pacing-card ${unplanned ? "unplanned" : remaining < 0 ? "over" : ""}`}
          >
            <span className="budget-pacing-icon"><PiggyBank size={21} /></span>
            <div className="budget-pacing-copy">
              {unplanned ? (
                <>
                  <small>No plan for {monthLabel} yet</small>
                  <strong>{currency(spent)} spent so far</strong>
                  <p className="budget-pacing-hint">
                    Give a category an amount below and this starts tracking
                    against it — or copy last month&apos;s plan to begin.
                  </p>
                </>
              ) : (
                <>
                  <small>{remaining >= 0 ? "Safe to spend" : "Plan needs attention"}</small>
                  <strong>{currency(Math.abs(remaining))}{remaining < 0 ? " over target" : " remaining"}</strong>
                  <div className="budget-pacing-track" aria-label={`${Math.round(budgetUsed)} percent of budget used`}>
                    <span style={{ width: `${Math.min(100, budgetUsed)}%` }} />
                    {monthProgress !== null && <i style={{ left: `${monthProgress}%` }} title={`${Math.round(monthProgress)}% through the month`} />}
                  </div>
                </>
              )}
            </div>
            {!unplanned && (
              <div className="budget-pacing-stats">
                <span><small>Budget used</small><strong>{Math.round(budgetUsed)}%</strong></span>
                <span><small>Month elapsed</small><strong>{monthProgress === null ? "—" : `${Math.round(monthProgress)}%`}</strong></span>
              </div>
            )}
          </section>

          {/* On the Budget page rather than a page of its own: a goal is a
              plan, and it belongs beside the rest of the month's plan. */}
          <CollapsibleSection
            defaultOpen={false}
            storageKey="obligations"
            title="Bills & obligations"
          >
            <PlannedObligations />
          </CollapsibleSection>

          <CollapsibleSection
            defaultOpen={false}
            storageKey="goals"
            title="Saving for"
          >
            <GoalsManager />
          </CollapsibleSection>

          <article className="panel budget-live-panel">
            <div className="budget-controls">
              {/* Named earners rather than one box. Two people paid different
                  amounts on different schedules cannot be described by a
                  single number — and working that number out by hand is how
                  the bi-weekly mistake gets made. */}
              <CollapsibleSection
                defaultOpen={false}
                storageKey="earners"
                summary={!contextReady ? "updating monthly total" : income ? `${currency(income)} this month` : undefined}
                title="Who earns what"
              >
                <IncomeSources
                  key={loadedMonth}
                  monthIncome={context?.income ?? null}
                  onChanged={refreshIncomeContext}
                />
              </CollapsibleSection>
              <div className="budget-one-time-income">
                <label className="field">
                  <span>One-time income this month</span>
                  <div className="money-input">
                    <span>$</span>
                    <input
                      min="0"
                      onChange={(event) => setAdditionalIncome(event.target.value)}
                      step="0.01"
                      type="number"
                      value={additionalIncome}
                    />
                  </div>
                </label>
                <label className="field">
                  <span>What is it?</span>
                  <input
                    maxLength={120}
                    onChange={(event) => setAdditionalIncomeLabel(event.target.value)}
                    placeholder="Reimbursement, rebate, side job…"
                    value={additionalIncomeLabel}
                  />
                </label>
              </div>
            </div>

            <p className="budget-carry-note">
              <strong>Carry</strong> keeps whatever is left in a category at
              the end of the month and adds it to next month&apos;s amount. It
              does not copy the figure you typed, and overspending carries
              nothing.
            </p>

            <div className="budget-focus-bar">
              <div>
                <small>Category focus</small>
                <strong>
                  {visibleCategories.length} of {categories.length} visible
                </strong>
              </div>
              <div className="segmented-control" aria-label="Budget category focus">
                <button
                  className={focus === "all" ? "active" : ""}
                  onClick={() => setFocus("all")}
                  type="button"
                >
                  All
                </button>
                <button
                  className={focus === "funded" ? "active" : ""}
                  onClick={() => setFocus("funded")}
                  type="button"
                >
                  Funded & active
                </button>
                <button
                  className={focus === "attention" ? "active spending" : ""}
                  onClick={() => setFocus("attention")}
                  type="button"
                >
                  Needs attention
                </button>
              </div>
            </div>

            <div className="budget-editor">
              {uncategorizedSpend > 0 && (
                <p className="budget-carry-note">
                  <strong>Uncategorized spending: {currency(uncategorizedSpend)}.</strong>{" "}
                  Included in Spent and unplanned spending. Categorize these transactions to assign them to a budget line.
                </p>
              )}
              <div className="budget-editor-row live header">
                <span>Category</span>
                <span>Planned</span>
                <span>Spent</span>
                <span>Remaining</span>
                <span>Rollover</span>
              </div>
              {visibleCategories.map((category) => {
                const line = lines[category.id] ?? emptyLine(category.id);
                const categorySpent = spending[category.id] ?? 0;
                const categoryBudget =
                  Number(line.planned_amount || 0) +
                  Number(line.rollover_amount || 0);
                const categoryAvailable = categoryBudget - categorySpent;
                // Share of this category's own plan that is gone. Unplanned
                // categories have no denominator, so they get no bar rather
                // than a full one — spending $40 against no plan is not "100%
                // used", it is a category nobody has budgeted yet.
                const used =
                  categoryBudget > 0
                    ? Math.min((categorySpent / categoryBudget) * 100, 100)
                    : 0;
                const overspent = categoryAvailable < 0;
                return (
                  <div
                    className={`budget-editor-row live ${category.flex_bucket}`}
                    key={category.id}
                  >
                    <span className="budget-category-name">
                      <i style={{ background: category.color }} />
                      <span>
                        <strong>{category.name}</strong>
                        <small>
                          {category.group_name} ·{" "}
                          {category.flex_bucket === "flex" &&
                          Number(line.planned_amount || 0) === 0
                            ? "Tracked without a target"
                            : category.flex_bucket.replace("_", " ")}
                          {category.is_archived && " · Archived"}
                        </small>
                      </span>
                    </span>
                    {/* Each value carries its own label. On a phone the header
                        row is gone — it cannot survive a card layout — so a
                        figure that does not say what it is would be exactly
                        the unreadable column of numbers this replaces. */}
                    <div className="budget-cell plan" data-label="Planned">
                      <div className="money-input compact">
                        <span>$</span>
                        <input
                          aria-label={`${category.name} planned amount`}
                          min="0"
                          onChange={(event) =>
                            updateLine(category.id, {
                              planned_amount: event.target.value,
                            })
                          }
                          step="0.01"
                          type="number"
                          value={line.planned_amount}
                        />
                      </div>
                    </div>
                    <div className="budget-cell spent" data-label="Spent">
                      <span>{currency(categorySpent)}</span>
                    </div>
                    <div className="budget-cell left" data-label="Remaining">
                      <span className={overspent ? "negative" : ""}>
                        {currency(categoryAvailable)}
                      </span>
                    </div>
                    {/* "Carry" carries the *leftover*, not the amount you
                        typed — plan 500, spend 420, and next month's line
                        starts 80 ahead of whatever you plan for it.
                        Overspending carries nothing rather than a debt. That
                        is not what the word implies on its own, and he read it
                        as "copy this figure forward", so the title says which
                        it is. */}
                    <label
                      className="rollover-toggle"
                      title={`Anything left over in ${category.name} at the end of the month is added to next month's amount. Overspending carries nothing.`}
                    >
                      <input
                        aria-label={`Carry unspent ${category.name} into next month`}
                        checked={line.rollover_enabled}
                        onChange={(event) =>
                          updateLine(category.id, {
                            rollover_enabled: event.target.checked,
                          })
                        }
                        type="checkbox"
                      />
                      Carry
                    </label>
                    {/* Spans the whole row, so it reads as belonging to the
                        category rather than to any one column. Decorative:
                        every number it encodes is already written above it. */}
                    {categoryBudget > 0 && (
                      <div
                        aria-hidden="true"
                        className={`budget-line-track${overspent ? " over" : ""}`}
                      >
                        <span style={{ width: `${used}%` }} />
                      </div>
                    )}
                    {(category.flex_bucket === "non_monthly" ||
                      category.flex_bucket === "goal") && (
                      <div className="budget-target-row budget-non-monthly-row">
                        <label className="field">
                          <span>Target amount</span>
                          <input
                            aria-label={`${category.name} target amount`}
                            min="0"
                            onChange={(event) =>
                              updateLine(category.id, {
                                non_monthly_target: event.target.value,
                              })
                            }
                            placeholder="0.00"
                            step="0.01"
                            type="number"
                            value={line.non_monthly_target ?? ""}
                          />
                        </label>
                        <label className="field">
                          <span>Target date</span>
                          <input
                            aria-label={`${category.name} target date`}
                            onChange={(event) =>
                              updateLine(category.id, {
                                non_monthly_due_date:
                                  event.target.value || null,
                              })
                            }
                            type="date"
                            value={line.non_monthly_due_date ?? ""}
                          />
                        </label>
                      </div>
                    )}
                    <div className="budget-target-row budget-temporary-row">
                      <label className="temporary-toggle">
                        <input
                          aria-label={`${category.name} is a temporary one-time budget line`}
                          checked={line.is_temporary}
                          onChange={(event) =>
                            updateLine(category.id, {
                              is_temporary: event.target.checked,
                            })
                          }
                          type="checkbox"
                        />
                        Temporary / one-time
                      </label>
                      {line.is_temporary && (
                        <>
                          <label className="field">
                            <span>Known cost</span>
                            <input
                              aria-label={`${category.name} known cost`}
                              min="0"
                              onChange={(event) =>
                                updateLine(category.id, {
                                  known_cost: event.target.value,
                                })
                              }
                              step="0.01"
                              type="number"
                              value={line.known_cost ?? ""}
                            />
                          </label>
                          <label className="field">
                            <span>Expected date</span>
                            <input
                              aria-label={`${category.name} expected date`}
                              onChange={(event) =>
                                updateLine(category.id, {
                                  expected_date: event.target.value || null,
                                })
                              }
                              type="date"
                              value={line.expected_date ?? ""}
                            />
                          </label>
                          <label className="field">
                            <span>Notes</span>
                            <input
                              aria-label={`${category.name} one-time notes`}
                              maxLength={400}
                              onChange={(event) =>
                                updateLine(category.id, { notes: event.target.value })
                              }
                              value={line.notes ?? ""}
                            />
                          </label>
                        </>
                      )}
                    </div>
                  </div>
                );
              })}
              {!visibleCategories.length && (
                <div className="budget-focus-empty">
                  <strong>No categories match this focus.</strong>
                  <small>
                    Try another view or add a plan amount to make a category
                    active.
                  </small>
                </div>
              )}
            </div>
          </article>
          </>
          )}
        </fieldset>
      ) : null}
      {explanation && <BudgetExplanation metric={explanation.metric} snapshot={explanation.snapshot} onClose={() => setExplanation(null)} />}
    </>
  );
}
