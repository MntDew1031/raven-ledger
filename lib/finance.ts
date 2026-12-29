export type Category = {
  is_archived?: boolean;
  id: string;
  group_id: string;
  group_name: string;
  group_is_income: boolean;
  name: string;
  color: string;
  icon: string | null;
  flex_bucket: "fixed" | "flex" | "non_monthly" | "goal";
  excluded_from_budget: boolean;
  // -1 means this category counts against the previous month's plan.
  budget_month_offset: number;
};

export type Tag = {
  id: string;
  name: string;
  color: string;
};

export type Transaction = {
  id: string;
  account_id: string;
  category_id: string | null;
  merchant_name: string | null;
  original_description: string;
  amount: string;
  posted_date: string;
  // Which month's plan this counts against, when that is not the month it
  // posted in because of a one-off manual override. Null for almost every row.
  budget_month: string | null;
  // The resolved plan month after the manual override, split inheritance, and
  // category-level offset have all been applied.
  effective_budget_month: string;
  pending: boolean;
  is_manual: boolean;
  excluded_from_budget: boolean;
  is_transfer: boolean;
  notes: string | null;
  reviewed: boolean;
  categorization_source: string | null;
  income_source_id: string | null;
  income_source_name: string | null;
  tags: Tag[];
  // A split parent is a container, not an amount. Never add it to a total
  // alongside its own lines — that is the same money counted twice.
  is_split: boolean;
  parent_transaction_id: string | null;
  splits: SplitLine[];
};

export type SplitLine = {
  id: string | null;
  category_id: string | null;
  amount: string;
  notes: string | null;
  excluded_from_budget: boolean;
  tags: Tag[];
};

export type BudgetLine = {
  id?: string;
  category_id: string;
  category_name?: string;
  category_group_id?: string;
  category_group_name?: string;
  planned_amount: string | number;
  rollover_enabled: boolean;
  rollover_amount?: string | number;
  non_monthly_target: string | number | null;
  non_monthly_due_date: string | null;
  is_temporary: boolean;
  known_cost: string | number | null;
  expected_date: string | null;
  notes: string | null;
};

export type Budget = {
  id: string;
  revision?: string;
  month: string;
  mode: "category" | "flex";
  expected_income: string | number;
  additional_income: string | number;
  additional_income_label: string | null;
  recurring_month_income?: string | number;
  one_time_income?: string | number;
  one_time_income_label?: string | null;
  baseline_month_expected_income?: string | number;
  actual_categorized_income?: string | number;
  adaptive_income_adjustment?: string | number;
  paycheck_overage?: string | number;
  other_categorized_income?: string | number;
  unmapped_recurring_income_floor?: string | number;
  matched_paycheck_income?: string | number;
  unmatched_categorized_income?: string | number;
  month_expected_income?: string | number;
  annualized_monthly_average?: string | number;
  saved_income_estimate?: string | number | null;
  month_expected_income_is_exact?: boolean;
  month_expected_income_source?:
    | "counted_paydays"
    | "saved_budget_estimate"
    | "annualized_estimate"
    | "counted_paydays_plus_actual_income"
    | "saved_budget_estimate_plus_actual_income"
    | "annualized_estimate_plus_actual_income"
    | string;
  flex_amount: string | number;
  // null lets the pay dates decide how many cheques this month holds; true
  // and false override that for this month alone.
  extra_paycheque: boolean | null;
  lines: BudgetLine[];
};
