#!/usr/bin/env python3
"""Preview one reconnected account pair from an already captured JSON snapshot.

No API, database, credential handling or repair command is present. Run with
``python scripts/preview_reconnected_account.py snapshot.json --output-prefix preview``.
Input keys: captured_at, old_account_id, new_account_id, accounts, categories,
old_transactions, new_transactions; optional as_of_date and card_obligations.
Include hidden accounts in accounts and category group_is_income flags. Full
split-line DTOs may accompany parents; those take precedence over nested lines.
"""

import argparse
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
import html
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.services.merchants import merchant_identities, normalize_merchant  # noqa: E402


DECISIONS = (
    "reviewed", "category_id", "budget_month", "notes", "tags", "is_split", "splits",
    "is_transfer", "excluded_from_budget", "income_source_id", "paid_by_user_id",
    "amount_overridden", "categorization_source",
)
METRICS = ("budget_spending", "completed_income", "posted_income",
           "card_history_debits", "card_history_credits")
ZERO = Decimal("0.00")


def money(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount != amount.quantize(Decimal("0.01")):
        raise ValueError("Amounts must be finite decimal values with at most two places")
    return amount


def merchant(row):
    return normalize_merchant(row.get("normalized_merchant") or row.get("merchant_name")
                              or row.get("original_description") or "")


def decision_value(field, value):
    if field == "tags":
        return sorted(str(tag.get("id", tag)) if isinstance(tag, dict) else str(tag) for tag in value or [])
    if field == "splits":
        lines = [{key: decision_value(key, child.get(key)) for key in (
            "category_id", "amount", "notes", "excluded_from_budget", "tags", "budget_month",
            "reviewed", "is_transfer", "income_source_id", "paid_by_user_id",
            "amount_overridden", "categorization_source",
        )} for child in value or []]
        return sorted(lines, key=lambda line: json.dumps(line, sort_keys=True, default=str))
    if field == "amount":
        return str(money(value))
    if field == "budget_month" and value:
        return date.fromisoformat(value).replace(day=1).isoformat()
    return value


def effective_month(row, categories, parent=None):
    assigned = row.get("budget_month") or (parent or {}).get("budget_month")
    if assigned:
        return date.fromisoformat(assigned).replace(day=1).isoformat()
    # API-resolved months already include parent inheritance and category offsets.
    if row.get("effective_budget_month"):
        return date.fromisoformat(row["effective_budget_month"]).replace(day=1).isoformat()
    posted = date.fromisoformat(row["posted_date"])
    offset = int(categories.get(row.get("category_id"), {}).get("budget_month_offset", 0))
    index = posted.year * 12 + posted.month - 1 + offset
    return date(index // 12, index % 12 + 1, 1).isoformat()


def countable_rows(row):
    if not row.get("is_split", False):
        return [row]
    return [{**row, "effective_budget_month": None, "budget_month": None,
             **line, "is_split": False, "parent_transaction_id": row["id"]}
            for line in row.get("splits", [])]


def contributions(row, account, categories, as_of):
    result = defaultdict(lambda: defaultdict(lambda: ZERO))
    for line in countable_rows(row):
        amount = money(line["amount"])
        category = categories.get(line.get("category_id"), {})
        eligible = not line.get("excluded_from_budget", False) and not line.get("is_transfer", False)
        posted_month = date.fromisoformat(line["posted_date"]).replace(day=1).isoformat()
        if eligible and amount < 0 and not category.get("group_is_income", False) and not category.get("excluded_from_budget", False):
            result[effective_month(line, categories, row)]["budget_spending"] += -amount
        income = (eligible and amount > 0 and account["kind"] != "liability"
                  and (not line.get("category_id") or category["group_is_income"])
                  and not category.get("excluded_from_budget", False))
        if income:
            result[posted_month]["posted_income"] += amount
            if not line.get("pending", False):
                result[posted_month]["completed_income"] += amount
        if (account["kind"] == "liability" and account.get("type") == "credit"
                and account.get("is_hidden") is False and not line.get("pending", False)
                and date.fromisoformat(line["posted_date"]) <= as_of):
            metric = "card_history_debits" if amount < 0 else "card_history_credits"
            result[posted_month][metric] += abs(amount)
    return {month: dict(values) for month, values in result.items()}


def build_preview(snapshot):
    captured = datetime.fromisoformat(snapshot["captured_at"].replace("Z", "+00:00"))
    if captured.tzinfo is None:
        raise ValueError("captured_at must include a time zone")
    as_of = date.fromisoformat(snapshot.get("as_of_date", captured.date().isoformat()))
    accounts = {row["id"]: row for row in snapshot["accounts"]}
    categories = {row["id"]: row for row in snapshot["categories"]}
    all_sides = {"old": snapshot["old_transactions"], "new": snapshot["new_transactions"]}
    sides = {}
    account_ids = {side: snapshot[f"{side}_account_id"] for side in all_sides}
    if account_ids["old"] == account_ids["new"]:
        raise ValueError("Choose two different accounts")
    warnings = []
    for side, rows in all_sides.items():
        account = accounts[account_ids[side]]
        if account.get("kind") not in ("asset", "liability"):
            raise ValueError("Each account needs its asset/liability kind")
        if account.get("kind") == "liability" and account.get("type") == "credit" and not isinstance(account.get("is_hidden"), bool):
            raise ValueError("Credit accounts require explicit is_hidden evidence for card-panel eligibility")
        ids = set()
        by_id = {row["id"]: row for row in rows}
        children = defaultdict(list)
        for row in rows:
            if row.get("parent_transaction_id"):
                parent = by_id.get(row["parent_transaction_id"])
                if not parent or not parent.get("is_split"):
                    raise ValueError("Full split lines require their split parent in the same snapshot")
                children[row["parent_transaction_id"]].append(row)
        sides[side] = [{**row, "splits": children.get(row["id"], row.get("splits", []))}
                       for row in rows if not row.get("parent_transaction_id")]
        for row in rows:
            if row["id"] in ids or row["account_id"] != account_ids[side]:
                raise ValueError("Snapshot rows must be unique and belong to their selected account")
            ids.add(row["id"])
            money(row["amount"])
            date.fromisoformat(row["posted_date"])
            for field in ("pending", "reviewed", "is_split", "is_transfer", "excluded_from_budget"):
                if not isinstance(row.get(field), bool):
                    raise ValueError(f"Each transaction requires an explicit boolean {field}")
            lines = children.get(row["id"], row.get("splits", []))
            if row.get("is_split") and not lines:
                raise ValueError("Split parents require their lines")
            if row.get("is_split") and row["id"] not in children:
                warnings.append(f"{side} split {row['id']}: nested DTO lacks some line decision fields; capture full split lines for complete evidence")
            for line in countable_rows({**row, "splits": lines}):
                money(line["amount"])
                category_id = line.get("category_id")
                if category_id and (category_id not in categories or "group_is_income" not in categories[category_id]):
                    raise ValueError("Every referenced category needs metadata including group_is_income")
            if row.get("is_split") and sum((money(line["amount"]) for line in lines), ZERO) != money(row["amount"]):
                raise ValueError("Split lines must reconstruct their parent amount")

    unmatched = {side: {row["id"]: row for row in rows} for side, rows in sides.items()}
    identities = {side: {row["id"]: merchant_identities(row.get("normalized_merchant"),
        row.get("merchant_name"), row.get("original_description")) for row in rows} for side, rows in sides.items()}
    matched = []
    ambiguous = {"old": {}, "new": {}}
    exact_ambiguous = {"old": set(), "new": set()}
    for transition in (False, True):
        edges = {"old": defaultdict(list), "new": defaultdict(list)}
        for old in unmatched["old"].values():
            for new in unmatched["new"].values():
                if transition and (old["id"] in exact_ambiguous["old"] or new["id"] in exact_ambiguous["new"]):
                    continue
                if (not identities["old"][old["id"]].intersection(identities["new"][new["id"]])
                        or money(old["amount"]) != money(new["amount"])
                        or old.get("currency") != new.get("currency")):
                    continue
                gap = abs((date.fromisoformat(old["posted_date"]) - date.fromisoformat(new["posted_date"])).days)
                if (not transition and gap == 0) or (transition and gap <= 3 and bool(old.get("pending")) != bool(new.get("pending"))):
                    edges["old"][old["id"]].append(new["id"])
                    edges["new"][new["id"]].append(old["id"])
        for old_id, candidates in edges["old"].items():
            if len(candidates) != 1 or len(edges["new"][candidates[0]]) != 1:
                continue
            new_id = candidates[0]
            old, new = unmatched["old"].pop(old_id), unmatched["new"].pop(new_id)
            decisions = []
            for field in DECISIONS:
                available = field in old and field in new
                same = available and decision_value(field, old[field]) == decision_value(field, new[field])
                conflict = available and not same and field != "reviewed"
                owner = "choice required" if conflict else "both" if same else "unavailable"
                if field == "reviewed" and available:
                    owner = "old" if old[field] else "new" if new[field] else "neither reviewed"
                decisions.append({"field": field, "old": old.get(field), "new": new.get(field),
                                  "available_on_both": available, "conflict": conflict, "proposed_owner": owner})
            matched.append({"old": old, "new": new,
                "match_basis": "pending_to_posted_within_3_days" if transition else "same_posted_date_amount_merchant_or_original_descriptor",
                "matched_merchant_keys": sorted(identities["old"][old_id].intersection(identities["new"][new_id])),
                "recommended_record": "old" if old.get("reviewed") else "new" if new.get("reviewed") else "choice required",
                "decisions": decisions})
        for side in sides:
            for row_id, candidates in edges[side].items():
                if row_id in unmatched[side]:
                    ambiguous[side][row_id] = candidates
                    if not transition:
                        exact_ambiguous[side].add(row_id)

    months = defaultdict(lambda: {metric: {"old": ZERO, "new": ZERO, "potential_duplicate": ZERO} for metric in METRICS})
    counting = {}
    for side, rows in sides.items():
        for row in rows:
            values = contributions(row, accounts[account_ids[side]], categories, as_of)
            counting[(side, row["id"])] = values
    for pair in matched:
        pair["counting"] = {side: counting[(side, pair[side]["id"])] for side in sides}
        for month in set(pair["counting"]["old"]) | set(pair["counting"]["new"]):
            for metric in METRICS:
                old = pair["counting"]["old"].get(month, {}).get(metric, ZERO)
                new = pair["counting"]["new"].get(month, {}).get(metric, ZERO)
                months[month][metric]["old"] += old
                months[month][metric]["new"] += new
                months[month][metric]["potential_duplicate"] += min(old, new)
    category_conflicts = [{"old_id": pair["old"]["id"], "new_id": pair["new"]["id"],
        "posted_date": pair["old"]["posted_date"], "merchant": merchant(pair["old"]),
        **{side: {"id": pair[side].get("category_id"),
                  "name": categories.get(pair[side].get("category_id"), {}).get("name") or pair[side].get("category_id") or "Uncategorized"}
           for side in sides}}
        for pair in matched if any(item["field"] == "category_id" and item["conflict"] for item in pair["decisions"])]
    return {
        "captured_at": snapshot["captured_at"], "as_of_date": as_of.isoformat(),
        "read_only": True, "accounts": {side: accounts[account_ids[side]] for side in sides},
        "summary": {"matched_pairs": len(matched), "category_conflicts": len(category_conflicts),
            "old_reviewed_new_unreviewed": sum(bool(pair["old"].get("reviewed")) and not pair["new"].get("reviewed") for pair in matched)},
        "category_conflicts": category_conflicts,
        "pairs": sorted(matched, key=lambda pair: (pair["old"]["posted_date"], pair["old"]["id"])),
        "unmatched": {side: list(rows.values()) for side, rows in unmatched.items()},
        "unmatched_counting": {side: {row_id: counting[(side, row_id)] for row_id in rows}
                               for side, rows in unmatched.items()},
        "ambiguous": {side: {key: value for key, value in rows.items() if key in unmatched[side]} for side, rows in ambiguous.items()},
        "months": dict(sorted(months.items())), "warnings": warnings,
        "baseline_card_obligations": snapshot.get("card_obligations"),
        "limits": [
            "Preview only: no repair is applied and potential duplicate amounts are not a proposed budget correction.",
            "Monthly totals cover matched pairs only. Potential duplicate is overlapping eligibility in the same month; different attribution months remain visible in each copy's contributions, not silently netted.",
            "Budget Spent follows effective month and includes pending rows, matching current budgets/reports. Hidden history still counts.",
            "Income uses posted month. Completed income excludes pending; posted cash-flow income includes pending. These are actual receipts, not adaptive expected income.",
            "Card history includes completed countable rows only on visible credit accounts through as_of_date; excluded/transfer rows still affect card balance.",
            "A hidden old card contributes zero to the current card panel, even when its duplicate expenses count in budget Spent.",
            "Raw card-history amounts are not statement/unfunded totals. Counterfactual card totals after repair require chosen account balances, statement settings and conflict decisions; not computed here.",
            "Conflicts, hidden-account policy and whether to apply a reversible backed-up repair each require an operator decision.",
            "API-only snapshots cannot expose every stored field (including amount_overridden, paid_by_user_id or currency in some DTOs). Unavailable fields are unknown, not cleared; inspect them before any repair and preserve the retained original identity.",
        ],
    }


def cell(value):
    return html.escape(json.dumps(value, ensure_ascii=False, default=str)).replace("|", "&#124;").replace("`", "&#96;")


def render_markdown(preview):
    lines = ["# Reconnected account recovery preview", "", f"Captured: {preview['captured_at']}", "",
             "**Read only. No household changes have been made.**", "", f"Summary: {cell(preview['summary'])}", ""]
    for message in preview["warnings"] + preview["limits"]:
        lines.append(f"- {message}")
    lines += ["", "## Current counting of matched bank records by month", "", "Month | Metric | Old copy | New copy | Same-month overlap", "--- | --- | ---: | ---: | ---:"]
    for month, metrics in preview["months"].items():
        for metric, amounts in metrics.items():
            lines.append(f"{month} | {metric} | {amounts['old']} | {amounts['new']} | {amounts['potential_duplicate']}")
    lines += ["", "## Category conflicts — operator must choose", "",
              "Old ID / New ID | Posted | Merchant | Old category | New category", "--- | --- | --- | --- | ---"]
    for conflict in preview["category_conflicts"]:
        lines.append(f"{cell(conflict['old_id'])} / {cell(conflict['new_id'])} | {conflict['posted_date']} | {cell(conflict['merchant'])} | {cell(conflict['old'])} | {cell(conflict['new'])}")
    if not preview["category_conflicts"]:
        lines.append("None | | | |")
    for number, pair in enumerate(preview["pairs"], 1):
        lines += ["", f"## Pair {number}: {cell(pair['old']['id'])} / {cell(pair['new']['id'])}", "",
                  f"Match: {pair['match_basis']}; shared identities: {cell(pair['matched_merchant_keys'])}. Preferred reviewed record: {pair['recommended_record']}.", "",
                  "Field | Old | New | Decision", "--- | --- | --- | ---"]
        for field in ("id", "account_id", "posted_date", "amount", "currency", "merchant_name", "original_description", "pending", "effective_budget_month"):
            available = field in pair["old"] and field in pair["new"]
            lines.append(f"{field} | {cell(pair['old'].get(field))} | {cell(pair['new'].get(field))} | {'evidence' if available else 'unavailable on one or both copies'}")
        for item in pair["decisions"]:
            label = "**CONFLICT — choose**" if item["conflict"] else item["proposed_owner"]
            lines.append(f"{item['field']} | {cell(item['old'])} | {cell(item['new'])} | {label}")
        lines += ["", f"Current contributions: {cell(pair['counting'])}"]
    for side in ("old", "new"):
        lines += ["", f"## Unmatched or ambiguous {side} rows", ""]
        for row in preview["unmatched"][side]:
            lines.append(f"- {cell(row)}; candidates: {cell(preview['ambiguous'][side].get(row['id'], []))}")
            lines.append(f"  Current contributions: {cell(preview['unmatched_counting'][side][row['id']])}")
        if not preview["unmatched"][side]:
            lines.append("None.")
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--output-prefix", type=Path, required=True)
    args = parser.parse_args()
    snapshot = json.loads(args.snapshot.read_text(), parse_float=Decimal)
    preview = build_preview(snapshot)
    outputs = {args.output_prefix.with_suffix(".json"): json.dumps(preview, indent=2, default=str) + "\n",
               args.output_prefix.with_suffix(".md"): render_markdown(preview)}
    if any(path.exists() for path in outputs):
        parser.error("Output files already exist; choose a fresh prefix")
    for path, value in outputs.items():
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(value)
    print(f"Read-only preview: {len(preview['pairs'])} pairs; {preview['summary']['category_conflicts']} category conflicts")


if __name__ == "__main__":
    main()
