"""Synthetic-only coverage for the offline, read-only reconnect preview."""

from copy import deepcopy
from decimal import Decimal as D
import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import sys

import pytest

_spec = importlib.util.spec_from_file_location(
    "reconnect_preview", Path(__file__).resolve().parents[2] / "scripts/preview_reconnected_account.py",
)
preview = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(preview)


def transaction(identifier, account="old", **values):
    return {"id": identifier, "account_id": account, "posted_date": "2026-09-02",
        "amount": "-100.00", "merchant_name": "Synthetic Shop #123", "original_description": "Synthetic Shop",
        "category_id": "food", "budget_month": None, "pending": False, "reviewed": True,
        "notes": None, "tags": [], "is_split": False, "splits": [], "is_transfer": False,
        "excluded_from_budget": False, "income_source_id": None, **values}


def snapshot(old=None, new=None):
    return {"captured_at": "2026-10-29T18:00:00+00:00", "old_account_id": "old", "new_account_id": "new",
        "accounts": [{"id": "old", "kind": "liability", "type": "credit", "is_hidden": True},
                     {"id": "new", "kind": "liability", "type": "credit", "is_hidden": False}],
        "categories": [{"id": "food", "group_is_income": False},
                       {"id": "housing", "group_is_income": False, "budget_month_offset": -1},
                       {"id": "income", "group_is_income": True}],
        "old_transactions": old if old is not None else [transaction("a")],
        "new_transactions": new if new is not None else [transaction("b", "new", reviewed=False)]}


def test_unique_pair_preserves_review_decision_and_lists_both_copies_without_mutation():
    source = snapshot()
    before = deepcopy(source)
    result = preview.build_preview(source)
    assert result["summary"] == {"matched_pairs": 1, "category_conflicts": 0, "old_reviewed_new_unreviewed": 1}
    assert result["pairs"][0]["recommended_record"] == "old"
    assert next(item for item in result["pairs"][0]["decisions"] if item["field"] == "reviewed")["proposed_owner"] == "old"
    unavailable = next(item for item in result["pairs"][0]["decisions"] if item["field"] == "amount_overridden")
    assert unavailable["available_on_both"] is False
    assert unavailable["proposed_owner"] == "unavailable"
    assert source == before
    assert 'a' in preview.render_markdown(result) and 'b' in preview.render_markdown(result)


def test_ambiguous_rows_are_not_paired_and_unmatched_rows_are_all_listed():
    result = preview.build_preview(snapshot(
        [transaction("a"), transaction("a2"), transaction("unique", merchant_name="Other", original_description="Other")],
        [transaction("b", "new"), transaction("alone", "new", amount="-777")],
    ))
    assert result["pairs"] == []
    assert set(result["ambiguous"]["old"]) == {"a", "a2"}
    assert result["ambiguous"]["new"]["b"] == ["a", "a2"]
    assert len(result["unmatched"]["old"]) == 3
    assert len(result["unmatched"]["new"]) == 2


@pytest.mark.parametrize("gap,expected", [(3, 1), (4, 0)])
def test_pending_to_posted_match_requires_unique_amount_merchant_within_three_days(gap, expected):
    old = transaction("a", posted_date="2026-09-01", pending=True, merchant_name=None)
    new = transaction("b", "new", posted_date=f"2026-09-{1+gap:02}", merchant_name=None)
    result = preview.build_preview(snapshot([old], [new]))
    assert len(result["pairs"]) == expected
    if expected:
        assert result["pairs"][0]["match_basis"] == "pending_to_posted_within_3_days"


def test_category_notes_tags_transfer_and_income_mapping_conflicts_require_explicit_choice():
    old = transaction("a", notes="Keep this", tags=[{"id": "tag1", "name": "Original"}], income_source_id="pay1")
    new = transaction("b", "new", category_id="housing", reviewed=False, is_transfer=True)
    result = preview.build_preview(snapshot([old], [new]))
    assert result["summary"]["category_conflicts"] == 1
    conflicts = {item["field"] for item in result["pairs"][0]["decisions"] if item["conflict"]}
    assert conflicts == {"category_id", "notes", "tags", "is_transfer", "income_source_id"}
    assert "CONFLICT" in preview.render_markdown(result)


def test_hidden_card_history_still_counts_in_budget_but_not_twice_in_card_panel():
    result = preview.build_preview(snapshot())
    month = result["months"]["2026-09-01"]
    assert month["budget_spending"] == {"old": D("100"), "new": D("100"), "potential_duplicate": D("100")}
    assert month["card_history_debits"] == {"old": D("0"), "new": D("100"), "potential_duplicate": D("0")}
    assert month["completed_income"]["potential_duplicate"] == 0


def test_split_parent_not_counted_twice_and_parent_budget_assignment_is_inherited():
    lines = [{"id": "l1", "amount": "-40", "category_id": "food", "tags": [], "excluded_from_budget": False},
             {"id": "l2", "amount": "-60", "category_id": "housing", "tags": [], "excluded_from_budget": False}]
    old = transaction("a", is_split=True, category_id=None, splits=lines, budget_month="2026-07-01")
    new = transaction("b", "new", is_split=True, category_id=None,
                      splits=[{**line, "id": "new"+line["id"]} for line in lines], budget_month="2026-07-01")
    result = preview.build_preview(snapshot([old], [new]))
    assert result["months"]["2026-07-01"]["budget_spending"]["potential_duplicate"] == D("100")
    assert not next(item for item in result["pairs"][0]["decisions"] if item["field"] == "splits")["conflict"]


