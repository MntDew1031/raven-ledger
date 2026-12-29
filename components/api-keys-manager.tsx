"use client";

import {
  ArrowRight,
  BookOpen,
  CheckCircle2,
  Copy,
  Eye,
  KeyRound,
  LoaderCircle,
  PenLine,
  ShieldCheck,
  Trash2,
  TriangleAlert,
} from "lucide-react";
import { FormEvent, useCallback, useEffect, useState } from "react";
import { apiFetch } from "@/lib/api";

type ApiKey = {
  id: string;
  name: string;
  prefix: string;
  can_write: boolean;
  last_used_at: string | null;
  revoked_at: string | null;
  created_at: string;
};

type Created = ApiKey & { secret: string };

function when(value: string | null): string {
  if (!value) return "never";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "never";
  return parsed.toLocaleString(undefined, {
    dateStyle: "medium",
    timeStyle: "short",
  });
}

export function ApiKeysManager({ isOwner }: { isOwner: boolean }) {
  const [keys, setKeys] = useState<ApiKey[]>([]);
  const [name, setName] = useState("");
  const [canWrite, setCanWrite] = useState(false);
  const [created, setCreated] = useState<Created | null>(null);
  const [copied, setCopied] = useState(false);
  const [confirmMcpWrite, setConfirmMcpWrite] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const load = useCallback(async () => {
    if (!isOwner) return;
    try {
      setKeys(await apiFetch<ApiKey[]>("/households/api-keys"));
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not load keys");
    }
  }, [isOwner]);

  useEffect(() => {
    if (!isOwner) return;
    let cancelled = false;
    apiFetch<ApiKey[]>("/households/api-keys")
      .then((rows) => {
        if (!cancelled) setKeys(rows);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [isOwner]);

  if (!isOwner) {
    return (
      <article className="panel settings-section">
        <KeyRound className="positive" size={22} />
        <h2>API keys</h2>
        <p className="onboarding-note">
          A key can read or change everything in this household, so keys are
          managed by its owner.
        </p>
      </article>
    );
  }

  async function createKey(keyName: string, keyCanWrite: boolean) {
    setBusy(true);
    setError("");
    setCopied(false);
    try {
      const key = await apiFetch<Created>("/households/api-keys", {
        method: "POST",
        body: JSON.stringify({ name: keyName, can_write: keyCanWrite }),
      });
      setCreated(key);
      setName("");
      setCanWrite(false);
      setConfirmMcpWrite(false);
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not create it");
    } finally {
      setBusy(false);
    }
  }

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await createKey(name.trim(), canWrite);
  }

  async function revoke(key: ApiKey) {
    setBusy(true);
    setError("");
    try {
      await apiFetch(`/households/api-keys/${key.id}`, { method: "DELETE" });
      await load();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not revoke it");
    } finally {
      setBusy(false);
    }
  }

  async function copySecret(secret: string) {
    setError("");
    try {
      if (!navigator.clipboard) {
        throw new Error("Clipboard access is unavailable in this browser");
      }
      await navigator.clipboard.writeText(secret);
      setCopied(true);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not copy the key");
    }
  }

  const live = keys.filter((key) => !key.revoked_at);
  const hasCodexMcpReadKey = live.some(
    (key) => key.name.toLocaleLowerCase() === "codex mcp" && !key.can_write,
  );
  const hasCodexMcpWriteKey = live.some(
    (key) =>
      key.name.toLocaleLowerCase() === "codex mcp (write)" && key.can_write,
  );
  const createdForMcpRead =
    created?.name.toLocaleLowerCase() === "codex mcp" && !created.can_write;
  const createdForMcpWrite =
    created?.name.toLocaleLowerCase() === "codex mcp (write)" &&
    created.can_write;
  const createdForMcp = createdForMcpRead || createdForMcpWrite;

  const secretPanel = created ? (
    <div className="api-key-secret">
      <p role="status" aria-live="polite">
        <strong>Copy this key now.</strong> It is the only time Raven can show
        it. Raven stores only a hash, so the key cannot be recovered later.
      </p>
      <code>{created.secret}</code>
      {createdForMcp && (
        <p className="mcp-secret-next-step">
          Put this key in your local MCP configuration. Do not paste it into a
          chat, screenshot, note, or source file.{" "}
          {createdForMcpWrite && (
            <>
              To enable supported write requests, also set{" "}
              <code>RAVEN_ALLOW_WRITES=true</code> in the local MCP environment.
            </>
          )}
        </p>
      )}
      <div>
        <button
          className="ghost-button"
          onClick={() => void copySecret(created.secret)}
          type="button"
        >
          <Copy aria-hidden="true" size={13} /> {copied ? "Copied" : "Copy key"}
        </button>
        {createdForMcp && (
          <a
            className="ghost-button"
            href="https://github.com/MntDew1031/raven-ledger/blob/main/docs/MCP.md"
            rel="noreferrer"
            target="_blank"
          >
            Continue setup <ArrowRight aria-hidden="true" size={13} />
          </a>
        )}
        <button
          className="ghost-button"
          onClick={() => setCreated(null)}
          type="button"
        >
          Done
        </button>
      </div>
    </div>
  ) : null;

  return (
    <article className="panel settings-section api-keys">
      <KeyRound className="positive" size={22} />
      <h2>API keys</h2>
      <p>
        Give another tool its own key, so it can be revoked on its own. A
        read key answers questions about this ledger; a write key can also
        change it. No key can reach backups or create other keys.
      </p>

      <section className="mcp-key-setup" aria-labelledby="mcp-key-heading">
        <div className="mcp-key-heading">
          <span className="mcp-key-icon" aria-hidden="true">
            <KeyRound size={19} />
          </span>
          <div>
            <span className="mcp-key-badge">Recommended</span>
            <h3 id="mcp-key-heading">Connect Codex with MCP</h3>
          </div>
        </div>
        <p>
          Give Codex a dedicated <strong>read-only</strong> key named{" "}
          <code>Codex MCP</code>. It can answer questions from this ledger, but
          it cannot change your financial records.
        </p>

        <ol className="mcp-key-steps">
          <li>
            <span aria-hidden="true">1</span>
            <div>
              <strong>Create the key</strong>
              <small>Raven shows the secret once and never stores it.</small>
            </div>
          </li>
          <li>
            <span aria-hidden="true">2</span>
            <div>
              <strong>Connect locally</strong>
              <small>Add it to your MCP configuration, never to a chat.</small>
            </div>
          </li>
          <li>
            <span aria-hidden="true">3</span>
            <div>
              <strong>Stay in control</strong>
              <small>Revoke this key here without affecting Raven sign-ins.</small>
            </div>
          </li>
        </ol>

        {hasCodexMcpReadKey && (
          <p className="mcp-key-existing">
            <CheckCircle2 aria-hidden="true" size={15} /> A read-only{" "}
            <code>Codex MCP</code> key is active. Create another only if you no
            longer have its secret, then revoke the old one below.
          </p>
        )}
        {hasCodexMcpWriteKey && (
          <p className="mcp-key-existing write">
            <PenLine aria-hidden="true" size={15} /> A write-enabled{" "}
            <code>Codex MCP (write)</code> key is active. Write requests remain
            blocked unless your local MCP environment also allows writes.
          </p>
        )}

        <div className="mcp-key-actions">
          <button
            className="primary-button"
            disabled={busy}
            onClick={() => void createKey("Codex MCP", false)}
            type="button"
          >
            {busy ? (
              <LoaderCircle aria-hidden="true" className="spin" size={14} />
            ) : (
              <KeyRound aria-hidden="true" size={14} />
            )}
            {hasCodexMcpReadKey
              ? "Create another MCP key"
              : "Create read-only MCP key"}
          </button>
          <a
            className="ghost-button"
            href="https://github.com/MntDew1031/raven-ledger/blob/main/docs/MCP.md"
            rel="noreferrer"
            target="_blank"
          >
            <BookOpen aria-hidden="true" size={14} /> Read the setup guide
          </a>
        </div>
        <p className="mcp-key-safety">
          <ShieldCheck aria-hidden="true" size={15} /> Dedicated and revocable:
          disconnect Codex at any time without changing your Raven password.
        </p>

        <div className="mcp-write-option">
          <button
            aria-controls="mcp-write-confirm"
            aria-expanded={confirmMcpWrite}
            className="text-button mcp-write-reveal"
            onClick={() => setConfirmMcpWrite((current) => !current)}
            type="button"
          >
            <PenLine aria-hidden="true" size={14} />
            {hasCodexMcpWriteKey
              ? "Create another write-enabled key"
              : "Need Codex to edit supported records?"}
          </button>

          {confirmMcpWrite && (
            <div
              aria-labelledby="mcp-write-confirm-heading"
              className="mcp-write-confirm"
              id="mcp-write-confirm"
              role="group"
            >
              <div className="mcp-write-confirm-heading">
                <TriangleAlert aria-hidden="true" size={18} />
                <strong id="mcp-write-confirm-heading">
                  Create a separate write-enabled key?
                </strong>
              </div>
              <p>
                This key carries Raven write access. Within MCP, supported edit
                tools also require{" "}
                <code>RAVEN_ALLOW_WRITES=true</code> in your local MCP
                configuration, so write requests work only when both controls
                are present.
              </p>
              <p>
                Treat the key like a password. Raven MCP never exposes
                deletion, administrator controls, backups, bank connections,
                or bank credentials.
              </p>
              <div className="mcp-write-confirm-actions">
                <button
                  className="ghost-button mcp-write-confirm-button"
                  disabled={busy}
                  onClick={() =>
                    void createKey("Codex MCP (write)", true)
                  }
                  type="button"
                >
                  {busy ? (
                    <LoaderCircle
                      aria-hidden="true"
                      className="spin"
                      size={14}
                    />
                  ) : (
                    <KeyRound aria-hidden="true" size={14} />
                  )}
                  Create write-enabled key
                </button>
                <button
                  className="text-button"
                  disabled={busy}
                  onClick={() => setConfirmMcpWrite(false)}
                  type="button"
                >
                  Cancel
                </button>
              </div>
            </div>
          )}
        </div>
      </section>

      {createdForMcp && secretPanel}

      <section className="api-key-manual" aria-labelledby="other-api-keys-heading">
        <div>
          <h3 id="other-api-keys-heading">Other integrations</h3>
          <p>
            Create a custom key for another trusted tool. Choose write access
            only when that integration must edit your ledger.
          </p>
        </div>

        <form className="api-key-form" onSubmit={create}>
          <input
            aria-label="What is this key for"
            maxLength={80}
            onChange={(event) => setName(event.target.value)}
            placeholder="What is it for? e.g. Open WebUI"
            required
            value={name}
          />
          <div className="api-key-scope" role="group" aria-label="What it may do">
            <button
              aria-pressed={!canWrite}
              className={!canWrite ? "active" : ""}
              onClick={() => setCanWrite(false)}
              type="button"
            >
              <Eye aria-hidden="true" size={13} /> Read only
            </button>
            <button
              aria-pressed={canWrite}
              className={canWrite ? "active" : ""}
              onClick={() => setCanWrite(true)}
              type="button"
            >
              <PenLine aria-hidden="true" size={13} /> Read and write
            </button>
          </div>
          <button
            className="primary-button"
            disabled={busy || !name.trim()}
            type="submit"
          >
            {busy ? (
              <LoaderCircle aria-hidden="true" className="spin" size={14} />
            ) : (
              <KeyRound aria-hidden="true" size={14} />
            )}
            Create key
          </button>
        </form>
      </section>

      {created && !createdForMcp && secretPanel}

      {error && (
        <p className="negative ai-probe-result" role="alert">
          {error}
        </p>
      )}

      {live.length > 0 && (
        <ul className="api-key-list">
          {live.map((key) => (
            <li key={key.id}>
              <div>
                <strong>{key.name}</strong>
                <small>
                  <code>{key.prefix}…</code> ·{" "}
                  {key.can_write ? "read and write" : "read only"} · last used{" "}
                  {when(key.last_used_at)}
                </small>
              </div>
              <button
                aria-label={`Revoke ${key.name}`}
                className="ghost-button danger"
                disabled={busy}
                onClick={() => void revoke(key)}
                type="button"
              >
                <Trash2 size={13} />
              </button>
            </li>
          ))}
        </ul>
      )}

      <p className="onboarding-note">
        Send it as <code>Authorization: Bearer …</code>, or{" "}
        <code>X-Raven-Key</code> if your tool reserves that header. Revoking
        takes effect on the key&apos;s next request.
      </p>
    </article>
  );
}
