"use client";

import { useEffect, useRef, useState } from "react";
import { apiFetch } from "@/lib/api";
import { currency } from "@/lib/format";

export type BudgetMetric = "Expected income" | "Spent" | "Remaining" | "Left over";
type TransactionSource = {
  id: string; name: string; amount: number | string; posted_date: string;
  effective_budget_month?: string; category_name?: string;
  income_source_name?: string | null; paycheck_overage?: string | number;
  classification?: string;
};
type Explanation = {
  income_transactions: TransactionSource[];
  spending_transactions: TransactionSource[];
  spending_transaction_count: number;
  offset: number; limit: number;
  totals: { actual: string | number };
  income: { paycheck_overage: string | number; unmatched_categorized_income: string | number };
};
export type BudgetMetricSnapshot = {
  month: string; dirty: boolean; income: number; recurring: number; oneTime: number;
  overage: number; other: number; unmatched: number; unmappedFloor: number;
  planned: number; rollover: number; spent: number; remaining: number;
  leftOver: number; unplanned: number;
  sources: { id: string; name: string; payments: number | null; month_amount: string | number }[];
  categories: { id: string; name: string; planned: number; rollover: number; actual: number }[];
  uncategorized: number;
};

export function BudgetExplanation({ metric, snapshot, onClose }: {
  metric: BudgetMetric; snapshot: BudgetMetricSnapshot; onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [data, setData] = useState<Explanation | null>(null);
  const [error, setError] = useState("");
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const [loading, setLoading] = useState(true);
  useEffect(() => { dialog.current?.showModal(); }, []);
  useEffect(() => {
    let active = true;
    apiFetch<Explanation>(`/budgets/${snapshot.month}/explanation?offset=${offset}`)
      .then((result) => { if (active) { setData(result); setError(""); } })
      .catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : "Could not load source transactions."); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [snapshot.month, offset, retry]);
  const incomeView = metric === "Expected income" || metric === "Left over";
  const spendingView = metric !== "Expected income";
  return <dialog ref={dialog} className="budget-details-dialog" aria-labelledby="budget-details-title" onCancel={onClose} onClose={onClose}>
    <header><div><p className="eyebrow">How this is calculated</p><h2 id="budget-details-title">{metric}</h2></div><button className="ghost-button" type="button" onClick={onClose} autoFocus>Close</button></header>
    <p>{snapshot.dirty ? "Uses your unsaved plan shown on this page." : "Uses the plan shown on this page."} Spending counts against its effective budget month. Income uses completed deposits posted in this calendar month.</p>
    <p className="budget-detail-arithmetic">
      {metric === "Expected income" && `${currency(snapshot.recurring)} recurring + ${currency(snapshot.oneTime)} one-time + ${currency(snapshot.overage)} paycheck overage + ${currency(snapshot.other)} other income = ${currency(snapshot.income)}`}
      {metric === "Spent" && `Eligible categorized outflows + ${currency(snapshot.uncategorized)} uncategorized = ${currency(snapshot.spent)}`}
      {metric === "Remaining" && `${currency(snapshot.planned)} planned + ${currency(snapshot.rollover)} carried forward − ${currency(snapshot.spent)} spent = ${currency(snapshot.remaining)}`}
      {metric === "Left over" && `${currency(snapshot.income)} expected income − ${currency(snapshot.planned)} plan − ${currency(snapshot.unplanned)} unplanned spending = ${currency(snapshot.leftOver)}`}
    </p>
    {incomeView && <section><h3>Income sources and adjustments</h3><dl>
      {snapshot.sources.map((source) => <div key={source.id} style={{ display: "contents" }}><dt>{source.name}{source.payments !== null ? ` · ${source.payments} paychecks` : " · monthly estimate"}</dt><dd>{currency(Number(source.month_amount))}</dd></div>)}
      <dt>Recurring baseline used</dt><dd>{currency(snapshot.recurring)}</dd><dt>One-time plan</dt><dd>{currency(snapshot.oneTime)}</dd><dt>Matched paycheck overage</dt><dd>{currency(snapshot.overage)}</dd><dt>Other categorized income added</dt><dd>{currency(snapshot.other)}</dd>
    </dl><p>Other income = max($0, {currency(snapshot.unmatched)} unmatched categorized deposits − {currency(snapshot.unmappedFloor)} reserved for unmapped paychecks − {currency(snapshot.oneTime)} one-time plan). Mapping normal paychecks makes extra income easier to distinguish.</p>
      <p>Each mapped paycheck adds only the part above its configured per-check amount. A smaller paycheck does not lower the configured plan.</p>
      {data && (Number(data.income.paycheck_overage) !== snapshot.overage || Number(data.income.unmatched_categorized_income) !== snapshot.unmatched) && <p role="status">Recorded income or paycheck mappings have changed since this page loaded. The arithmetic above explains your displayed totals; the source list below shows the latest records. Your draft is kept.</p>}
      {data && <ul>{data.income_transactions.map((transaction) => <li key={transaction.id}><a href={`/transactions?transaction_id=${transaction.id}`}>{transaction.name}</a> · {transaction.posted_date} · {currency(Number(transaction.amount))}{transaction.income_source_name ? ` · ${transaction.income_source_name}; ${currency(Number(transaction.paycheck_overage || 0))} over configured paycheck` : " · unmatched categorized income pool"}</li>)}</ul>}
    </section>}
    {spendingView && <section><h3>Category arithmetic</h3><dl>{snapshot.categories.filter((row) => row.planned || row.rollover || row.actual).map((row) => <div key={row.id} style={{ display: "contents" }}><dt>{row.name} · plan {currency(row.planned)} + carry {currency(row.rollover)}</dt><dd>{currency(row.actual)} spent</dd></div>)}<dt>Uncategorized outflows</dt><dd>{currency(snapshot.uncategorized)}</dd></dl><p>Spending uses gross eligible outflows, including uncategorized spending. Transfers and excluded categories do not count. Card payments are not added again.</p><p>Unplanned spending adds each category’s spending above its plan plus carry, and all uncategorized spending. Unused cover in another category does not cancel it.</p>
      {data && Number(data.totals.actual) !== snapshot.spent && <p role="status">Recorded spending has changed since this page loaded: {currency(Number(data.totals.actual))} now, versus {currency(snapshot.spent)} displayed. Your draft is kept; save or review it before reloading.</p>}
      {data && <><h3>Source spending transactions</h3><p>{data.spending_transaction_count} contributing transactions; showing {data.spending_transactions.length ? data.offset + 1 : 0}–{data.offset + data.spending_transactions.length}.</p><ul>{data.spending_transactions.map((transaction) => <li key={transaction.id}><a href={`/transactions?transaction_id=${transaction.id}`}>{transaction.name}</a> · {currency(Number(transaction.amount))} · {transaction.category_name}<br /><small>Posted {transaction.posted_date}; budget month {transaction.effective_budget_month?.slice(0, 7)}</small></li>)}</ul><div className="heading-actions"><button className="ghost-button" type="button" disabled={loading || offset === 0} onClick={() => { setLoading(true); setOffset(Math.max(0, offset - 100)); }}>Previous transactions</button><button className="ghost-button" type="button" disabled={loading || offset + data.limit >= data.spending_transaction_count} onClick={() => { setLoading(true); setOffset(offset + 100); }}>Next transactions</button></div></>}
    </section>}
    {loading && <p role="status">Loading source transactions…</p>}
    {error && <div role="alert"><p>{error} The calculation above still explains the displayed figures.</p><button className="ghost-button" type="button" onClick={() => { setLoading(true); setRetry(retry + 1); }}>Retry source transactions</button></div>}
  </dialog>;
}
