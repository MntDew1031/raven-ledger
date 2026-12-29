"use client";

import { RotateCcw, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ApiError, apiFetch } from "@/lib/api";

type Undoable = {
  available: boolean;
  id?: string;
  kind?: string;
  summary?: string;
  created_at?: string;
  affects?: number;
};

/**
 * The way back from a bulk action.
 *
 * Shown after anything that changed several rows at once, because the reason
 * to hesitate before "apply all" is not knowing whether it can be taken back.
 * Polling is deliberately absent — the bar is refreshed by the pages that
 * cause actions, via the `raven:acted` event, so an idle tab is not asking the
 * server every few seconds whether a mistake has happened.
 */
export function UndoBar() {
  const [entry, setEntry] = useState<Undoable | null>(null);
  const [busy, setBusy] = useState(false);
  const [dismissed, setDismissed] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const undoing = useRef(false);

  useEffect(() => {
    let cancelled = false;
    const check = () =>
      apiFetch<Undoable>("/activity/undoable")
        .then((result) => {
          if (!cancelled) setEntry(result);
        })
        .catch(() => {
          if (!cancelled) setEntry(null);
        });
    void check();
    // Refreshed by whatever caused an action rather than by polling, so an
    // idle tab is not asking the server every few seconds whether a mistake
    // has happened.
    const handler = () => {
      setNotice("");
      void check();
    };
    window.addEventListener("raven:acted", handler);
    return () => {
      cancelled = true;
      window.removeEventListener("raven:acted", handler);
    };
  }, []);

  async function undoShownEntry() {
    if (!entry?.id || undoing.current) return;
    const shownId = entry.id;
    undoing.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await apiFetch<{ restored: number; skipped: number }>(
        "/activity/undo",
        { method: "POST", body: JSON.stringify({ expected_entry_id: shownId }) },
      );
      setNotice(
        `Put back ${result.restored} change${result.restored === 1 ? "" : "s"}.` +
          (result.skipped
            ? ` ${result.skipped} could not be safely restored and were left unchanged. This can happen after a newer edit or for an older action record.`
            : ""),
      );
      setEntry(null);
      window.dispatchEvent(new Event("raven:undone"));
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 409) {
        setError("The latest action changed. Review the new summary before undoing.");
        try {
          setEntry(await apiFetch<Undoable>("/activity/undoable"));
        } catch {
          setEntry(null);
        }
      } else {
        setError(cause instanceof Error ? cause.message : "That action could not be undone.");
      }
    } finally {
      undoing.current = false;
      setBusy(false);
    }
  }

  if (notice) {
    return (
      <div className="undo-bar done" role="status">
        <RotateCcw size={14} /> {notice}
        <button
          aria-label="Dismiss"
          className="ghost-button"
          onClick={() => setNotice("")}
          type="button"
        >
          <X size={13} />
        </button>
      </div>
    );
  }

  if (!entry?.available || !entry.id || dismissed === entry.id) {
    return error ? <div className="page-error" role="alert">{error}</div> : null;
  }

  return (
    <div className="undo-bar" role="status">
      <div>
        <strong>{entry.summary}</strong>
        {entry.affects ? <small>{entry.affects} transactions</small> : null}
        {error && <p className="negative" role="alert">{error}</p>}
      </div>
      <div className="undo-bar-actions">
        <button
          aria-label="Dismiss"
          className="ghost-button"
          disabled={busy}
          onClick={() => setDismissed(entry.id ?? null)}
          type="button"
        >
          <X size={13} />
        </button>
        <button
          className="ghost-button"
          disabled={busy}
          onClick={() => void undoShownEntry()}
          type="button"
        >
          <RotateCcw size={13} /> Undo
        </button>
      </div>
    </div>
  );
}
