"use client";

import { LoaderCircle, LogOut, UserPlus } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { AuthShell } from "@/components/auth-shell";
import { ApiError, apiFetch } from "@/lib/api";

type InvitePreview = {
  household_name: string;
  invited_email: string;
  role: "owner" | "member" | "viewer";
  expires_at: string;
};

type Session = {
  user: { email: string };
};

const ROLE_COPY: Record<InvitePreview["role"], string> = {
  owner: "You will be able to manage everything in this household.",
  member: "You will be able to view and edit household finances.",
  viewer: "You will be able to view household finances without editing them.",
};

export function JoinHousehold({ token: initialToken }: { token?: string }) {
  const router = useRouter();
  const tokenRef = useRef(initialToken ?? "");
  const [invite, setInvite] = useState<InvitePreview | null>(null);
  const [session, setSession] = useState<Session | null>(null);
  const [loading, setLoading] = useState(true);
  const [inviteError, setInviteError] = useState("");
  const [accepted, setAccepted] = useState(false);
  const [message, setMessage] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const matches = session?.user.email.toLowerCase() === invite?.invited_email.toLowerCase();

  useEffect(() => {
    let cancelled = false;
    async function load() {
      let token = initialToken ?? "";
      if (!token) {
        const fragment = window.location.hash.slice(1);
        if (!fragment) {
          if (!cancelled) {
            setInviteError("This invitation link is missing its private code.");
            setLoading(false);
          }
          return;
        }
        try {
          token = decodeURIComponent(fragment);
          window.history.replaceState(null, "", "/join");
        } catch {
          if (!cancelled) {
            setInviteError("This invitation link is not valid.");
            setLoading(false);
          }
          return;
        }
      }
      tokenRef.current = token;
      try {
        const preview = await apiFetch<InvitePreview>(
          "/auth/invites/preview",
          {
            method: "POST",
            body: JSON.stringify({ token }),
          },
        );
        if (!cancelled) setInvite(preview);
      } catch (reason) {
        if (!cancelled) {
          setInviteError(
            reason instanceof ApiError && reason.status === 404
              ? "This invitation is invalid, already used, or expired."
              : "This invitation could not be loaded right now.",
          );
        }
      }
      try {
        const active = await apiFetch<Session>("/auth/me");
        if (!cancelled) setSession(active);
      } catch {
        if (!cancelled) setSession(null);
      }
      if (!cancelled) setLoading(false);
    }
    load();
    return () => {
      cancelled = true;
    };
  }, [initialToken]);

  async function signOut() {
    try {
      await apiFetch("/auth/logout", { method: "POST" });
    } finally {
      router.replace("/login");
    }
  }

  async function join() {
    if (!invite || !session || !matches) return;
    setSubmitting(true);
    setMessage("");
    try {
      await apiFetch("/households/invites/accept", {
        method: "POST",
        body: JSON.stringify({ token: tokenRef.current }),
      });
      setAccepted(true);
    } catch (reason) {
      setMessage(reason instanceof ApiError ? reason.message : "Could not accept the invitation.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthShell
      headline="Join the household."
      intro="One shared ledger, separate sign-ins. Your password is only ever yours."
    >
      {loading && (
        <div className="login-form auth-status">
          <LoaderCircle className="spin" size={20} aria-hidden="true" />
          <p>Checking this invitation…</p>
        </div>
      )}

      {!loading && inviteError && (
        <div className="login-form">
          <h2>Invitation unavailable</h2>
          <p>{inviteError}</p>
          <p className="auth-alt">
            Ask the household owner to send a new invitation, or{" "}
            <Link href="/login">sign in</Link> if you already have an account.
          </p>
        </div>
      )}

      {!loading && invite && !inviteError && (
        <div className="login-form">
          <h2>{accepted ? "Invitation accepted" : "You have been invited"}</h2>
          <div className="invite-callout">
            <strong>{invite.household_name}</strong>
            <span>{ROLE_COPY[invite.role]}</span>
          </div>
          {accepted ? (
            <p>Open the <Link href="/">ledger switcher on the dashboard</Link> to access this household.</p>
          ) : !session ? (
            <p>
              <Link href="/login">Sign in</Link> with your existing Raven account for{" "}
              <strong>{invite.invited_email}</strong>, then open this invitation link again.
            </p>
          ) : matches ? (
            <button className="primary-button" disabled={submitting} onClick={join} type="button">
              <UserPlus size={15} /> {submitting ? "Accepting…" : "Accept invitation"}
            </button>
          ) : (
            <>
              <p>Sign in as <strong>{invite.invited_email}</strong>, then open this invitation again.</p>
              <button className="ghost-button" onClick={signOut} type="button">
                <LogOut size={15} /> Sign out
              </button>
            </>
          )}
          {message && <p className="negative" role="alert">{message}</p>}
        </div>
      )}
    </AuthShell>
  );
}
