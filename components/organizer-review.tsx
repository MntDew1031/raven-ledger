"use client";

import {
  ArrowLeftRight,
  Check,
  CircleCheck,
  Copy as CopyIcon,
  ListChecks,
  LoaderCircle,
  PiggyBank,
  Receipt,
  Tag,
  Undo2,
  X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, apiFetch } from "@/lib/api";
import { Category } from "@/lib/finance";
import { currency } from "@/lib/format";
import { prettyMerchant } from "@/lib/merchant";
import { PendingEdits } from "@/lib/pending-edits";
import { SelectField } from "@/components/select-field";
import { UndoBar } from "@/components/undo-bar";

type Kind =
  | "duplicate"
  | "transfer"
  | "exclusion"
  | "category"
  | "rule"
  | "budget";

type Proposal = {
  id: string;
  kind: Kind;
  status: string;
  payload: Record<string, string | number | string[]>;
  rationale: string;
  confidence: string | number;
  created_at: string;
  revision: string;
};

type RunResult = Record<Kind, number>;

const REFRESH_REQUIRED =
  "Suggestions changed since you opened them. Refresh suggestions and review the latest version before applying.";

// Ordered most certain first, which is also least-thought-first: the queue
// should open on the things that barely need reading.
const GROUPS: { kind: Kind; title: string; blurb: string; icon: typeof Tag }[] = [
  {
    kind: "duplicate",
    title: "The same charge, twice",
    blurb:
      "Providers sometimes post a charge again when it settles. The first is kept; only the repeat is excluded.",
    icon: CopyIcon,
  },
  {
    kind: "transfer",
    title: "Money moving between your accounts",
    blurb:
      "Counted twice today — once leaving, once arriving. Marking these stops them showing as income and spending.",
    icon: ArrowLeftRight,
  },
  {
    kind: "exclusion",
    title: "Refunds that cancel a charge",
    blurb:
      "The purchase was undone. Excluding both leaves the month showing what it actually cost.",
    icon: Undo2,
  },
  {
    kind: "category",
    title: "Categories",
    blurb: "Where these look like they belong, based on how you have filed them before.",
    icon: Tag,
  },
  {
    kind: "rule",
    title: "Rules worth writing",
    blurb:
      "Merchants settled enough to stop being asked about. A rule outranks every later guess.",
    icon: Receipt,
  },
  {
    kind: "budget",
    title: "Budget amounts",
    blurb:
      "From what you have actually spent, not what a rule of thumb says you should. Read these before accepting.",
    icon: PiggyBank,
  },
];

function describe(item: Proposal): string {
  const p = item.payload;
  switch (item.kind) {
    case "transfer":
      return `${prettyMerchant(String(p.from_label ?? "Outflow"))} → ${prettyMerchant(String(p.to_label ?? "inflow"))} · ${currency(Number(p.amount))}`;
    case "duplicate":
    case "exclusion":
      return `${prettyMerchant(String(p.merchant ?? "Refund"))} · ${currency(Number(p.amount))}`;
    case "category":
      return `${prettyMerchant(String(p.merchant ?? "Transaction"))} · ${currency(Number(p.amount))}`;
    case "rule":
      return `${prettyMerchant(String(p.sample_label ?? p.merchant_pattern))} · ${p.affects} transactions`;
    case "budget":
      return String(p.category_name ?? "");
    default:
      return "";
  }
}