def test_full_split_lines_override_nested_dto_and_are_counted_once_with_manual_month():
    old = transaction("a", is_split=True, category_id=None,
        splits=[{"id": "l1", "amount": "-40", "category_id": "food"},
                {"id": "l2", "amount": "-60", "category_id": "food"}])
    children = [transaction("l1", amount="-40", parent_transaction_id="a", budget_month="2026-07-01"),
                transaction("l2", amount="-60", parent_transaction_id="a", is_transfer=True)]
    source = snapshot([old, *children], [transaction("b", "new")])
    result = preview.build_preview(source)
    assert len(result["pairs"]) == 1
    assert result["unmatched"]["old"] == []
    assert result["months"]["2026-07-01"]["budget_spending"]["old"] == D("40")
    assert result["months"]["2026-09-01"]["budget_spending"]["old"] == D("0")
    assert result["pairs"][0]["old"]["splits"][0]["budget_month"] == "2026-07-01"
    assert result["warnings"] == []


def test_pending_transition_cannot_resolve_an_ambiguous_same_date_group():
    result = preview.build_preview(snapshot(
        [transaction("a", pending=True), transaction("a2", pending=False)],
        [transaction("b", "new", pending=False)],
    ))
    assert result["pairs"] == []
    assert set(result["ambiguous"]["old"]) == {"a", "a2"}


def test_changed_enriched_merchant_can_match_stable_original_descriptor():
    old = transaction("a", merchant_name="Older enriched name", original_description="SYNTHETIC BANK DESCRIPTOR #123")
    new = transaction("b", "new", merchant_name="New enriched business", original_description="Synthetic Bank Descriptor #456")
    result = preview.build_preview(snapshot([old], [new]))
    assert len(result["pairs"]) == 1
    assert result["unmatched"] == {"old": [], "new": []}


def test_descriptor_fallback_does_not_choose_between_multiple_possible_matches():
    old = [transaction("a", merchant_name="Old enriched name", original_description="Stable descriptor"),
           transaction("a2", merchant_name="Other enriched name", original_description="Stable descriptor")]
    new = [transaction("b", "new", merchant_name="New enriched name", original_description="Stable descriptor")]
    result = preview.build_preview(snapshot(old, new))
    assert result["pairs"] == []
    assert set(result["ambiguous"]["old"]) == {"a", "a2"}


def test_category_offset_and_explicit_month_follow_current_budget_rules():
    old = transaction("a", category_id="housing", pending=True)
    new = transaction("b", "new", category_id="housing", pending=True)
    result = preview.build_preview(snapshot([old], [new]))
    assert result["months"]["2026-08-01"]["budget_spending"]["potential_duplicate"] == D("100")
    assert "2026-09-01" not in result["months"]


def test_income_excludes_liability_credits_transfers_and_spending_category_refunds():
    old = [transaction("card", amount="100", category_id="income"),
           transaction("transfer", amount="200", category_id="income", is_transfer=True),
           transaction("refund", amount="300", category_id="food"),
           transaction("pending", amount="400", category_id="income", pending=True)]
    source = snapshot(old, [{**row, "id": "new-"+row["id"], "account_id": "new"} for row in old])
    source["accounts"][1]["kind"] = "asset"
    result = preview.build_preview(source)
    month = result["months"]["2026-09-01"]
    assert month["completed_income"] == {"old": D("0"), "new": D("100"), "potential_duplicate": D("0")}
    assert month["posted_income"]["new"] == D("500")


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "1.001"])
def test_invalid_money_rejected(bad):
    with pytest.raises(ValueError):
        preview.build_preview(snapshot([transaction("a", amount=bad)]))


def test_foreign_account_and_missing_category_metadata_rejected():
    for row in (transaction("a", account="foreign"), transaction("a", category_id="unknown")):
        with pytest.raises(ValueError):
            preview.build_preview(snapshot([row]))


def test_markdown_escapes_untrusted_notes():
    result = preview.build_preview(snapshot([transaction("a", notes="<script>x</script>|`oops`")]))
    rendered = preview.render_markdown(result)
    assert "<script>" not in rendered
    assert "&lt;script&gt;" in rendered


def test_account_visibility_and_required_flags_must_be_known():
    source = snapshot()
    del source["accounts"][0]["is_hidden"]
    with pytest.raises(ValueError, match="is_hidden evidence"):
        preview.build_preview(source)
    source = snapshot()
    del source["old_transactions"][0]["is_transfer"]
    with pytest.raises(ValueError, match="explicit boolean"):
        preview.build_preview(source)


def test_cli_writes_private_files_and_refuses_overwrite(tmp_path):
    source = tmp_path / "synthetic.json"
    source.write_text(json.dumps(snapshot()))
    prefix = tmp_path / "preview"
    command = [sys.executable, str(_spec.origin), str(source), "--output-prefix", str(prefix)]
    subprocess.run(command, check=True, capture_output=True)
    for suffix in (".md", ".json"):
        assert stat.S_IMODE(prefix.with_suffix(suffix).stat().st_mode) == 0o600
    assert json.loads(prefix.with_suffix(".json").read_text())["read_only"] is True
    assert subprocess.run(command, capture_output=True).returncode != 0
