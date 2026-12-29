import asyncio
import uuid
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache

import regex
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Account,
    AccountKind,
    CategorizationRule,
    Category,
    CategoryGroup,
    RuleMatchType,
    Transaction,
)
from app.services import memory, provider_categories
from app.services.splits import countable
from app.services.merchants import normalize_merchant

__all__ = [
    "Rule",
    "RulePatternError",
    "SavedRulePatternError",
    "categorize_uncategorized",
    "categorization_scope",
    "choose_category",
    "compile_rule_regex",
    "keyword_category",
    "match_rules",
    "load_categorization_rules",
    "normalize_merchant",
    "rule_matches",
    "rule_names",
]


@dataclass(frozen=True)
class Rule:
    category_id: uuid.UUID
    match_type: RuleMatchType
    pattern: str
    min_amount: Decimal | None = None
    max_amount: Decimal | None = None


KEYWORD_CATEGORIES = {
    "grocer": ("costco", "kroger", "safeway", "whole foods", "trader joe"),
    "transport": ("shell", "chevron", "exxon", "uber", "lyft"),
    "utilities": ("electric", "water", "internet", "utility"),
    "subscription": ("netflix", "spotify", "apple.com/bill", "hulu"),
    "income": ("payroll", "salary", "direct deposit", "interest"),
}


class RulePatternError(ValueError):
    """A rule's regex is invalid or outside the resource-bounded subset."""


class SavedRulePatternError(RulePatternError):
    def __init__(self, rule_id: uuid.UUID, name: str, reason: str):
        self.rule_id = rule_id
        self.code = f"RULE_PATTERN_UNSUPPORTED:{rule_id}"
        super().__init__(
            f'Rule "{name}" ({rule_id}) cannot run. {reason} '
            "Edit or disable this rule before running categorization."
        )


def _check_regex_subset(pattern: str) -> None:
    """Linear, pre-compiler validation; never ask regex to parse rejected input.

    A search timeout does not cover compilation. Counted/nested repetitions can
    allocate enormous compiled programs from tiny strings. We support a small
    regular merchant language: ASCII literals (the matcher normalizes to ASCII),
    anchors, classes, alternation, ordinary/noncapturing groups, and *, +, ?.
    No counted repetition, recursion, references, fuzzy matching, properties,
    inline flags, or nested sets enter the compiler. Length and grouping depth
    also bound parser work; matching retains its separate timeout.
    """
    if not pattern or len(pattern) > 255:
        raise RulePatternError("Unsupported regex: use between 1 and 255 characters.")
    if any(not " " <= char <= "~" for char in pattern):
        raise RulePatternError("Unsupported regex: use printable ASCII for normalized merchant names.")

    def escaped(index: int) -> int:
        if index + 1 == len(pattern):
            raise RulePatternError("Invalid regular expression: trailing escape.")
        char = pattern[index + 1]
        if char.isalnum() and char not in "dDsSwWbBAZtnrfva":
            raise RulePatternError("Unsupported regex escape: use simple classes or escaped punctuation.")
        return index + 2

    index, depth = 0, 0
    while index < len(pattern):
        char = pattern[index]
        if char == "\\":
            index = escaped(index)
            continue
        if char == "[":
            index += 1
            if index < len(pattern) and pattern[index] == "^":
                index += 1
            if index < len(pattern) and pattern[index] == "]":
                index += 1  # a literal ] at the start of a class
            while index < len(pattern) and pattern[index] != "]":
                if pattern[index] == "[":
                    raise RulePatternError("Unsupported regex: nested or extended character classes.")
                if pattern[index] == "\\":
                    index = escaped(index)
                else:
                    index += 1
            if index == len(pattern):
                raise RulePatternError("Invalid regular expression: unclosed character class.")
        elif char in "{}":
            raise RulePatternError(
                "Unsupported regex: counted or fuzzy repetitions are not allowed. "
                "Use *, +, ? or repeat a short literal instead. Escape literal braces."
            )
        elif char == "(":
            depth += 1
            if depth > 8:
                raise RulePatternError("Unsupported regex: at most eight nested groups are allowed.")
            if pattern.startswith("(?:", index):
                index += 3
                continue
            if index + 1 < len(pattern) and pattern[index + 1] in "?*":
                raise RulePatternError("Unsupported regex: use ordinary or (?:...) groups only.")
        elif char == ")":
            depth -= 1
            if depth < 0:
                raise RulePatternError("Invalid regular expression: unmatched closing group.")
        index += 1
    if depth:
        raise RulePatternError("Invalid regular expression: unclosed group.")


