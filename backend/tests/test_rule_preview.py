"""Rule previews bound total CPU work and leave the async API responsive."""

import asyncio
import threading
import time
import uuid
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from app.api import rules
from app.models import RuleMatchType
from app.schemas import RulePreviewRequest
from app.services import categorizer


def transaction(merchant, amount="-10", category_id=None):
    return SimpleNamespace(
        merchant_name=merchant,
        original_description=merchant,
        amount=Decimal(amount),
        posted_date=date(2026, 8, 29),
        category_id=category_id,
    )


async def preview(pattern, rows, *, match_type=RuleMatchType.regex, **bounds):
    db = SimpleNamespace(
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: rows))
    )
    return await rules.preview_rule(
        RulePreviewRequest(
            match_type=match_type, merchant_pattern=pattern, **bounds
        ),
        SimpleNamespace(household_id=uuid.uuid4()),
        db,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pattern", [r"^(a|aa)+$", r"^(a|aaa)+$"])
async def test_pathological_preview_returns_a_visible_error_without_scanning_every_row(pattern):
    # Letters survive merchant normalization, unlike punctuation-only tails.
    # The real regex engine must reject the expensive match, not quietly report
    # that the rule matches zero transactions after N independent timeouts.
    started = time.monotonic()
    with pytest.raises(HTTPException) as failure:
        await preview(pattern, [transaction("a" * 240 + "b")] * 60)
    assert failure.value.status_code == 422
    assert "too long" in failure.value.detail.lower()
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_preview_has_one_total_budget_even_when_individual_matches_finish(monkeypatch):
    match = rules.rule_matches
    attempted = []

    def slow_match(*args, **kwargs):
        # Model successful but nontrivial matches; no individual regex timeout
        # occurs, so a per-search timeout alone cannot protect this request.
        time.sleep(0.01)
        attempted.append(1)
        return match(*args, **kwargs)

    monkeypatch.setattr(rules, "rule_matches", slow_match)
    started = time.monotonic()
    with pytest.raises(HTTPException) as failure:
        await preview("no match", [transaction("Synthetic Market")] * 60)
    assert failure.value.status_code == 422
    assert "too long" in failure.value.detail.lower()
    assert len(attempted) < 60
    assert time.monotonic() - started < 1.0


@pytest.mark.asyncio
async def test_other_async_work_progresses_while_a_preview_is_matching(monkeypatch):
    matching = threading.Event()
    peer_ran = threading.Event()
    observed_peer = []
    match = rules.rule_matches

    def wait_for_other_request(*args, **kwargs):
        matching.set()
        observed_peer.append(peer_ran.wait(timeout=0.2))
        return match(*args, **kwargs)

    async def other_request():
        while not matching.is_set():
            await asyncio.sleep(0)
        peer_ran.set()

    monkeypatch.setattr(rules, "rule_matches", wait_for_other_request)
    response, _ = await asyncio.gather(
        preview("synthetic", [transaction("Synthetic Market")]), other_request()
    )
    assert observed_peer == [True], "a preview must not block the API event loop"
    assert response.matched == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("match_type", "pattern"),
    [
        (RuleMatchType.contains, "chipotle"),
        (RuleMatchType.exact, "Chipotle Online"),
        (RuleMatchType.regex, r"^chipotle\s+online$"),
    ],
)
async def test_ordinary_previews_keep_matching_amount_bounds_and_samples(match_type, pattern):
    rows = [
        transaction("CHIPOTLE #1234 ONLINE"),
        transaction("CHIPOTLE ONLINE", "-20", uuid.uuid4()),
        transaction("CHIPOTLE ONLINE", "-70"),
        transaction("Whole Foods", "-10"),
    ]
    response = await preview(
        pattern, rows, match_type=match_type,
        min_amount=Decimal("5"), max_amount=Decimal("50"),
    )
    assert response.scanned == 4
    assert response.matched == 2
    assert response.uncategorized_matched == 1
    assert [sample.merchant for sample in response.samples] == [
        "CHIPOTLE #1234 ONLINE", "CHIPOTLE ONLINE"
    ]


@pytest.mark.asyncio
async def test_invalid_regex_is_an_error_even_when_the_household_has_no_transactions():
    with pytest.raises(HTTPException) as failure:
        await preview("(unclosed", [])
    assert failure.value.status_code == 422
    assert "Invalid regular expression" in failure.value.detail


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?:a{1000}){1000}",
        r"(?:ab){1000000}",
        r"store\s+[0-9]{2}",
        r"(?R)",
        r"(store)\1",
        r"(?i)store",
        r"store{e<=3}",
        r"\p{L}+",
        r"(?V1)[a-z--[aeiou]]+",
        "(" * 9 + "store" + ")" * 9,
    ],
)
def test_unsupported_regex_is_rejected_before_any_compilation_or_matching(monkeypatch, pattern):
    # Do not compile stress patterns in a test process. The regression is the
    # boundary: validation must reject them before entering the regex library.
    compile_pattern = Mock(side_effect=AssertionError("unsupported pattern reached compiler"))
    search_pattern = Mock(side_effect=AssertionError("unsupported pattern reached search"))
    monkeypatch.setattr(categorizer.regex, "compile", compile_pattern)
    monkeypatch.setattr(categorizer.regex, "search", search_pattern)
    with pytest.raises(HTTPException) as failure:
        rules._validate_pattern(RuleMatchType.regex, pattern)
    assert failure.value.status_code == 422
    assert "unsupported" in failure.value.detail.lower()
    with pytest.raises(ValueError, match="(?i)unsupported"):
        categorizer.rule_matches(
            categorizer.Rule(uuid.uuid4(), RuleMatchType.regex, pattern),
            "synthetic merchant", Decimal("-10"),
        )
    compile_pattern.assert_not_called()
    search_pattern.assert_not_called()


@pytest.mark.parametrize(
    ("pattern", "merchant"),
    [
        (r"^costco.*", "costco wholesale"),
        (r"^(costco|target)\s+\w+$", "target online"),
        (r"^(?:whole\s+foods|trader\s+joe).*", "whole foods market"),
        (r"\bchipotle\b.*", "chipotle online"),
        (r"^[a-z]+ [a-z]+\s*$", "synthetic merchant"),
        (r"^merchant [0-9]+$", "merchant 12"),
        (r"^item \{ref\}$", "item {ref}"),
        (r"^item [{}]$", "item {"),
    ],
)
def test_supported_merchant_regex_constructs_still_match(pattern, merchant):
    rules._validate_pattern(RuleMatchType.regex, pattern)
    assert categorizer.rule_matches(
        categorizer.Rule(uuid.uuid4(), RuleMatchType.regex, pattern), merchant, Decimal("-10")
    )


def test_non_regex_rules_do_not_interpret_counted_or_extended_syntax(monkeypatch):
    compile_pattern = Mock(side_effect=AssertionError("literal rule reached compiler"))
    monkeypatch.setattr(categorizer.regex, "compile", compile_pattern)
    for match_type in (RuleMatchType.contains, RuleMatchType.exact):
        rules._validate_pattern(match_type, r"item {1000000} (?R)")
    compile_pattern.assert_not_called()