export function OrganizerReview() {
  const [proposals, setProposals] = useState<Proposal[]>([]);
  const [categories, setCategories] = useState<Category[]>([]);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [lastRun, setLastRun] = useState<RunResult | null>(null);
  const [loading, setLoading] = useState(true);
  const [pendingCount, setPendingCount] = useState(0);
  const [drafts, setDrafts] = useState<Record<string, Proposal["payload"]>>({});
  const [editErrors, setEditErrors] = useState<Record<string, string>>({});
  const [needsRefresh, setNeedsRefresh] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  // Updated before React rerenders, so queued operations use the last response
  // we actually received rather than a proposal captured by an older handler.
  const proposalsRef = useRef<Proposal[]>([]);
  const conflictRef = useRef(false);
  const draftsRef = useRef<Record<string, Proposal["payload"]>>({});
  const queuedDrafts = useRef(new Map<string, string>());
  const edits = useRef(new PendingEdits());
  const decisionLock = useRef(false);

  const replaceProposals = useCallback((rows: Proposal[]) => {
    proposalsRef.current = rows;
    setProposals(rows);
  }, []);

  const load = useCallback(async () => {
    const [rows, cats] = await Promise.all([
      apiFetch<Proposal[]>("/organizer/proposals"),
      apiFetch<Category[]>("/categories"),
    ]);
    replaceProposals(rows);
    setCategories(cats);
  }, [replaceProposals]);

  useEffect(() => {
    let cancelled = false;
    Promise.all([
      apiFetch<Proposal[]>("/organizer/proposals"),
      apiFetch<Category[]>("/categories"),
    ])
      .then(([rows, cats]) => {
        if (cancelled) return;
        replaceProposals(rows);
        setCategories(cats);
      })
      .catch((cause: unknown) => {
        if (!cancelled) {
          setError(cause instanceof Error ? cause.message : "Suggestions could not be loaded.");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [replaceProposals]);

  function showConflict(cause: unknown) {
    if (!(cause instanceof ApiError) || cause.status !== 409) return;
    conflictRef.current = true;
    setNeedsRefresh(true);
    setError(REFRESH_REQUIRED);
  }

  function currentProposal(id: string): Proposal {
    const item = proposalsRef.current.find((row) => row.id === id);
    if (!item || typeof item.revision !== "string" || !item.revision || item.status !== "pending" || conflictRef.current) {
      throw new ApiError(REFRESH_REQUIRED, 409);
    }
    return item;
  }

  async function refreshSuggestions() {
    if (decisionLock.current || loading) return;
    decisionLock.current = true;
    setRefreshing(true);
    setError("");
    try {
      // Let requests already sent finish before replacing their revisions. A
      // conflict prevents queued-but-unsent edits from reaching the server.
      await edits.current.wait(proposalsRef.current.map((item) => item.id), false);
      await load();
      draftsRef.current = {};
      queuedDrafts.current.clear();
      edits.current = new PendingEdits();
      setDrafts({});
      setEditErrors({});
      setSelected(new Set());
      conflictRef.current = false;
      setNeedsRefresh(false);
      setNotice("Suggestions refreshed. Review them before applying; local drafts were cleared.");
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Suggestions could not be refreshed.");
    } finally {
      decisionLock.current = false;
      setRefreshing(false);
    }
  }

  async function run() {
    if (decisionLock.current || conflictRef.current || edits.current.hasPending() || hasUnsavedDrafts() || loading) return;
    decisionLock.current = true;
    setRunning(true);
    setError("");
    setNotice("");
    try {
      const result = await apiFetch<RunResult>("/organizer/run", {
        method: "POST",
      });
      setLastRun(result);
      setSelected(new Set());
      await load();
      // Only saved drafts can reach this point. The new list must not inherit
      // a prior suggestion's local overlay, even if its ID was reused.
      draftsRef.current = {};
      queuedDrafts.current.clear();
      edits.current = new PendingEdits();
      setDrafts({});
      setEditErrors({});
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "That run did not finish");
    } finally {
      decisionLock.current = false;
      setRunning(false);
    }
  }

  async function decide(ids: string[], approve: boolean) {
    if (!ids.length || decisionLock.current || conflictRef.current || loading) return;
    decisionLock.current = true;
    setBusy(true);
    setError("");
    try {
      if (approve) {
        // Also captures a focused input's draft if its blur has not run yet.
        proposalsRef.current.filter((item) => ids.includes(item.id)).forEach(saveDraft);
      }
      await edits.current.wait(ids, approve);
      // PATCH responses may have advanced these revisions while we waited.
      const expectedRevisions = Object.fromEntries(
        ids.map((id) => [id, currentProposal(id).revision]),
      );
      const result = await apiFetch<{ applied?: number; skipped?: unknown[] }>(
        `/organizer/proposals/${approve ? "approve" : "reject"}`,
        {
          method: "POST",
          body: JSON.stringify({ proposal_ids: ids, expected_revisions: expectedRevisions }),
        },
      );
      const skipped = result.skipped?.length ?? 0;
      setNotice(
        approve
          ? `Applied ${result.applied ?? 0}.${skipped ? ` ${skipped} had moved on and were left alone.` : ""}`
          : `Dismissed ${ids.length}.`,
      );
      setSelected(new Set());
      // A successful response confirms every requested pending ID was decided
      // (including stale/skipped targets). Leave other rows and their drafts
      // untouched; a list reload could replace an unrelated in-flight edit.
      replaceProposals(proposalsRef.current.filter((item) => !ids.includes(item.id)));
      const nextDrafts = { ...draftsRef.current };
      ids.forEach((id) => {
        delete nextDrafts[id];
        queuedDrafts.current.delete(id);
      });
      draftsRef.current = nextDrafts;
      setDrafts(nextDrafts);
      setEditErrors((current) => {
        const next = { ...current };
        ids.forEach((id) => { delete next[id]; });
        return next;
      });
      // Tells the undo bar something happened, rather than having it poll.
      window.dispatchEvent(new Event("raven:acted"));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "That did not work");
      showConflict(cause);
    } finally {
      decisionLock.current = false;
      setBusy(false);
    }
  }

  function updateDraft(item: Proposal, payload: Proposal["payload"]) {
    if (decisionLock.current || conflictRef.current) return;
    draftsRef.current = {
      ...draftsRef.current,
      [item.id]: { ...draftsRef.current[item.id], ...payload },
    };
    setDrafts(draftsRef.current);
  }

  function saveDraft(item: Proposal) {
    if (conflictRef.current) return;
    const payload = draftsRef.current[item.id];
    if (!payload) return;
    const signature = JSON.stringify(payload);
    const queue = edits.current;
    if (queuedDrafts.current.get(item.id) === signature && !queue.failed(item.id)) return;
    const latest = proposalsRef.current.find((row) => row.id === item.id);
    if (!queue.hasPending(item.id) && !queue.failed(item.id) && latest &&
        Object.entries(payload).every(([key, value]) => String(latest.payload[key] ?? "") === String(value))) return;

    queuedDrafts.current.set(item.id, signature);
    setPendingCount((count) => count + 1);
    void queue.enqueue(item.id, async () => {
      try {
        const current = currentProposal(item.id);
        if ("planned_amount" in payload) {
          const amount = String(payload.planned_amount).trim();
          if (!amount || !Number.isFinite(Number(amount)) || Number(amount) < 0) {
            throw new Error("Enter a valid amount of zero or more.");
          }
        }
        const saved = await apiFetch<Proposal>(`/organizer/proposals/${item.id}`, {
          method: "PATCH",
          body: JSON.stringify({ payload, expected_revision: current.revision }),
        });
        if (saved?.id !== item.id || typeof saved.revision !== "string" || !saved.revision || saved.status !== "pending") {
          throw new ApiError(REFRESH_REQUIRED, 409);
        }
        // Store the full server response synchronously before the next queued
        // edit starts. In particular, never invent a new revision locally.
        replaceProposals(proposalsRef.current.map((row) =>
          row.id === item.id ? saved : row,
        ));
        // The server may normalize an amount (250 -> 250.00). Acknowledge
        // only this request's draft; an edit typed while it saved stays put.
        if (JSON.stringify(draftsRef.current[item.id]) === signature) {
          const remaining = { ...draftsRef.current };
          delete remaining[item.id];
          draftsRef.current = remaining;
          setDrafts(remaining);
          if (queuedDrafts.current.get(item.id) === signature) {
            queuedDrafts.current.delete(item.id);
          }
        }
        setEditErrors((current) => {
          const next = { ...current };
          delete next[item.id];
          return next;
        });
      } catch (cause) {
        showConflict(cause);
        setEditErrors((current) => ({
          ...current,
          [item.id]: cause instanceof Error ? cause.message : "This edit could not be saved.",
        }));
        throw cause;
      }
    }).catch(() => {
      // The row shows the error, and the queue continues to block approval.
    }).finally(() => setPendingCount((count) => count - 1));
  }

  function editCategory(item: Proposal, categoryId: string) {
    if (decisionLock.current || conflictRef.current) return;
    const category = categories.find((c) => c.id === categoryId);
    updateDraft(item, {
      category_id: categoryId,
      category_name: category?.name ?? "",
    });
    saveDraft(item);
  }

  function toggle(id: string) {
    if (decisionLock.current || conflictRef.current) return;
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  function hasUnsavedDrafts() {
    return proposalsRef.current.some((item) => {
      const draft = draftsRef.current[item.id];
      return draft && (edits.current.failed(item.id) ||
        Object.entries(draft).some(([key, value]) => String(item.payload[key] ?? "") !== String(value)));
    });
  }

  const categoryOptions = categories
    .filter((c) => !c.group_is_income)
    .map((c) => ({ value: c.id, label: c.name, hint: c.group_name }));

  const blocked = busy || running || refreshing || needsRefresh;

  return (
    <>
      <div className="page-heading">
        <div>
          <h1>Suggestions</h1>
          <p className="subtle">
            It reads the whole ledger and writes down what it would change.
            Review each suggestion, and adjust categories or budget amounts
            before applying. Nothing changes until you agree.
          </p>
        </div>
        <button
          className="primary-button"
          disabled={blocked || loading || pendingCount > 0 || hasUnsavedDrafts()}
          onClick={() => void run()}
          type="button"
        >
          {running ? (
            <LoaderCircle className="spin" size={15} />
          ) : (
            <ListChecks size={15} />
          )}
          {running ? "Looking…" : "Look over my ledger"}
        </button>
      </div>

      <UndoBar />

      {error && <div className="page-error" role="alert">{error}</div>}
      {needsRefresh && (
        <div className="settings-notice" role="status">
          <p>
            Your local drafts are still shown. Refreshing replaces them with the
            latest saved suggestions and clears your selection. Nothing is applied
            automatically.
          </p>
          <button
            className="ghost-button"
            disabled={busy || running || refreshing}
            onClick={() => void refreshSuggestions()}
            type="button"
          >
            {refreshing ? "Refreshing…" : "Refresh suggestions"}
          </button>
        </div>
      )}
      {notice && <div className="settings-notice">{notice}</div>}
      {loading && <p className="subtle" role="status">Loading suggestions…</p>}
      {pendingCount > 0 && <p className="subtle" role="status">Saving your edits before applying…</p>}

      {!loading && !error && lastRun && !proposals.length && (
        <article className="panel organizer-empty">
          <Check className="positive" size={22} />
          <h2>Nothing to change.</h2>
          <p className="subtle">
            Raven read everything and did not find anything worth moving. That
            is the good outcome.
          </p>
        </article>
      )}

      {!loading && !error && !lastRun && !proposals.length && (
        <article className="panel organizer-empty">
          <CircleCheck className="positive" size={22} />
          <h2>Nothing waiting</h2>
          <p className="subtle">
            Press <strong>Look over my ledger</strong> and Raven will go through
            your transactions, spot money moving between your own accounts,
            suggest categories, and propose rules and budget amounts — all as
            suggestions you approve one by one or all at once.
          </p>
        </article>
      )}

      {proposals.length > 0 && (
        <div className="organizer-bulk">
          <span>
            <strong>{selected.size}</strong> of {proposals.length} selected
          </span>
          <div>
            <button
              className="ghost-button"
              disabled={blocked}
              onClick={() =>
                setSelected(
                  selected.size === proposals.length
                    ? new Set()
                    : new Set(proposals.map((p) => p.id)),
                )
              }
              type="button"
            >
              {selected.size === proposals.length ? "Select none" : "Select all"}
            </button>
            <button
              className="ghost-button danger"
              disabled={blocked || !selected.size}
              onClick={() => void decide([...selected], false)}
              type="button"
            >
              <X size={13} /> Dismiss
            </button>
            <button
              className="primary-button"
              disabled={blocked || !selected.size}
              onClick={() => void decide([...selected], true)}
              type="button"
            >
              <Check size={14} /> Apply {selected.size || ""}
            </button>
          </div>
        </div>
      )}

      {GROUPS.map((group) => {
        const rows = proposals.filter((item) => item.kind === group.kind);
        if (!rows.length) return null;
        const Icon = group.icon;
        return (
          <article className="panel organizer-group" key={group.kind}>
            <div className="organizer-group-heading">
              <span className="organizer-group-icon">
                <Icon size={17} />
              </span>
              <div>
                <h2>{group.title}</h2>
                <p className="subtle">{group.blurb}</p>
              </div>
              <button
                className="ghost-button"
                disabled={blocked}
                onClick={() =>
                  setSelected((current) => {
                    const next = new Set(current);
                    rows.forEach((r) => next.add(r.id));
                    return next;
                  })
                }
                type="button"
              >
                Select {rows.length}
              </button>
            </div>

            <ul className="organizer-list">
              {rows.map((item) => (
                <li className={selected.has(item.id) ? "picked" : ""} key={item.id}>
                  <label className="organizer-pick">
                    <input
                      aria-label={`Select ${describe(item)}`}
                      checked={selected.has(item.id)}
                      disabled={blocked}
                      onChange={() => toggle(item.id)}
                      type="checkbox"
                    />
                  </label>
                  <div className="organizer-body">
                    <strong>{describe(item)}</strong>
                    <p>{item.rationale}</p>

                    {item.kind === "category" && (
                      <div className="organizer-edit">
                        <span>File as</span>
                        <SelectField
                          ariaLabel="Category for this transaction"
                          disabled={blocked}
                          onChange={(value) => void editCategory(item, value)}
                          options={categoryOptions}
                          value={String(drafts[item.id]?.category_id ?? item.payload.category_id ?? "")}
                        />
                      </div>
                    )}

                    {item.kind === "budget" && (
                      <div className="organizer-edit">
                        <span>Plan</span>
                        <div className="money-input compact">
                          <span>$</span>
                          <input
                            aria-label={`Planned amount for ${item.payload.category_name}`}
                            value={String(drafts[item.id]?.planned_amount ?? item.payload.planned_amount ?? "")}
                            disabled={blocked}
                            min="0"
                            onChange={(event) => updateDraft(item, { planned_amount: event.target.value })}
                            onBlur={() => {
                              if (!decisionLock.current) saveDraft(item);
                            }}
                            step="1"
                            type="number"
                          />
                        </div>
                      </div>
                    )}
                    {editErrors[item.id] && (
                      <div className="page-error" role="alert">
                        <p>{editErrors[item.id]} This suggestion has not been applied.</p>
                        <button
                          className="ghost-button"
                          disabled={blocked}
                          onClick={() => saveDraft(item)}
                          type="button"
                        >
                          Retry save
                        </button>
                      </div>
                    )}
                  </div>
                  <div className="organizer-row-actions">
                    <button
                      aria-label="Dismiss this one"
                      className="ghost-button"
                      disabled={blocked}
                      onClick={() => void decide([item.id], false)}
                      type="button"
                    >
                      <X size={13} />
                    </button>
                    <button
                      aria-label="Apply this one"
                      className="ghost-button positive"
                      disabled={blocked}
                      onClick={() => void decide([item.id], true)}
                      type="button"
                    >
                      <Check size={13} />
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          </article>
        );
      })}
    </>
  );
}
