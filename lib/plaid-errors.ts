type ConnectionRecovery = { title: string; detail: string; needsReconnect?: boolean };

export function connectionRecovery(code: string | null): ConnectionRecovery | null {
  const unsupportedRulePrefix = "RULE_PATTERN_UNSUPPORTED:";
  if (code?.startsWith(unsupportedRulePrefix) && code.length > unsupportedRulePrefix.length) {
    const ruleId = code.slice(unsupportedRulePrefix.length);
    return {
      title: "An automation rule needs attention",
      detail:
        `Rule ${ruleId} uses a regular expression outside Raven's supported syntax. Sync stopped before bank or transaction work. Edit or disable that rule in Automation → Rules, then sync again.`,
    };
  }
  switch (code) {
    case "ITEM_LOGIN_REQUIRED":
    case "PENDING_EXPIRATION":
    case "PENDING_DISCONNECT":
      return {
        title: "Needs reconnect",
        detail:
          "Reconnect this existing connection to refresh your bank authorization and keep your accounts, transaction history, and review decisions. Do not add the bank again with Connect with Plaid.",
        needsReconnect: true,
      };
    case "SANDBOX_BANK_SYNC_DISABLED":
      return {
        title: "Bank sync is disabled in sandboxes",
        detail:
          "Use your real household for bank operations. This legacy connection can still be disconnected or cleaned up from the sandbox.",
      };
    case "SYNC_IDENTITY_CONFLICT":
      return {
        title: "Sync paused to protect your ledger",
        detail:
          "Purchase counts or saved decisions differ between bank feeds. Existing transactions, approvals, and the sync checkpoint were left unchanged. Ask your Raven Ledger operator to run the reconnected-account repair in dry-run mode, review the conflicting rows, and resolve them before retrying Sync now. Do not approve duplicates, delete reviewed history, or add this bank again.",
      };
    case "SYNC_SPLIT_AMOUNT_CHANGED":
      return {
        title: "A split transaction's bank total changed",
        detail:
          "Your original split allocation was kept intact. Remove the affected split, sync again to receive the corrected bank amount, then split the updated transaction again. Do not edit the split parent's amount directly.",
      };
    default:
      return null;
  }
}
