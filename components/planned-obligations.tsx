"use client";

import { CalendarClock, Plus } from "lucide-react";
import { FormEvent, useCallback, useEffect, useState } from "react";
import { SelectField } from "@/components/select-field";
import { apiFetch } from "@/lib/api";
import { accountLabel } from "@/lib/accounts";
import { currency } from "@/lib/format";

type Cadence =
  | "weekly"
  | "biweekly"
  | "monthly"
  | "bimonthly"
  | "quarterly"
  | "annual";

type Obligation = {
  id: string;
  name: string;
  amount: string | number;
  cadence: Cadence;
  start_date: string;
  first_due_date: string;
  end_date: string | null;
  category_id: string | null;
  category_name: string | null;
  account_id: string | null;
  account_name: string | null;
  is_active: boolean;
};

type CategoryOption = {
  id: string;
  name: string;
  group_is_income: boolean;
  excluded_from_budget: boolean;
};

type AccountOption = {
  id: string;
  name: string;
  kind: string;
  mask: string | null;
  owner_name: string | null;
};

const cadences: Array<{ value: Cadence; label: string }> = [
  { value: "weekly", label: "Weekly" },
  { value: "biweekly", label: "Every two weeks" },
  { value: "monthly", label: "Monthly" },
  { value: "bimonthly", label: "Every two months" },
  { value: "quarterly", label: "Quarterly" },
  { value: "annual", label: "Yearly" },
];

function displayDate(value: string): string {
  return new Intl.DateTimeFormat(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  }).format(new Date(`${value}T12:00:00`));
}

