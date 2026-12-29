export type TransactionEditValues = {
  merchant_name: string;
  account_id: string;
  posted_date: string;
  amount: number;
  category_id: string | null;
  notes: string | null;
  reviewed: boolean;
  excluded_from_budget: boolean;
  budget_month: string | null;
  tag_ids: string[];
};

/** A stale editor may change its dirty fields, never replay its whole snapshot. */
export function transactionEditPatch(
  initial: TransactionEditValues,
  current: TransactionEditValues,
  isManual: boolean,
): Partial<TransactionEditValues> {
  const patch: Partial<TransactionEditValues> = {};
  const fields = [
    "merchant_name", "category_id", "notes", "reviewed", "excluded_from_budget", "budget_month",
    ...(isManual ? ["account_id", "posted_date", "amount"] as const : []),
  ] as const;
  for (const field of fields) {
    if (initial[field] !== current[field]) Object.assign(patch, { [field]: current[field] });
  }
  const tagSet = (ids: string[]) => JSON.stringify([...new Set(ids)].sort());
  if (tagSet(initial.tag_ids) !== tagSet(current.tag_ids)) {
    patch.tag_ids = [...current.tag_ids];
  }
  return patch;
}