@lru_cache(maxsize=256)
def compile_rule_regex(pattern: str):
    _check_regex_subset(pattern)
    try:
        return regex.compile(pattern, flags=regex.IGNORECASE | regex.ASCII)
    except regex.error as exc:
        raise RulePatternError(f"Invalid regular expression: {exc}") from exc


def _prepare_rules(rows: list[CategorizationRule]) -> list[Rule]:
    rules = []
    for item in rows:
        if item.match_type == RuleMatchType.regex:
            try:
                compile_rule_regex(item.merchant_pattern)
            except RulePatternError as exc:
                raise SavedRulePatternError(item.id, item.name, str(exc)) from exc
        rules.append(Rule(
            category_id=item.category_id, match_type=item.match_type,
            pattern=item.merchant_pattern, min_amount=item.min_amount, max_amount=item.max_amount,
        ))
    return rules


async def load_categorization_rules(db: AsyncSession, household_id: uuid.UUID) -> list[Rule]:
    rows = (await db.scalars(
        select(CategorizationRule)
        .where(
            CategorizationRule.household_id == household_id,
            CategorizationRule.is_active.is_(True),
        )
        .order_by(CategorizationRule.priority.asc(), CategorizationRule.id)
    )).all()
    # Validate the complete active ruleset before selecting or writing any
    # transactions. An invalid later rule must not silently leave a partial set.
    return await asyncio.to_thread(_prepare_rules, rows)


def rule_matches(
    rule: Rule,
    merchant: str,
    amount: Decimal,
    *,
    regex_timeout: float = 0.02,
    raise_on_timeout: bool = False,
) -> bool:
    compiled = compile_rule_regex(rule.pattern) if rule.match_type == RuleMatchType.regex else None
    if rule.min_amount is not None and abs(amount) < rule.min_amount:
        return False
    if rule.max_amount is not None and abs(amount) > rule.max_amount:
        return False
    if rule.match_type == RuleMatchType.exact:
        return merchant == normalize_merchant(rule.pattern)
    if rule.match_type == RuleMatchType.regex:
        try:
            return bool(
                compiled.search(
                    merchant[:512],
                    timeout=regex_timeout,
                    concurrent=True,
                )
            )
        except TimeoutError:
            # Existing saved rules may be expensive: background categorization
            # can skip them. A preview must instead report that it could not
            # finish, not claim the rule matched nothing.
            if raise_on_timeout:
                raise
            return False
    return normalize_merchant(rule.pattern) in merchant


def rule_names(transaction) -> list[str]:
    """
    What a rule may match: the merchant name shown, and the bank's own wording
    when it differs. Plaid's merchant matching can misname a charge (U-Haul's
    "UHC RENTAL CENTER #100" arrived as United Healthcare), and a rule written against
    the bank statement must still find it.
    """
    names = [normalize_merchant(transaction.merchant_name or transaction.original_description or "")]
    bank = normalize_merchant(transaction.original_description or "")
    if bank and bank not in names:
        names.append(bank)
    return names


def match_rules(
    merchant: str | list[str], amount: Decimal, rules: list[Rule]
) -> uuid.UUID | None:
    """First matching household rule, in priority order, against any of the names."""
    for rule in rules:
        if rule.match_type == RuleMatchType.regex:
            compile_rule_regex(rule.pattern)
    names = [normalize_merchant(name) for name in ([merchant] if isinstance(merchant, str) else merchant)]
    for rule in rules:
        if any(rule_matches(rule, name, amount) for name in names):
            return rule.category_id
    return None


