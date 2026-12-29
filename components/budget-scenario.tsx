"use client";

import { useState, type FormEvent } from "react";
import { Account } from "@/lib/accounts";
import { apiFetch } from "@/lib/api";
import { currency } from "@/lib/format";
import "./budget-scenario.css";

type Projection = {
  as_of_date: string;
  starting_balance: { account_name: string; amount: string };
  basis_notice: string;
  rows: { month: string; remaining_expected_income: string; remaining_planned_spending: string;
    opening_card_reserve: string; running_balance: string }[];
};

export function BudgetScenario({ accounts, month }: { accounts: Account[]; month: string }) {
  const eligible = accounts.filter((account) => account.kind === "asset" && ["checking", "savings", "cash"].includes(account.type));
  const [accountId, setAccountId] = useState("");
  const [months, setMonths] = useState("3");
  const [result, setResult] = useState<Projection | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const selected = eligible.some((account) => account.id === accountId) ? accountId : eligible[0]?.id ?? "";

  async function project(event: FormEvent) {
    event.preventDefault();
    if (busy || !selected) return;
    setBusy(true);
    setError("");
    try {
      setResult(await apiFetch<Projection>("/forecast/budget", {
        method: "POST",
        body: JSON.stringify({ start_month: month.slice(0, 7), months: Number(months),
          starting_balance: { account_id: selected }, basis: "remaining_from_today" }),
      }));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not calculate the projection");
    } finally {
      setBusy(false);
    }
  }

  return (
    <details className="budget-scenario">
      <summary>Plan ahead from today</summary>
      <p className="subtle">Apply the household’s remaining plan to a selected starting balance.
        Completed income and spending are removed, and existing card balances are reserved once.
        This calculation does not save or change your budget.</p>
      <form onSubmit={project}>
        <label className="field">Starting balance
          <select aria-label="Projection starting account" disabled={busy} value={selected}
            onChange={(event) => { setAccountId(event.target.value); setResult(null); }}>
            {eligible.map((account) => <option key={account.id} value={account.id}>{account.name}</option>)}
          </select>
        </label>
        <label className="field">Months
          <select aria-label="Projection months" disabled={busy} value={months}
            onChange={(event) => { setMonths(event.target.value); setResult(null); }}>
            {[1, 3, 6, 12].map((value) => <option key={value} value={value}>{value}</option>)}
          </select>
        </label>
        <button className="secondary-button" disabled={busy || !selected} type="submit">
          {busy ? "Calculating…" : "Calculate projection"}
        </button>
      </form>
      {!selected && <p>Add an asset account to choose a starting balance.</p>}
      {error && <p role="alert" className="negative">{error}</p>}
      {result && <div aria-live="polite">
        <p><strong>{result.starting_balance.account_name}: {currency(Number(result.starting_balance.amount))}</strong>
          {" · "}Recorded balance as of {result.as_of_date}</p>
        <p className="subtle">{result.basis_notice}</p>
        <div className="budget-scenario-table" role="region" aria-label="Monthly projection" tabIndex={0}>
          <table><thead><tr><th>Month</th><th>Income to come</th><th>Spending to come</th>
            <th>Card reserve</th><th>Projected available</th></tr></thead>
            <tbody>{result.rows.map((row) => <tr key={row.month}>
              <th scope="row">{row.month.slice(0, 7)}</th>
              <td>{currency(Number(row.remaining_expected_income))}</td>
              <td>{currency(Number(row.remaining_planned_spending))}</td>
              <td>{currency(Number(row.opening_card_reserve))}</td>
              <td>{currency(Number(row.running_balance))}</td>
            </tr>)}</tbody>
          </table>
        </div>
      </div>}
    </details>
  );
}