export function PlannedObligations() {
  const [items, setItems] = useState<Obligation[]>([]);
  const [categories, setCategories] = useState<CategoryOption[]>([]);
  const [accounts, setAccounts] = useState<AccountOption[]>([]);
  const [adding, setAdding] = useState(false);
  const [name, setName] = useState("");
  const [amount, setAmount] = useState("");
  const [cadence, setCadence] = useState<Cadence>("monthly");
  const [startDate, setStartDate] = useState("");
  const [firstDueDate, setFirstDueDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [categoryId, setCategoryId] = useState("");
  const [accountId, setAccountId] = useState("");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [obligations, categoryRows, accountRows] = await Promise.all([
        apiFetch<Obligation[]>("/obligations"),
        apiFetch<CategoryOption[]>("/categories"),
        apiFetch<AccountOption[]>("/accounts"),
      ]);
      setItems(obligations);
      setCategories(
        categoryRows.filter(
          (item) => !item.group_is_income && !item.excluded_from_budget,
        ),
      );
      setAccounts(accountRows);
    } catch (cause) {
      setError(
        cause instanceof Error ? cause.message : "Could not load planned obligations",
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      apiFetch<Obligation[]>("/obligations"),
      apiFetch<CategoryOption[]>("/categories"),
      apiFetch<AccountOption[]>("/accounts"),
    ])
      .then(([obligations, categoryRows, accountRows]) => {
        if (cancelled) return;
        setItems(obligations);
        setCategories(
          categoryRows.filter(
            (item) => !item.group_is_income && !item.excluded_from_budget,
          ),
        );
        setAccounts(accountRows);
      })
      .catch((cause: unknown) => {
        if (cancelled) return;
        setError(
          cause instanceof Error ? cause.message : "Could not load planned obligations",
        );
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  async function create(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await apiFetch("/obligations", {
        method: "POST",
        body: JSON.stringify({
          name: name.trim(),
          amount: Number(amount),
          cadence,
          start_date: startDate,
          first_due_date: firstDueDate,
          end_date: endDate || null,
          category_id: categoryId || null,
          account_id: accountId || null,
          is_active: true,
        }),
      });
      setName("");
      setAmount("");
      setCadence("monthly");
      setStartDate("");
      setFirstDueDate("");
      setEndDate("");
      setCategoryId("");
      setAccountId("");
      setAdding(false);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not save obligation");
    } finally {
      setBusy(false);
    }
  }

  async function deactivate(item: Obligation) {
    setBusy(true);
    setError("");
    try {
      await apiFetch(`/obligations/${item.id}`, {
        method: "PATCH",
        body: JSON.stringify({ is_active: false }),
      });
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not stop obligation");
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="panel obligations-panel">
      <div className="settings-card-heading obligations-heading">
        <div>
          <h2>
            <CalendarClock size={16} /> Planned obligations
          </h2>
          <p className="subtle">
            Bills and commitments you explicitly expect. Transaction pattern
            detection never changes this list.
          </p>
        </div>
        {!adding && (
          <button
            className="ghost-button"
            disabled={loading || Boolean(error)}
            onClick={() => setAdding(true)}
            type="button"
          >
            <Plus size={14} /> Add an obligation
          </button>
        )}
      </div>

      {error && (
        <div role="alert">
          <p className="negative">{error}</p>
          {!busy && (
            <button className="ghost-button" onClick={() => void load()} type="button">
              Retry obligations
            </button>
          )}
        </div>
      )}

      {loading && <p className="subtle">Loading planned obligations…</p>}

      {adding && (
        <form className="obligation-form" onSubmit={create}>
          <label className="field">
            <span>Name</span>
            <input
              autoFocus
              maxLength={160}
              onChange={(event) => setName(event.target.value)}
              placeholder="Rent"
              required
              value={name}
            />
          </label>
          <div className="field-grid">
            <label className="field">
              <span>Amount</span>
              <div className="money-input">
                <span>$</span>
                <input
                  min="0.01"
                  onChange={(event) => setAmount(event.target.value)}
                  required
                  step="0.01"
                  type="number"
                  value={amount}
                />
              </div>
            </label>
            <div className="field">
              <span>Cadence</span>
              <SelectField
                ariaLabel="Obligation cadence"
                onChange={(value) => setCadence(value as Cadence)}
                options={cadences}
                value={cadence}
              />
            </div>
          </div>
          <div className="field-grid obligations-date-grid">
            <label className="field">
              <span>Starts</span>
              <input
                onChange={(event) => setStartDate(event.target.value)}
                required
                type="date"
                value={startDate}
              />
            </label>
            <label className="field">
              <span>First due</span>
              <input
                min={startDate || undefined}
                onChange={(event) => setFirstDueDate(event.target.value)}
                required
                type="date"
                value={firstDueDate}
              />
            </label>
            <label className="field">
              <span>Ends (optional)</span>
              <input
                min={startDate || undefined}
                onChange={(event) => setEndDate(event.target.value)}
                type="date"
                value={endDate}
              />
            </label>
          </div>
          <div className="field-grid">
            <div className="field">
              <span>Budget category</span>
              <SelectField
                ariaLabel="Obligation budget category"
                onChange={setCategoryId}
                options={[
                  { value: "", label: "No category" },
                  ...categories.map((item) => ({ value: item.id, label: item.name })),
                ]}
                value={categoryId}
              />
            </div>
            <div className="field">
              <span>Paid from</span>
              <SelectField
                ariaLabel="Obligation account"
                onChange={setAccountId}
                options={[
                  { value: "", label: "Any account" },
                  ...accounts.map((item) => ({
                    value: item.id,
                    label: accountLabel(item, accounts),
                  })),
                ]}
                value={accountId}
              />
            </div>
          </div>
          <div className="button-row">
            <button disabled={busy} type="submit">Save obligation</button>
            <button
              className="ghost-button"
              disabled={busy}
              onClick={() => setAdding(false)}
              type="button"
            >
              Cancel
            </button>
          </div>
        </form>
      )}

      {!loading && !error && !items.length && !adding ? (
        <p className="subtle obligations-empty">
          No planned obligations yet. Add only commitments you deliberately want
          included in budget forecasts.
        </p>
      ) : !loading && !error ? (
        <ul className="obligation-list">
          {items.map((item) => (
            <li key={item.id}>
              <div>
                <strong>{item.name}</strong>
                <small>
                  {cadences.find((option) => option.value === item.cadence)?.label}
                  {` · first due ${displayDate(item.first_due_date)}`}
                  {item.end_date ? ` · ends ${displayDate(item.end_date)}` : ""}
                </small>
                {(item.category_name || item.account_name) && (
                  <small>
                    {[item.category_name, item.account_name].filter(Boolean).join(" · ")}
                  </small>
                )}
              </div>
              <span>
                <strong>{currency(Number(item.amount))}</strong>
                <button
                  className="text-button negative"
                  disabled={busy}
                  onClick={() => deactivate(item)}
                  type="button"
                >
                  Stop future occurrences
                </button>
              </span>
            </li>
          ))}
        </ul>
      ) : null}
    </article>
  );
}
