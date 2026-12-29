import type { BudgetLine } from "@/lib/finance";

export type BudgetDraft = {
  expected_income: string | number;
  additional_income: string | number;
  additional_income_label: string | null;
  extra_paycheque: boolean | null;
  lines: BudgetLine[];
};

export function budgetDraftSignature(draft: BudgetDraft): string {
  return JSON.stringify({
    expected_income: Number(draft.expected_income || 0),
    additional_income: Number(draft.additional_income || 0),
    additional_income_label: draft.additional_income_label?.trim() || null,
    extra_paycheque: draft.extra_paycheque ?? null,
    lines: draft.lines.map((line) => ({
      category_id: line.category_id,
      planned_amount: Number(line.planned_amount || 0),
      rollover_enabled: line.rollover_enabled,
      non_monthly_target: line.non_monthly_target === "" || line.non_monthly_target == null ? null : Number(line.non_monthly_target),
      non_monthly_due_date: line.non_monthly_due_date || null,
      is_temporary: Boolean(line.is_temporary),
      known_cost: line.known_cost === "" || line.known_cost == null ? null : Number(line.known_cost),
      expected_date: line.expected_date || null,
      notes: line.notes?.trim() || null,
    })).sort((a, b) => a.category_id.localeCompare(b.category_id)),
  });
}