def keyword_category(
    merchant: str, category_name_map: dict[str, uuid.UUID]
) -> tuple[uuid.UUID | None, str | None]:
    """
    The last deterministic resort: a small table of unmistakable merchants.

    Deliberately narrow. It runs after Plaid's category and after anything this
    household has decided, so its only job is the handful of cases where the
    merchant string alone is conclusive.
    """
    normalized = normalize_merchant(merchant)
    for keyword, aliases in KEYWORD_CATEGORIES.items():
        if any(alias in normalized for alias in aliases):
            candidates = [
                (name, category_id)
                for name, category_id in category_name_map.items()
                if keyword in name
                or (keyword == "grocer" and "food" in name)
                or (keyword == "transport" and "gas" in name)
            ]
            if candidates:
                return candidates[0][1], "keyword_model"
    return None, None


def choose_category(
    merchant: str,
    amount: Decimal,
    rules: list[Rule],
    category_name_map: dict[str, uuid.UUID],
) -> tuple[uuid.UUID | None, str | None]:
    """Rules, then keywords — the two signals that need no database access."""
    category_id = match_rules(merchant, amount, rules)
    if category_id:
        return category_id, "household_rule"
    return keyword_category(merchant, category_name_map)


async def _income_category_ids(
    db: AsyncSession, household_id: uuid.UUID
) -> frozenset[uuid.UUID]:
    """Categories that live under an income group, for sign checks."""
    rows = (
        await db.scalars(
            select(Category.id)
            .join(CategoryGroup, CategoryGroup.id == Category.group_id)
            .where(
                Category.household_id == household_id,
                CategoryGroup.is_income.is_(True),
            )
        )
    ).all()
    return frozenset(rows)


# Explicit category choices remain protected even before approval. A reviewed
# suggestion is protected independently, without rewriting its provenance.
HUMAN_SOURCES = frozenset({"manual", "split"})


def categorization_scope(household_id: uuid.UUID, *, revisit_guesses: bool = False):
    """The shared job/count boundary: an approved guess is no longer a guess."""
    eligible = Transaction.category_id.is_(None)
    if revisit_guesses:
        eligible = or_(
            eligible,
            Transaction.categorization_source.is_(None),
            Transaction.categorization_source.not_in(HUMAN_SOURCES),
        )
    return and_(
        Transaction.household_id == household_id,
        Transaction.reviewed.is_(False),
        countable(),
        eligible,
    )


async def apply_automatic_categorization(
    db: AsyncSession,
    household_id: uuid.UUID,
    transaction: Transaction,
    category_id: uuid.UUID | None,
    source: str | None,
    *,
    normalized_merchant: str | None = None,
    mark_transfer: bool = False,
) -> bool:
    """Apply only to the unreviewed snapshot the automatic decision used.

    AI can await a model for minutes. Rechecking an ORM object from before that
    wait is not a recheck of the database, even across commit with our session
    settings. A conditional UPDATE makes a committed approval, rejection, or
    other manual edit win, including an edit racing the write itself.
    """
    values: dict = {}
    if category_id is not None:
        values.update(category_id=category_id, categorization_source=source)
    if normalized_merchant is not None:
        values["normalized_merchant"] = normalized_merchant
    if mark_transfer:
        values.update(is_transfer=True, excluded_from_budget=True)
    values = {
        field: value for field, value in values.items()
        if getattr(transaction, field) != value
    }
    if not values:
        return False
    applied = await db.scalar(
        update(Transaction)
        .where(
            Transaction.id == transaction.id,
            Transaction.household_id == household_id,
            Transaction.reviewed.is_(False),
            countable(),
            Transaction.updated_at == transaction.updated_at,
            Transaction.category_id.is_not_distinct_from(transaction.category_id),
            Transaction.categorization_source.is_not_distinct_from(transaction.categorization_source),
        )
        .values(**values)
        .returning(Transaction.id)
        .execution_options(synchronize_session=False)
    )
    if applied is None:
        return False
    # Memory must see the applied state, never a stale or rejected suggestion.
    await db.refresh(transaction)
    return True


async def categorize_uncategorized(
    db: AsyncSession,
    household_id: uuid.UUID,
    *,
    revisit_guesses: bool = False,
) -> int:
    """
    Deterministic categorization, cheapest and most trusted signal first:

        household rule  >  merchant memory  >  Plaid's category  >  keywords

    Nothing here calls a model. Whatever survives this pass is what the AI
    layer is later asked about, so the better this gets, the less there is to
    ask and the less there is to review.

    With `revisit_guesses`, rows that already carry a category are reconsidered
    as long as a *guess* put it there. This is what makes "always categorize
    Southwest like this" mean what it says: without it a new rule could only
    ever fill blanks, so every Southwest charge the AI or the keyword table had
    already labelled kept the wrong category and the rule looked broken. A
    category a person chose is still never overwritten.
    """
    rules = await load_categorization_rules(db, household_id)
    categories = (
        await db.scalars(
            select(Category).where(Category.household_id == household_id)
        )
    ).all()
    name_map = {category.name.lower(): category.id for category in categories}
    income_ids = await _income_category_ids(db, household_id)
    liability_accounts = set(
        (
            await db.scalars(
                select(Account.id).where(
                    Account.household_id == household_id,
                    Account.kind == AccountKind.liability,
                )
            )
        ).all()
    )
    remembered = await memory.load(db, household_id)
    transactions = (
        # A split parent is uncategorized on purpose — its lines hold the
        # categories — and `countable()` keeps it out of both modes.
        await db.scalars(select(Transaction).where(
            categorization_scope(household_id, revisit_guesses=revisit_guesses)
        ))
    ).all()

    changed = 0
    used_memories: set[str] = set()
    for transaction in transactions:
        label = transaction.merchant_name or transaction.original_description
        normalized = normalize_merchant(label)

        # Plaid can say outright that this is money moving between the
        # household's own accounts. Marking it keeps it out of cash flow and
        # budgets, where it would otherwise look like both income and spending.
        mark_transfer = provider_categories.is_account_transfer(transaction.provider_category)

        category_id = match_rules(rule_names(transaction), transaction.amount, rules)
        source = "household_rule" if category_id else None
        used_memory = None
        if category_id is None:
            key = memory.merchant_key(transaction)
            recalled = remembered.get(key)
            if recalled:
                category_id, decided_by = recalled
                # A remembered AI guess is still an AI guess. Labelling it as
                # such keeps it visibly unreviewed rather than laundering it
                # into something that looks settled.
                source = (
                    "ai" if decided_by == memory.AI_SOURCE else "merchant_memory"
                )
                used_memory = key
        if category_id is None and transaction.provider_category:
            category_id = provider_categories.resolve(
                transaction.provider_category,
                name_map,
                income_ids,
                is_inflow=transaction.amount > 0,
            )
            source = "provider_category" if category_id else None
        if category_id is None:
            category_id, source = keyword_category(label, name_map)

        # The sign has to agree with the category, whatever chose it.
        #
        # This guard existed only in the AI path, and the deterministic paths
        # went without it — so "INTERNET PAYMENT - THANK YOU", a +$350.00 card
        # payment, matched the word "internet" and was filed as Utilities. A
        # positive amount in a spending category subtracts from that budget
        # every month, silently.
        #
        # A rule a person wrote by hand is exempt: if they say these belong
        # there, that is their ledger and their decision.
        if category_id is not None and source != "household_rule":
            inflow = transaction.amount > 0
            if (category_id in income_ids) != inflow:
                category_id, source = None, None
            elif inflow and transaction.account_id in liability_accounts:
                # Money arriving on a credit card is a payment or a refund.
                # Nobody is paid a wage into a card, so an income category
                # there is always wrong — and it was the most visible symptom
                # of the whole transfer problem, because the row kept saying
                # "Income" long after the totals had been fixed.
                if category_id in income_ids:
                    category_id, source = None, None

        previous_category = transaction.category_id
        applied = await apply_automatic_categorization(
            db, household_id, transaction, category_id, source,
            normalized_merchant=normalized, mark_transfer=mark_transfer,
        )
        if applied:
            if category_id and category_id != previous_category:
                changed += 1
            if used_memory and category_id:
                used_memories.add(used_memory)
    await memory.record_hits(db, household_id, used_memories)
    await db.commit()
    return changed
