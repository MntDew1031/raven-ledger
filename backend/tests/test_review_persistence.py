"""Transaction decisions survive sync, restarts, and in-flight automation.

These tests exercise PostgreSQL, not an imitation of its upsert/locking rules.
Set RAVEN_TEST_DATABASE_URL to a disposable PostgreSQL server whose user can
create databases. Each test creates and removes its own random database; no
tables in the supplied database are changed. With no explicit test URL, this
module is skipped by the ordinary offline suite. It also runs without pytest:

    python -m unittest discover -s tests -p test_review_persistence.py -v

Plaid and model responses are synthetic and no provider network calls occur.
"""

import asyncio
import os
import unittest
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException, Request, Response
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import NullPool

from app.api import budgets as budgets_api
from app.api import obligations as obligations_api
from app.api import reports as reports_api
from app.api import rules as rules_api
from app.api import transactions as transactions_api
from app.models import (
    Account,
    AccountKind,
    AccountType,
    Budget,
    BudgetLine,
    BudgetMode,
    CategorizationRule,
    Category,
    CategoryGroup,
    Household,
    HouseholdMember,
    HouseholdRole,
    InstitutionConnection,
    IncomeSource,
    ObligationCadence,
    MerchantMemory,
    NetWorthAccountSnapshot,
    NetWorthSnapshot,
    PayCadence,
    PlannedObligation,
    RuleMatchType,
    Tag,
    Transaction,
    User,
)
from app.schemas import (
    BudgetForecastRequest,
    BulkReviewRequest,
    PlannedObligationCreate,
    PlannedObligationUpdate,
    RulePreviewRequest,
    RuleUpdate,
    SplitRequest,
    TransactionResponse,
    TransactionIncomeSourceUpdate,
    TransactionUpdate,
)
from app.services import ai, categorizer, plaid_service, transfers
from app.services.budget_forecast import build as build_budget_forecast
from app.services.budgets import _rollover_amount
from app.services.net_worth_change import build as build_net_worth_change
from app.services.net_worth import record_net_worth_snapshot


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def to_dict(self):
        return self.payload


class _Plaid:
    def __init__(self, pages):
        self.pages = list(pages)
        self.cursors = []

    def accounts_get(self, _request):
        return _Response({"accounts": []})

    def transactions_sync(self, request):
        self.cursors.append(request.to_dict().get("cursor"))
        return _Response(self.pages.pop(0))


def _page(*, added=(), modified=(), removed=(), cursor="after", more=False):
    return {
        "added": list(added),
        "modified": list(modified),
        "removed": [{"transaction_id": value} for value in removed],
        "next_cursor": cursor,
        "has_more": more,
    }


def _posted(identifier, *, pending_id=None, amount="10.00", account="account"):
    return {
        "account_id": account,
        "transaction_id": identifier,
        "pending_transaction_id": pending_id,
        "merchant_name": "Synthetic Market Posted",
        "name": "Synthetic Market Posted",
        "amount": Decimal(amount),
        "date": date(2026, 8, 29),
        "authorized_date": date(2026, 8, 26),
        "pending": False,
        "iso_currency_code": "USD",
    }


@unittest.skipUnless(
    os.environ.get("RAVEN_TEST_DATABASE_URL"),
    "requires an explicitly configured disposable PostgreSQL server",
)
class TestReviewPersistence(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_review_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(
            supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool
        )
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(
            supplied.set(database=self.database_name), poolclass=NullPool
        )
        self.addAsyncCleanup(self._remove_database)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            # Production bootstraps this SQL before running migrations. ORM
            # create_all alone omits SQL-side UUID defaults used by backfills.
            raw = await connection.get_raw_connection()
            schema = Path(__file__).resolve().parents[2] / "database" / "schema.sql"
            await raw.driver_connection.execute(schema.read_text())

        self.household_id, self.user_id = uuid.uuid4(), uuid.uuid4()
        self.connection_id, self.account_id = uuid.uuid4(), uuid.uuid4()
        self.category_id, self.other_category_id = uuid.uuid4(), uuid.uuid4()
        self.tag_id = uuid.uuid4()
        group_id = uuid.uuid4()
        async with self.sessions() as db:
            db.add_all([
                Household(id=self.household_id, name="Synthetic review household"),
                User(
                    id=self.user_id,
                    email="review@example.invalid",
                    display_name="Synthetic reviewer",
                    password_hash="unused-by-these-tests",
                ),
            ])
            await db.flush()
            db.add_all([
                HouseholdMember(
                    household_id=self.household_id,
                    user_id=self.user_id,
                    role=HouseholdRole.owner,
                ),
                InstitutionConnection(
                    id=self.connection_id,
                    household_id=self.household_id,
                    provider_item_id="synthetic-item",
                    encrypted_access_token="stubbed-before-use",
                    cursor="before",
                ),
                CategoryGroup(
                    id=group_id, household_id=self.household_id, name="Spending"
                ),
            ])
            await db.flush()
            db.add_all([
                Account(
                    id=self.account_id,
                    household_id=self.household_id,
                    connection_id=self.connection_id,
                    provider_account_id="account",
                    name="Synthetic checking",
                    type=AccountType.checking,
                    kind=AccountKind.asset,
                ),
                Category(
                    id=self.category_id,
                    household_id=self.household_id,
                    group_id=group_id,
                    name="Groceries",
                ),
                Category(
                    id=self.other_category_id,
                    household_id=self.household_id,
                    group_id=group_id,
                    name="Dining",
                ),
                Tag(id=self.tag_id, household_id=self.household_id, name="Keep me"),
            ])
            await db.commit()
        self.auth = SimpleNamespace(
            household_id=self.household_id,
            role="owner",
            user=SimpleNamespace(id=self.user_id),
        )
        self.request = Request({
            "type": "http", "method": "PATCH", "path": "/transactions/test",
            "headers": [], "client": ("127.0.0.1", 1234),
        })

    async def _remove_database(self):
        await self.engine.dispose()
        # The name is generated above, never taken from an environment variable.
        assert self.database_name.startswith("raven_review_test_")
        async with self.admin.connect() as connection:
            await connection.execute(
                text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)')
            )
        await self.admin.dispose()

    async def _make_transaction(self, **overrides):
        values = {
            "household_id": self.household_id,
            "account_id": self.account_id,
            "merchant_name": "Synthetic Market",
            "original_description": "Synthetic Market",
            "amount": Decimal("-10.00"),
            "posted_date": date(2026, 8, 26),
            "tags": [],
        }
        values.update(overrides)
        async with self.sessions() as db:
            transaction = Transaction(**values)
            db.add(transaction)
            await db.commit()
            return transaction.id

    async def _read(self, identifier):
        async with self.sessions() as db:
            return await db.scalar(
                select(Transaction)
                .options(
                    selectinload(Transaction.tags),
                    selectinload(Transaction.splits).selectinload(Transaction.tags),
                )
                .where(Transaction.id == identifier)
            )

    async def _patch(self, identifier, **values):
        async with self.sessions() as db:
            return await transactions_api.update_transaction(
                identifier, TransactionUpdate(**values), self.request, self.auth, db
            )

    async def _make_card(self, *, household_id=None):
        identifier = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Account(
                id=identifier, household_id=household_id or self.household_id,
                name="Storeline Card", type=AccountType.credit,
                kind=AccountKind.liability,
            ))
            await db.commit()
        return identifier

    async def _link_transfers_after_edit(self, identifier, scan_number, **values):
        """Commit a real API edit after one of the sweep's real SQL reads.

        The scheduling hook replaces no database behavior: the worker session
        retains its materialized rows while a second PostgreSQL session edits
        and commits the transaction. Reads 1/2/3 are transfers/rebates/candidates.
        """
        async with self.sessions() as db:
            read = db.scalars
            scans = 0

            async def interleaved(*args, **kwargs):
                nonlocal scans
                result = await read(*args, **kwargs)
                scans += 1
                if scans == scan_number:
                    await self._patch(identifier, **values)
                return result

            with patch.object(db, "scalars", new=interleaved):
                result = await transfers.link_transfer_pairs(db, self.household_id)
            self.assertGreaterEqual(scans, scan_number)
            return result

    async def _sync(self, pages):
        client = _Plaid(pages)
        with (
            patch.object(plaid_service, "plaid_client", return_value=client),
            patch.object(plaid_service, "decrypt_secret", return_value="synthetic"),
        ):
            async with self.sessions() as db:
                connection = await db.get(InstitutionConnection, self.connection_id)
                await plaid_service.sync_connection(db, connection)
        return client

    async def _split(self, identifier):
        async with self.sessions() as db:
            return await transactions_api.split_transaction(
                identifier,
                SplitRequest(lines=[
                    {
                        "amount": Decimal("-6.00"),
                        "category_id": self.category_id,
                        "notes": "Keep this allocation",
                        "tag_ids": [self.tag_id],
                    },
                    {"amount": Decimal("-4.00"), "category_id": self.other_category_id},
                ]),
                self.request, self.auth, db,
            )

    async def _legacy_unsupported_rule(self):
        identifier = uuid.uuid4()
        async with self.sessions() as db:
            db.add_all([
                CategorizationRule(
                    household_id=self.household_id, name="Earlier valid rule",
                    match_type=RuleMatchType.contains, merchant_pattern="synthetic",
                    category_id=self.other_category_id, priority=1,
                ),
                CategorizationRule(
                    id=identifier, household_id=self.household_id,
                    name="Legacy counted pattern", match_type=RuleMatchType.regex,
                    # A small, harmless counted pattern is sufficient to model
                    # a legacy unsupported rule; no expensive compilation here.
                    merchant_pattern=r"store [0-9]{2}",
                    category_id=self.category_id, priority=10,
                ),
            ])
            await db.commit()
        return identifier

    async def test_legacy_unsupported_rule_prevents_a_partial_ruleset_and_can_be_disabled(self):
        rule_id = await self._legacy_unsupported_rule()
        identifier = await self._make_transaction()
        async with self.sessions() as db:
            with self.assertRaisesRegex(ValueError, str(rule_id)):
                await categorizer.categorize_uncategorized(db, self.household_id)
        self.assertIsNone((await self._read(identifier)).category_id)
        async with self.sessions() as db:
            with patch.object(rules_api, "enqueue_job", new=AsyncMock()) as enqueue:
                with self.assertRaises(HTTPException) as failure:
                    await rules_api.run_rules(self.request, self.auth, db)
                self.assertEqual(failure.exception.status_code, 422)
                self.assertIn(str(rule_id), failure.exception.detail)
                self.assertIn("Legacy counted pattern", failure.exception.detail)
                enqueue.assert_not_awaited()
            disabled = await rules_api.update_rule(
                rule_id, RuleUpdate(is_active=False), self.request, self.auth, db
            )
            self.assertFalse(disabled.is_active)
            self.assertEqual(await categorizer.categorize_uncategorized(db, self.household_id), 1)
        self.assertEqual((await self._read(identifier)).category_id, self.other_category_id)

    async def test_jobs_report_the_unsupported_rule_before_any_bank_or_transfer_work(self):
        from app import worker

        rule_id = await self._legacy_unsupported_rule()
        identifier = await self._make_transaction(reviewed=True, category_id=self.category_id)
        with (
            patch.object(worker, "SessionLocal", self.sessions),
            patch.object(plaid_service, "plaid_client", side_effect=AssertionError("bank work must not start")),
            patch.object(worker, "link_transfer_pairs", new=AsyncMock()) as transfers,
        ):
            with self.assertRaisesRegex(ValueError, str(rule_id)):
                await worker.sync_plaid_item({"redis": AsyncMock()}, str(self.connection_id))
            with self.assertRaisesRegex(ValueError, str(rule_id)):
                await worker.categorize_household({}, str(self.household_id))
            transfers.assert_not_awaited()
        async with self.sessions() as db:
            connection = await db.get(InstitutionConnection, self.connection_id)
        self.assertEqual(connection.status, "error")
        self.assertEqual(connection.error_code, f"RULE_PATTERN_UNSUPPORTED:{rule_id}")
        self.assertEqual(connection.cursor, "before")
        self.assertTrue((await self._read(identifier)).reviewed)

    async def test_ai_does_not_bypass_an_unsupported_human_ruleset(self):
        rule_id = await self._legacy_unsupported_rule()
        identifier = await self._make_transaction()
        with (
            patch.object(ai, "ai_configured", return_value=True),
            patch.object(ai, "write_progress", new=AsyncMock()) as progress,
            patch.object(ai, "_ask_with_retry", new=AsyncMock(return_value=({"m0": "Dining"}, ""))) as ask,
        ):
            async with self.sessions() as db:
                with self.assertRaisesRegex(ValueError, str(rule_id)):
                    await ai.suggest_categories(db, self.household_id)
            ask.assert_not_awaited()
            failure = progress.await_args.kwargs
            self.assertEqual(failure["state"], "failed")
            self.assertIn(str(rule_id), failure["error"])
        self.assertIsNone((await self._read(identifier)).category_id)
        with (
            patch.object(transactions_api, "ai_configured", return_value=True),
            patch.object(transactions_api, "write_progress", new=AsyncMock()),
            patch.object(transactions_api, "enqueue_job", new=AsyncMock()) as enqueue,
        ):
            async with self.sessions() as db:
                with self.assertRaises(HTTPException) as failure:
                    await transactions_api.ai_review(self.request, self.auth, db)
            self.assertEqual(failure.exception.status_code, 422)
            self.assertIn(str(rule_id), failure.exception.detail)
            enqueue.assert_not_awaited()

    async def test_legacy_sandbox_connection_cannot_contact_the_bank(self):
        from app import worker

        async with self.sessions() as db:
            household = await db.get(Household, self.household_id)
            household.is_sandbox = True
            await db.commit()
        with (
            patch.object(worker, "SessionLocal", self.sessions),
            patch.object(plaid_service, "plaid_client", side_effect=AssertionError("sandbox contacted bank")) as client,
            self.assertRaises(plaid_service.TransactionSyncConflict),
        ):
            await worker.sync_plaid_item({"redis": AsyncMock()}, str(self.connection_id))
        client.assert_not_called()
        async with self.sessions() as db:
            connection = await db.get(InstitutionConnection, self.connection_id)
        self.assertEqual(connection.status, "error")
        self.assertEqual(connection.error_code, "SANDBOX_BANK_SYNC_DISABLED")
        self.assertEqual(connection.cursor, "before")

    async def test_a_misnamed_plaid_merchant_can_be_renamed_and_ruled_by_its_bank_wording(self):
        # Plaid's merchant matching read U-Haul's "UHC RENTAL CENTER #100" as
        # United Healthcare. The rename must stick through sync, and a rule
        # written against the bank statement must still find the charge.
        identifier = await self._make_transaction(
            provider_transaction_id="uhaul", merchant_name="United Healthcare",
            original_description="UHC RENTAL CENTER #100",
        )
        async with self.sessions() as db:
            db.add(CategorizationRule(
                household_id=self.household_id, name="U-Haul",
                match_type=RuleMatchType.contains, merchant_pattern="uhc rental center",
                category_id=self.other_category_id, priority=10,
            ))
            await db.commit()
            preview = await rules_api.preview_rule(
                RulePreviewRequest(match_type=RuleMatchType.contains, merchant_pattern="UHC Rental"),
                self.auth, db,
            )
            self.assertEqual(preview.matched, 1)
            self.assertEqual(await categorizer.categorize_uncategorized(db, self.household_id), 1)
        self.assertEqual((await self._read(identifier)).category_id, self.other_category_id)

        await self._patch(identifier, merchant_name="U-Haul")
        row = await self._read(identifier)
        self.assertEqual((row.merchant_name, row.original_description), ("U-Haul", "UHC RENTAL CENTER #100"))
        self.assertTrue(row.merchant_overridden)
        with self.assertRaises(HTTPException) as refused:
            await self._patch(identifier, posted_date=date(2026, 8, 1))
        self.assertEqual(refused.exception.status_code, 409)

        await self._sync([_page(modified=[{
            **_posted("uhaul", amount="150.00"),
            "merchant_name": "United Healthcare", "name": "UHC RENTAL CENTER #100 ST",
        }])])
        row = await self._read(identifier)
        self.assertEqual((row.merchant_name, row.normalized_merchant), ("U-Haul", "u haul"))
        self.assertEqual(row.original_description, "UHC RENTAL CENTER #100 ST")

    async def test_pending_posting_keeps_approval_identity_and_household_state(self):
        for source in ("manual", "ai"):
            with self.subTest(source=source):
                pending_id, posted_id = f"pending-{source}", f"posted-{source}"
                identifier = await self._make_transaction(
                    provider_transaction_id=pending_id,
                    pending=True,
                    category_id=self.category_id,
                    categorization_source=source,
                )
                await self._patch(
                    identifier, reviewed=True, notes="Keep my decision",
                    tag_ids=[self.tag_id], paid_by_user_id=self.user_id,
                    budget_month=date(2026, 9, 1), amount=Decimal("-11.25"),
                )
                pages = [
                    _page(removed=[pending_id], cursor="middle", more=True),
                    _page(added=[_posted(posted_id, pending_id=pending_id, amount="12.50")]),
                ]
                client = await self._sync(pages)
                self.assertEqual(client.cursors, ["before" if source == "manual" else "after", "middle"])
                row = await self._read(identifier)
                self.assertIsNotNone(row, "posting must retain the household transaction identity")
                self.assertEqual(row.provider_transaction_id, posted_id)
                self.assertEqual(row.pending_provider_transaction_id, pending_id)
                self.assertFalse(row.pending)
                self.assertTrue(row.reviewed)
                self.assertEqual(row.category_id, self.category_id)
                self.assertEqual(row.categorization_source, source)
                self.assertEqual(row.notes, "Keep my decision")
                self.assertEqual([tag.id for tag in row.tags], [self.tag_id])
                self.assertEqual(row.paid_by_user_id, self.user_id)
                self.assertEqual(row.budget_month, date(2026, 9, 1))
                self.assertEqual(row.amount, Decimal("-11.25"))
                self.assertTrue(row.amount_overridden)
                await self._sync(pages)
                self.assertEqual((await self._read(identifier)).provider_transaction_id, posted_id)
                async with self.sessions() as db:
                    ids = (await db.scalars(select(Transaction.id).where(
                        Transaction.provider_transaction_id.in_([pending_id, posted_id])
                    ))).all()
                self.assertEqual(ids, [identifier], "replayed updates must not duplicate a decision")

    async def test_posting_keeps_split_lines_tags_and_their_posting_metadata(self):
        identifier = await self._make_transaction(provider_transaction_id="pending", pending=True)
        split = await self._split(identifier)
        line_ids = {line.id for line in split.splits}
        await self._sync([_page(
            added=[_posted("posted", pending_id="pending")], removed=["pending"]
        )])
        row = await self._read(identifier)
        self.assertIsNotNone(row)
        self.assertTrue(row.is_split)
        self.assertTrue(row.reviewed)
        self.assertEqual({line.id for line in row.splits}, line_ids)
        self.assertEqual(sum(line.amount for line in row.splits), row.amount)
        self.assertTrue(all(line.reviewed and not line.pending for line in row.splits))
        self.assertTrue(all(line.posted_date == row.posted_date for line in row.splits))
        self.assertEqual(sum(len(line.tags) for line in row.splits), 1)

    async def test_same_id_updates_provider_fields_without_reopening_review(self):
        identifier = await self._make_transaction(
            provider_transaction_id="posted", reviewed=True,
            category_id=self.category_id, categorization_source="ai", notes="Keep",
        )
        await self._sync([_page(modified=[_posted("posted", amount="12.50")])])
        row = await self._read(identifier)
        self.assertTrue(row.reviewed)
        self.assertEqual((row.category_id, row.categorization_source), (self.category_id, "ai"))
        self.assertEqual(row.notes, "Keep")
        self.assertEqual(row.amount, Decimal("-12.50"))
        self.assertEqual(row.posted_date, date(2026, 8, 29))

    async def test_conflicting_existing_posted_row_fails_without_discarding_either_decision(self):
        pending = await self._make_transaction(provider_transaction_id="pending", pending=True, reviewed=True)
        posted = await self._make_transaction(provider_transaction_id="posted", reviewed=True)
        with self.assertRaisesRegex(RuntimeError, "[Cc]onflict"):
            await self._sync([_page(
                added=[_posted("posted", pending_id="pending")], removed=["pending"]
            )])
        self.assertTrue((await self._read(pending)).reviewed)
        self.assertTrue((await self._read(posted)).reviewed)
        async with self.sessions() as db:
            self.assertEqual((await db.get(InstitutionConnection, self.connection_id)).cursor, "before")

    async def test_one_pending_row_cannot_be_claimed_by_two_posted_ids(self):
        pending = await self._make_transaction(provider_transaction_id="pending", pending=True, reviewed=True)
        with self.assertRaisesRegex(RuntimeError, "[Cc]onflict"):
            await self._sync([_page(added=[
                _posted("posted-one", pending_id="pending"),
                _posted("posted-two", pending_id="pending"),
            ], removed=["pending"])])
        self.assertTrue((await self._read(pending)).reviewed)

    async def test_changed_split_total_fails_without_destroying_the_allocation(self):
        pending = await self._make_transaction(provider_transaction_id="pending", pending=True)
        await self._split(pending)
        with self.assertRaisesRegex(RuntimeError, "[Ss]plit"):
            await self._sync([_page(
                added=[_posted("posted", pending_id="pending", amount="12.50")],
                removed=["pending"],
            )])
        row = await self._read(pending)
        self.assertEqual(sum(line.amount for line in row.splits), row.amount)
        self.assertTrue(row.reviewed)

    async def test_job_exposes_a_safe_conflict_code_after_rolling_back_sync(self):
        from app import worker

        for is_split in (False, True):
            with self.subTest(is_split=is_split):
                pending_id = f"pending-{is_split}"
                posted_id = f"posted-{is_split}"
                identifier = await self._make_transaction(
                    provider_transaction_id=pending_id, pending=True, reviewed=True,
                    category_id=self.category_id, categorization_source="manual",
                )
                if is_split:
                    await self._split(identifier)
                    expected_code = "SYNC_SPLIT_AMOUNT_CHANGED"
                else:
                    await self._make_transaction(provider_transaction_id=posted_id, reviewed=True)
                    expected_code = "SYNC_IDENTITY_CONFLICT"
                client = _Plaid([_page(
                    added=[_posted(posted_id, pending_id=pending_id, amount="12.50")],
                    removed=[pending_id],
                )])
                with (
                    patch.object(worker, "SessionLocal", self.sessions),
                    patch.object(plaid_service, "plaid_client", return_value=client),
                    patch.object(plaid_service, "decrypt_secret", return_value="synthetic"),
                    self.assertRaises(plaid_service.TransactionSyncConflict),
                ):
                    await worker.sync_plaid_item({"redis": AsyncMock()}, str(self.connection_id))
                async with self.sessions() as db:
                    connection = await db.get(InstitutionConnection, self.connection_id)
                    self.assertEqual(connection.status, "error")
                    self.assertEqual(connection.error_code, expected_code)
                    self.assertEqual(connection.cursor, "before")
                row = await self._read(identifier)
                self.assertEqual(row.provider_transaction_id, pending_id)
                self.assertTrue(row.reviewed)
                self.assertEqual(row.amount, Decimal("-10.00"))
                if is_split:
                    self.assertEqual(sum(line.amount for line in row.splits), row.amount)

    async def test_split_edit_rechecks_the_amount_after_a_concurrent_sync(self):
        identifier = await self._make_transaction(provider_transaction_id="pending", pending=True)
        async with self.sessions() as posting:
            current = await posting.scalar(select(Transaction).where(
                Transaction.id == identifier
            ).with_for_update())
            current.amount = Decimal("-12.50")
            await posting.flush()
            splitting = asyncio.create_task(self._split(identifier))
            try:
                await asyncio.wait({splitting}, timeout=0.1)
            finally:
                await posting.commit()
            with self.assertRaises(HTTPException) as failure:
                await asyncio.wait_for(splitting, timeout=10)
        self.assertEqual(failure.exception.status_code, 422)
        row = await self._read(identifier)
        self.assertFalse(row.is_split)
        self.assertEqual(row.amount, Decimal("-12.50"))
        self.assertEqual(row.splits, [])

    async def test_pending_link_does_not_copy_another_household_or_accounts_decision(self):
        foreign_household, foreign_account = uuid.uuid4(), uuid.uuid4()
        other_account = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=foreign_household, name="Other synthetic household"))
            await db.flush()
            db.add_all([
                Account(id=foreign_account, household_id=foreign_household, name="Other", type=AccountType.checking, kind=AccountKind.asset),
                Account(id=other_account, household_id=self.household_id, name="Unrelated", type=AccountType.checking, kind=AccountKind.asset),
            ])
            await db.commit()
        for household, account in ((foreign_household, foreign_account), (self.household_id, other_account)):
            await self._make_transaction(
                household_id=household, account_id=account,
                provider_transaction_id="pending", pending=True, reviewed=True,
                notes="Not this charge",
            )
        await self._sync([_page(added=[_posted("posted", pending_id="pending")], removed=["pending"])])
        async with self.sessions() as db:
            rows = (await db.scalars(select(Transaction))).all()
        self.assertEqual(len(rows), 3, "unrelated account rows must neither donate state nor be removed")
        posted = next(row for row in rows if row.provider_transaction_id == "posted")
        self.assertFalse(posted.reviewed)
        self.assertIsNone(posted.notes)
        self.assertIsNone(posted.category_id)

    async def test_pending_link_cannot_remove_a_different_account_within_the_connection(self):
        other_account = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Account(
                id=other_account, household_id=self.household_id,
                connection_id=self.connection_id, provider_account_id="other-account",
                name="Other linked account", type=AccountType.checking, kind=AccountKind.asset,
            ))
            await db.commit()
        identifier = await self._make_transaction(
            account_id=other_account, provider_transaction_id="pending", pending=True,
            reviewed=True, category_id=self.category_id, categorization_source="manual",
        )
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self._sync([_page(
                added=[_posted("posted", pending_id="pending")], removed=["pending"]
            )])
        row = await self._read(identifier)
        self.assertTrue(row.reviewed)
        self.assertEqual(row.account_id, other_account)
        async with self.sessions() as db:
            self.assertEqual((await db.get(InstitutionConnection, self.connection_id)).cursor, "before")

    async def test_ambiguous_removed_id_does_not_delete_decisions_from_two_accounts(self):
        other_account = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Account(
                id=other_account, household_id=self.household_id,
                connection_id=self.connection_id, provider_account_id="other-account",
                name="Other linked account", type=AccountType.checking, kind=AccountKind.asset,
            ))
            await db.commit()
        identifiers = [
            await self._make_transaction(
                account_id=account_id, provider_transaction_id="duplicate",
                reviewed=True, category_id=self.category_id,
            )
            for account_id in (self.account_id, other_account)
        ]
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self._sync([_page(removed=["duplicate"])])
        rows = [await self._read(identifier) for identifier in identifiers]
        self.assertTrue(all(row.reviewed for row in rows))

    async def test_sync_waits_for_connection_lock_and_uses_its_fresh_cursor(self):
        client = _Plaid([_page(cursor="latest")])
        async with self.sessions() as blocker, self.sessions() as syncing:
            stale = await syncing.get(InstitutionConnection, self.connection_id)
            current = await blocker.scalar(select(InstitutionConnection).where(
                InstitutionConnection.id == self.connection_id
            ).with_for_update())
            current.cursor = "newer"
            await blocker.flush()
            with (
                patch.object(plaid_service, "plaid_client", return_value=client),
                patch.object(plaid_service, "decrypt_secret", return_value="synthetic"),
            ):
                task = asyncio.create_task(plaid_service.sync_connection(syncing, stale))
                try:
                    await asyncio.wait({task}, timeout=0.1)
                    called_before_lock_released = bool(client.cursors)
                finally:
                    await blocker.commit()
                    await asyncio.wait_for(task, timeout=10)
        self.assertFalse(called_before_lock_released)
        self.assertEqual(client.cursors, ["newer"])

    async def test_transfer_sweep_keeps_a_human_category_committed_after_its_scan(self):
        identifier = await self._make_transaction(
            is_transfer=True, excluded_from_budget=True,
            category_id=self.category_id, categorization_source="ai",
        )
        result = await self._link_transfers_after_edit(
            identifier, 1, category_id=self.other_category_id, reviewed=True,
        )
        row = await self._read(identifier)
        self.assertEqual(row.category_id, self.other_category_id)
        self.assertEqual(row.categorization_source, "manual")
        self.assertTrue(row.reviewed)
        self.assertEqual(result["relabelled"], 0)

    async def test_rebate_sweep_keeps_an_approval_committed_after_its_scan(self):
        identifier = await self._make_transaction(
            account_id=await self._make_card(), amount=Decimal("5.00"),
            merchant_name="Cashback reward", excluded_from_budget=True,
            category_id=self.category_id, categorization_source="ai",
        )
        result = await self._link_transfers_after_edit(identifier, 2, reviewed=True)
        row = await self._read(identifier)
        self.assertEqual(row.category_id, self.category_id)
        self.assertEqual(row.categorization_source, "ai")
        self.assertTrue(row.reviewed)
        self.assertFalse(row.is_transfer)
        self.assertEqual(result["relabelled"], 0)

    async def test_transfer_candidate_keeps_a_human_edit_committed_after_its_scan(self):
        await self._make_card()
        identifier = await self._make_transaction(
            merchant_name="Storeline Card", original_description="Storeline Card",
            category_id=self.category_id, categorization_source="ai",
        )
        result = await self._link_transfers_after_edit(
            identifier, 3, category_id=self.other_category_id,
        )
        row = await self._read(identifier)
        self.assertEqual(row.category_id, self.other_category_id)
        self.assertEqual(row.categorization_source, "manual")
        self.assertFalse(row.reviewed, "automation must not approve a newer edit")
        self.assertFalse(row.is_transfer)
        self.assertEqual(result["named_card_payments"], 0)

        # A later fresh pass still detects this card payment; deferral is not
        # a permanent exemption from the deliberate transfer rules.
        async with self.sessions() as db:
            retry = await transfers.link_transfer_pairs(db, self.household_id)
        row = await self._read(identifier)
        self.assertEqual(retry["named_card_payments"], 1)
        self.assertTrue(row.is_transfer and row.excluded_from_budget and row.reviewed)
        self.assertEqual(row.category_id, self.other_category_id)
        self.assertEqual(row.categorization_source, "manual")

    async def test_changed_pair_participant_prevents_both_automatic_transfer_writes(self):
        inflow = await self._make_transaction(
            id=uuid.UUID(int=1), account_id=await self._make_card(),
            amount=Decimal("10.00"), merchant_name="Ordinary adjustment",
            category_id=self.category_id, categorization_source="ai",
        )
        outflow = await self._make_transaction(
            id=uuid.UUID(int=(1 << 128) - 1),
            category_id=self.category_id, categorization_source="ai",
        )
        result = await self._link_transfers_after_edit(
            outflow, 3, amount=Decimal("-12.50"),
        )
        for identifier in (inflow, outflow):
            row = await self._read(identifier)
            self.assertFalse(row.is_transfer, "a stale pair must not be half-applied")
            self.assertFalse(row.excluded_from_budget)
            self.assertFalse(row.reviewed)
            self.assertEqual(row.category_id, self.category_id)
        self.assertEqual((await self._read(outflow)).amount, Decimal("-12.50"))
        self.assertEqual(result["paired"], 0)

    async def test_transfer_detection_defers_after_category_rejection_or_tag_only_edit(self):
        await self._make_card()
        for values in ({"category_id": None}, {"tag_ids": [self.tag_id]}):
            with self.subTest(edit=next(iter(values))):
                identifier = await self._make_transaction(
                    merchant_name="Storeline Card", original_description="Storeline Card",
                    category_id=self.category_id, categorization_source="ai",
                )
                result = await self._link_transfers_after_edit(identifier, 3, **values)
                row = await self._read(identifier)
                self.assertFalse(row.reviewed)
                self.assertFalse(row.is_transfer)
                self.assertEqual(result["deferred"], 1)
                if "category_id" in values:
                    self.assertIsNone(row.category_id)
                    self.assertIsNone(row.categorization_source)
                else:
                    self.assertEqual(row.category_id, self.category_id)
                    self.assertEqual(row.categorization_source, "ai")
                    self.assertEqual([tag.id for tag in row.tags], [self.tag_id])

    async def test_transfer_detection_cannot_pair_or_clean_another_households_rows(self):
        other_household = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=other_household, name="Separate synthetic household"))
            await db.commit()
        other_card = await self._make_card(household_id=other_household)
        foreign_inflow = await self._make_transaction(
            household_id=other_household, account_id=other_card, amount=Decimal("10.00"),
        )
        foreign_transfer = await self._make_transaction(
            household_id=other_household, account_id=other_card,
            is_transfer=True, excluded_from_budget=True,
        )
        own_outflow = await self._make_transaction(
            category_id=self.category_id, categorization_source="ai",
        )
        own_exclusion = await self._make_transaction(
            amount=Decimal("5.00"), merchant_name="Cashback reward",
            excluded_from_budget=True, category_id=self.category_id,
            categorization_source="ai",
        )
        own_manual_transfer = await self._make_transaction(
            is_transfer=True, excluded_from_budget=True,
            category_id=self.other_category_id, categorization_source="manual",
        )
        identifiers = (foreign_inflow, foreign_transfer, own_outflow,
                       own_exclusion, own_manual_transfer)
        before = {identifier: await self._read(identifier) for identifier in identifiers}
        async with self.sessions() as db:
            result = await transfers.link_transfer_pairs(db, self.household_id)
        self.assertTrue(all(value == 0 for value in result.values()))
        for identifier in identifiers:
            row = await self._read(identifier)
            self.assertEqual(
                (row.category_id, row.categorization_source, row.reviewed,
                 row.is_transfer, row.excluded_from_budget, row.updated_at),
                (before[identifier].category_id, before[identifier].categorization_source,
                 before[identifier].reviewed, before[identifier].is_transfer,
                 before[identifier].excluded_from_budget, before[identifier].updated_at),
            )

    async def test_transfer_detection_retains_normal_pairs_rewards_and_human_labels(self):
        card = await self._make_card()
        inflow = await self._make_transaction(
            account_id=card, amount=Decimal("10.00"),
            category_id=self.category_id, categorization_source="ai", reviewed=True,
        )
        outflow = await self._make_transaction(
            category_id=self.other_category_id, categorization_source="manual",
        )
        rebate = await self._make_transaction(
            account_id=card, amount=Decimal("5.00"), merchant_name="Cashback reward",
            category_id=self.category_id, categorization_source="ai",
        )
        approved_rebate = await self._make_transaction(
            account_id=card, amount=Decimal("6.00"), merchant_name="Cashback reward",
            category_id=self.category_id, categorization_source="ai",
            excluded_from_budget=True, reviewed=True,
        )
        unmatched = await self._make_transaction(
            account_id=card, amount=Decimal("7.00"), merchant_name="Thank you payment",
            category_id=self.category_id, categorization_source="provider_category",
        )
        named = await self._make_transaction(
            amount=Decimal("-8.00"), merchant_name="Storeline Card",
            original_description="Storeline Card", category_id=self.category_id,
            categorization_source="household_rule",
        )
        async with self.sessions() as db:
            cached = {
                identifier: await db.get(Transaction, identifier)
                for identifier in (inflow, outflow, unmatched, named)
            }
            result = await transfers.link_transfer_pairs(db, self.household_id)
            # The next worker phase uses this same expire_on_commit=False
            # session, so its ORM identity map must contain the committed state.
            for row in cached.values():
                self.assertTrue(row.is_transfer and row.reviewed)
        self.assertEqual(result["paired"], 1)
        self.assertEqual(result["unmatched_card_payments"], 1)
        self.assertEqual(result["named_card_payments"], 1)
        self.assertEqual(result["rewards"], 1)
        self.assertIsNone((await self._read(inflow)).category_id)
        self.assertEqual((await self._read(outflow)).category_id, self.other_category_id)
        self.assertEqual((await self._read(named)).categorization_source, "household_rule")
        reward_row = await self._read(rebate)
        self.assertTrue(reward_row.excluded_from_budget)
        self.assertFalse(reward_row.is_transfer)
        self.assertIsNone(reward_row.category_id)
        kept_reward = await self._read(approved_rebate)
        self.assertTrue(kept_reward.reviewed)
        self.assertEqual(kept_reward.category_id, self.category_id)

    async def test_reviewed_suggestions_survive_rule_reconsideration(self):
        async with self.sessions() as db:
            db.add(CategorizationRule(
                household_id=self.household_id, name="A new rule",
                match_type=RuleMatchType.contains, merchant_pattern="synthetic",
                category_id=self.other_category_id,
            ))
            await db.commit()
        for source in ("ai", "provider_category", "keyword_model", "merchant_memory", "manual", "split"):
            with self.subTest(source=source):
                identifier = await self._make_transaction(
                    reviewed=True, category_id=self.category_id, categorization_source=source,
                )
                async with self.sessions() as db:
                    await categorizer.categorize_uncategorized(db, self.household_id, revisit_guesses=True)
                row = await self._read(identifier)
                self.assertEqual((row.category_id, row.categorization_source), (self.category_id, source))
                self.assertTrue(row.reviewed)

    async def test_rule_count_and_application_only_reconsider_unreviewed_guesses(self):
        await self._make_transaction(reviewed=True, category_id=self.category_id, categorization_source="ai")
        await self._make_transaction(reviewed=False, is_split=True)
        eligible = await self._make_transaction(reviewed=False, category_id=self.category_id, categorization_source="provider_category")
        async with self.sessions() as db:
            db.add(CategorizationRule(
                household_id=self.household_id, name="A new rule",
                match_type=RuleMatchType.contains, merchant_pattern="synthetic",
                category_id=self.other_category_id,
            ))
            await db.commit()
            with patch.object(rules_api, "enqueue_job", new=AsyncMock()):
                result = await rules_api.run_rules(self.request, self.auth, db)
            self.assertEqual(result.queued, 1)
            self.assertEqual(await categorizer.categorize_uncategorized(db, self.household_id, revisit_guesses=True), 1)
        row = await self._read(eligible)
        self.assertEqual(row.category_id, self.other_category_id)
        self.assertFalse(row.reviewed, "applying a rule is not approval")

    async def test_in_flight_ai_cannot_overwrite_a_committed_human_action(self):
        actions = (
            {"reviewed": True},
            {"category_id": self.other_category_id},
            {"category_id": None},
            {"notes": "Human edit while the model is waiting"},
            {"tag_ids": [self.tag_id]},
        )
        for index, action in enumerate(actions):
            with self.subTest(action=action):
                identifier = await self._make_transaction(
                    merchant_name=f"Synthetic Merchant {chr(65 + index)}",
                    category_id=self.category_id, categorization_source="provider_category",
                )

                async def answer(*_args, **_kwargs):
                    await self._patch(identifier, **action)
                    return {"m0": "Dining"}, ""

                with (
                    patch.object(ai, "ai_configured", return_value=True),
                    patch.object(ai, "write_progress", new=AsyncMock()),
                    patch.object(ai, "_ask_with_retry", side_effect=answer),
                ):
                    async with self.sessions() as db:
                        result = await ai.suggest_categories(db, self.household_id)
                self.assertEqual(result["suggested"], 0)
                row = await self._read(identifier)
                self.assertEqual(row.category_id, action.get("category_id", self.category_id))
                self.assertEqual(row.reviewed, action.get("reviewed", False))
                async with self.sessions() as db:
                    guesses = (await db.scalars(select(MerchantMemory).where(MerchantMemory.source == "ai"))).all()
                self.assertEqual(guesses, [], "a skipped stale answer must not be recorded as AI memory")
                # Keep the next subcase's candidate set independent.
                await self._patch(identifier, category_id=self.category_id, reviewed=True)

    async def test_ai_waiting_on_a_human_row_lock_loses_to_the_approval(self):
        identifier = await self._make_transaction(
            category_id=self.category_id, categorization_source="provider_category"
        )
        model_answered = asyncio.Event()

        async def answer(*_args, **_kwargs):
            model_answered.set()
            return {"m0": "Dining"}, ""

        with (
            patch.object(ai, "ai_configured", return_value=True),
            patch.object(ai, "write_progress", new=AsyncMock()),
            patch.object(ai, "_ask_with_retry", side_effect=answer),
        ):
            async with self.sessions() as human, self.sessions() as automating:
                await human.scalar(select(Transaction).where(
                    Transaction.id == identifier
                ).with_for_update())
                suggesting = asyncio.create_task(ai.suggest_categories(automating, self.household_id))
                try:
                    await asyncio.wait_for(model_answered.wait(), timeout=10)
                    await asyncio.wait({suggesting}, timeout=0.1)
                    self.assertFalse(suggesting.done())
                    await transactions_api.update_transaction(
                        identifier, TransactionUpdate(reviewed=True), self.request, self.auth, human
                    )
                finally:
                    await human.commit()
                    result = await asyncio.wait_for(suggesting, timeout=10)
        self.assertEqual(result["suggested"], 0)
        row = await self._read(identifier)
        self.assertTrue(row.reviewed)
        self.assertEqual(row.category_id, self.category_id)
        async with self.sessions() as db:
            remembered = (await db.scalars(select(MerchantMemory))).all()
        self.assertEqual([(item.category_id, item.source) for item in remembered], [(self.category_id, "human")])

    async def test_unchanged_ai_candidate_gets_an_unreviewed_suggestion_and_ai_memory(self):
        identifier = await self._make_transaction()
        with (
            patch.object(ai, "ai_configured", return_value=True),
            patch.object(ai, "write_progress", new=AsyncMock()),
            patch.object(ai, "_ask_with_retry", new=AsyncMock(return_value=({"m0": "Dining"}, ""))),
        ):
            async with self.sessions() as db:
                result = await ai.suggest_categories(db, self.household_id)
        self.assertEqual(result["suggested"], 1)
        row = await self._read(identifier)
        self.assertEqual((row.category_id, row.categorization_source), (self.other_category_id, "ai"))
        self.assertFalse(row.reviewed)
        async with self.sessions() as db:
            remembered = (await db.scalars(select(MerchantMemory))).all()
        self.assertEqual([(item.category_id, item.source) for item in remembered], [(self.other_category_id, "ai")])

    async def test_rule_preview_is_scoped_to_the_household_and_surfaces_a_real_regex_timeout(self):
        identifier = await self._make_transaction(merchant_name="a" * 240 + "b")
        async with self.sessions() as db:
            with self.assertRaises(HTTPException) as failure:
                await rules_api.preview_rule(
                    RulePreviewRequest(match_type=RuleMatchType.regex, merchant_pattern=r"^(a|aa)+$"),
                    self.auth, db,
                )
            self.assertEqual(failure.exception.status_code, 422)
            response = await rules_api.preview_rule(
                RulePreviewRequest(match_type=RuleMatchType.contains, merchant_pattern="synthetic"),
                SimpleNamespace(household_id=uuid.uuid4()), db,
            )
        self.assertEqual(response.scanned, 0)
        self.assertEqual(response.matched, 0)
        self.assertFalse((await self._read(identifier)).reviewed)

    async def test_single_and_bulk_approval_both_remember_a_human_decision(self):
        for bulk in (False, True):
            with self.subTest(bulk=bulk):
                identifier = await self._make_transaction(
                    merchant_name=f"Synthetic approval {'bulk' if bulk else 'single'}",
                    category_id=self.category_id, categorization_source="ai",
                )
                if bulk:
                    async with self.sessions() as db:
                        await transactions_api.bulk_review(
                            BulkReviewRequest(transaction_ids=[identifier]), self.request, self.auth, db
                        )
                else:
                    await self._patch(identifier, reviewed=True)
                async with self.sessions() as db:
                    memory = await db.scalar(select(MerchantMemory).where(
                        MerchantMemory.sample_label == f"Synthetic approval {'bulk' if bulk else 'single'}"
                    ))
                self.assertIsNotNone(memory)
                self.assertEqual(memory.source, "human")
                self.assertEqual(memory.category_id, self.category_id)
                self.assertEqual((await self._read(identifier)).categorization_source, "ai")

    async def test_no_op_patch_does_not_advance_the_transaction_version(self):
        identifier = await self._make_transaction()
        before = (await self._read(identifier)).updated_at
        for values in ({}, {"notes": None}, {"tag_ids": []}):
            with self.subTest(values=values):
                await self._patch(identifier, **values)
                self.assertEqual((await self._read(identifier)).updated_at, before)

    async def test_explicit_unreview_and_unsplit_remain_available(self):
        identifier = await self._make_transaction(reviewed=True, category_id=self.category_id, categorization_source="manual")
        await self._patch(identifier, reviewed=False)
        self.assertFalse((await self._read(identifier)).reviewed)
        await self._split(identifier)
        async with self.sessions() as db:
            await transactions_api.unsplit_transaction(identifier, self.request, self.auth, db)
        row = await self._read(identifier)
        self.assertFalse(row.reviewed)
        self.assertIsNone(row.categorization_source)
        self.assertFalse(row.is_split)
        self.assertEqual(row.splits, [])

    async def test_startup_and_migration_rerun_do_not_reset_existing_decisions(self):
        from alembic import command
        from alembic.config import Config
        from app import main, worker
        from app.config import get_settings

        identifier = await self._make_transaction(
            reviewed=True, category_id=self.category_id, categorization_source="ai"
        )
        backend = Path(__file__).resolve().parents[1]
        configuration = Config(str(backend / "alembic.ini"))
        configuration.set_main_option("script_location", str(backend / "migrations"))
        url = self.engine.url.render_as_string(hide_password=False)
        with patch.object(get_settings(), "database_url", url):
            await asyncio.to_thread(command.upgrade, configuration, "head")
            await asyncio.to_thread(command.upgrade, configuration, "head")
        with patch.object(main, "engine", self.engine), patch.object(worker, "_beat", new=AsyncMock()):
            async with main.lifespan(main.app):
                await worker.startup({"redis": object()})
        row = await self._read(identifier)
        self.assertTrue(row.reviewed)
        self.assertEqual((row.category_id, row.categorization_source), (self.category_id, "ai"))

    async def test_category_offset_is_exposed_and_drives_budget_actuals(self):
        """A September rent remains September history but belongs to August's plan."""
        async with self.sessions() as db:
            category = await db.get(Category, self.category_id)
            category.name = "Housing"
            category.budget_month_offset = -1
            transaction = Transaction(
                household_id=self.household_id,
                account_id=self.account_id,
                category_id=self.category_id,
                merchant_name="Synthetic September rent",
                original_description="Synthetic September rent",
                amount=Decimal("-1520.00"),
                posted_date=date(2026, 9, 2),
                budget_month=None,
            )
            august_budget = Budget(
                household_id=self.household_id,
                month=date(2026, 8, 1),
            )
            db.add(august_budget)
            await db.flush()
            db.add_all(
                [
                    transaction,
                    BudgetLine(
                        budget_id=august_budget.id,
                        category_id=self.category_id,
                        planned_amount=Decimal("1500.00"),
                        rollover_enabled=True,
                    ),
                ]
            )
            await db.commit()

            listed = await transactions_api.list_transactions(
                start=date(2026, 9, 1),
                end=date(2026, 9, 6),
                limit=100,
                offset=0,
                auth=self.auth,
                db=db,
            )
            serialized = TransactionResponse.model_validate(listed[0])

            september_response = Response()
            september = await reports_api.spending_by_category(
                response=september_response,
                start=date(2026, 9, 1),
                end=date(2026, 9, 30),
                use_budget_month=True,
                auth=self.auth,
                db=db,
            )
            august_response = Response()
            august = await reports_api.spending_by_category(
                response=august_response,
                start=date(2026, 8, 1),
                end=date(2026, 8, 31),
                use_budget_month=True,
                auth=self.auth,
                db=db,
            )
            posted_response = Response()
            posted = await reports_api.spending_by_category(
                response=posted_response,
                start=date(2026, 9, 1),
                end=date(2026, 9, 6),
                use_budget_month=False,
                auth=self.auth,
                db=db,
            )
            september_status = await budgets_api.get_budget_status(
                date(2026, 9, 1), self.auth, db
            )
            august_status = await budgets_api.get_budget_status(
                date(2026, 8, 1), self.auth, db
            )
            september_rollover = await _rollover_amount(
                db,
                self.household_id,
                self.category_id,
                date(2026, 9, 1),
            )

        self.assertEqual(serialized.posted_date, date(2026, 9, 2))
        self.assertIsNone(serialized.budget_month)
        self.assertEqual(serialized.effective_budget_month, date(2026, 8, 1))
        self.assertEqual(september, [])
        self.assertEqual(
            [(row["name"], row["amount"]) for row in august],
            [("Housing", Decimal("1520.00"))],
        )
        self.assertEqual(
            [(row["name"], row["amount"]) for row in posted],
            [("Housing", Decimal("1520.00"))],
        )
        self.assertEqual(
            september_response.headers["X-Raven-Report-Basis"],
            "effective_budget_month",
        )
        self.assertEqual(
            posted_response.headers["X-Raven-Report-Basis"], "posted_date"
        )
        september_rows = {
            row["category_name"]: row for row in september_status["categories"]
        }
        august_rows = {
            row["category_name"]: row for row in august_status["categories"]
        }
        self.assertEqual(september_status["basis"]["planned"], "no_saved_budget")
        self.assertEqual(september_rows["Housing"]["actual"], Decimal("0.00"))
        self.assertEqual(august_rows["Housing"]["actual"], Decimal("1520.00"))
        self.assertEqual(september_rollover, Decimal("0.00"))

    async def test_budget_status_adds_only_settled_categorized_income_above_plan(self):
        """A completed $50 inflow raises a $7,000 month without changing its source."""

        income_group_id = uuid.uuid4()
        income_category_id = uuid.uuid4()
        async with self.sessions() as db:
            housing = await db.get(Category, self.category_id)
            housing.name = "Housing"
            db.add_all(
                [
                    CategoryGroup(
                        id=income_group_id,
                        household_id=self.household_id,
                        name="Income",
                        is_income=True,
                    ),
                    IncomeSource(
                        household_id=self.household_id,
                        name="Synthetic regular income",
                        amount=Decimal("3500.00"),
                        cadence=PayCadence.semimonthly,
                    ),
                ]
            )
            await db.flush()
            db.add(
                Category(
                    id=income_category_id,
                    household_id=self.household_id,
                    group_id=income_group_id,
                    name="Other income",
                )
            )
            budget = Budget(
                household_id=self.household_id,
                month=date(2026, 9, 1),
                expected_income=Decimal("7000.00"),
            )
            db.add(budget)
            await db.flush()
            db.add(
                BudgetLine(
                    budget_id=budget.id,
                    category_id=self.category_id,
                    planned_amount=Decimal("1500.00"),
                    is_temporary=True,
                    known_cost=Decimal("1520.00"),
                    expected_date=date(2026, 9, 2),
                    notes="Synthetic one-time housing test",
                )
            )
            db.add_all(
                [
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        original_description="Synthetic first regular deposit",
                        amount=Decimal("3500.00"),
                        posted_date=date(2026, 9, 1),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        original_description="Synthetic second regular deposit",
                        amount=Decimal("3500.00"),
                        posted_date=date(2026, 9, 15),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        original_description="Synthetic Venmo income",
                        amount=Decimal("50.00"),
                        posted_date=date(2026, 9, 18),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        original_description="Pending income is not completed",
                        amount=Decimal("900.00"),
                        posted_date=date(2026, 9, 18),
                        pending=True,
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=None,
                        original_description="Uncategorized deposit is ambiguous",
                        amount=Decimal("500.00"),
                        posted_date=date(2026, 9, 18),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=self.category_id,
                        original_description="Synthetic housing",
                        amount=Decimal("-1000.00"),
                        posted_date=date(2026, 9, 2),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=self.other_category_id,
                        original_description="Synthetic unplanned dining",
                        amount=Decimal("-100.00"),
                        posted_date=date(2026, 9, 3),
                    ),
                ]
            )
            await db.commit()

            saved = await budgets_api.get_budget(
                date(2026, 9, 1), self.auth, db
            )
            status = await budgets_api.get_budget_status(
                date(2026, 9, 1), self.auth, db
            )
            october_budget = Budget(
                household_id=self.household_id,
                month=date(2026, 10, 1),
                expected_income=Decimal("7000.00"),
            )
            db.add(october_budget)
            db.add_all(
                [
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        original_description="Synthetic first October paycheck",
                        amount=Decimal("3500.00"),
                        posted_date=date(2026, 10, 1),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        original_description="Synthetic early October Venmo",
                        amount=Decimal("50.00"),
                        posted_date=date(2026, 10, 2),
                    ),
                ]
            )
            await db.commit()
            partial_month_status = await budgets_api.get_budget_status(
                date(2026, 10, 1), self.auth, db
            )

        self.assertEqual(saved["baseline_month_expected_income"], Decimal("7000.00"))
        self.assertEqual(saved["actual_categorized_income"], Decimal("7050.00"))
        self.assertEqual(saved["adaptive_income_adjustment"], Decimal("50.00"))
        self.assertEqual(saved["month_expected_income"], Decimal("7050.00"))
        self.assertEqual(saved["annualized_monthly_average"], Decimal("7000.00"))
        self.assertEqual(saved["lines"][0]["category_name"], "Housing")
        self.assertTrue(saved["lines"][0]["is_temporary"])
        self.assertEqual(saved["lines"][0]["known_cost"], Decimal("1520.00"))
        self.assertEqual(saved["lines"][0]["expected_date"], date(2026, 9, 2))

        self.assertEqual(status["basis"]["actual"], "effective_budget_month")
        self.assertEqual(
            status["basis"]["actual_income"],
            "posted_date_settled_categorized_income",
        )
        self.assertEqual(status["income"]["adaptive_income_adjustment"], Decimal("50.00"))
        self.assertEqual(
            partial_month_status["income"]["actual_categorized_income"],
            Decimal("3550.00"),
        )
        self.assertEqual(
            partial_month_status["income"]["adaptive_income_adjustment"],
            Decimal("0.00"),
        )
        self.assertEqual(
            partial_month_status["income"]["month_expected_income"],
            Decimal("7000.00"),
        )
        self.assertEqual(status["totals"]["planned"], Decimal("1500.00"))
        self.assertEqual(status["totals"]["actual"], Decimal("1100.00"))
        self.assertEqual(status["totals"]["remaining"], Decimal("400.00"))
        self.assertEqual(status["totals"]["overspent"], Decimal("100.00"))
        self.assertEqual(status["totals"]["unallocated_income"], Decimal("5550.00"))
        self.assertEqual(status["totals"]["projected_left_over"], Decimal("5450.00"))
        rows = {row["category_name"]: row for row in status["categories"]}
        self.assertEqual(rows["Housing"]["actual"], Decimal("1000.00"))
        self.assertEqual(rows["Dining"]["over_by"], Decimal("100.00"))

    async def test_mapped_paycheck_adds_only_overage_and_keeps_other_income_separate(self):
        """A $4,000 check on a $2,000 identity contributes a $2,000 overage."""

        income_group_id = uuid.uuid4()
        income_category_id = uuid.uuid4()
        source_id = uuid.uuid4()
        paycheck_id = uuid.uuid4()
        async with self.sessions() as db:
            db.add_all(
                [
                    CategoryGroup(
                        id=income_group_id,
                        household_id=self.household_id,
                        name="Mapped income",
                        is_income=True,
                    ),
                    IncomeSource(
                        id=source_id,
                        household_id=self.household_id,
                        name="Synthetic Alex",
                        amount=Decimal("2000.00"),
                        cadence=PayCadence.biweekly,
                        first_paid_on=date(2026, 9, 4),
                    ),
                    Budget(
                        household_id=self.household_id,
                        month=date(2026, 9, 1),
                        expected_income=Decimal("4000.00"),
                        extra_paycheque=False,
                    ),
                ]
            )
            await db.flush()
            db.add(
                Category(
                    id=income_category_id,
                    household_id=self.household_id,
                    group_id=income_group_id,
                    name="Mapped pay",
                )
            )
            await db.flush()
            db.add_all(
                [
                    Transaction(
                        id=paycheck_id,
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        provider_transaction_id="synthetic-paycheck-id",
                        merchant_name="Synthetic payroll",
                        normalized_merchant="synthetic payroll",
                        original_description="SYNTHETIC PAYROLL ACH",
                        amount=Decimal("4000.00"),
                        posted_date=date(2026, 9, 2),
                    ),
                    Transaction(
                        household_id=self.household_id,
                        account_id=self.account_id,
                        category_id=income_category_id,
                        merchant_name="Synthetic Venmo",
                        normalized_merchant="synthetic venmo",
                        original_description="SYNTHETIC VENMO",
                        amount=Decimal("50.00"),
                        posted_date=date(2026, 9, 18),
                    ),
                ]
            )
            await db.commit()

            mapped = await transactions_api.set_transaction_income_source(
                paycheck_id,
                TransactionIncomeSourceUpdate(income_source_id=source_id),
                self.request,
                self.auth,
                db,
            )
            status_result = await budgets_api.get_budget_status(
                date(2026, 9, 1), self.auth, db
            )

        self.assertEqual(mapped.posted_date, date(2026, 9, 2))
        self.assertEqual(mapped.income_source_id, source_id)
        self.assertEqual(mapped.income_source_name, "Synthetic Alex")
        self.assertEqual(status_result["income"]["recurring_month_income"], Decimal("4000.00"))
        self.assertEqual(status_result["income"]["paycheck_overage"], Decimal("2000.00"))
        self.assertEqual(status_result["income"]["other_categorized_income"], Decimal("50.00"))
        self.assertEqual(
            status_result["income"]["adaptive_income_adjustment"],
            Decimal("2050.00"),
        )
        self.assertEqual(status_result["income"]["month_expected_income"], Decimal("6050.00"))

    async def test_monthly_forecast_separates_one_time_income_future_obligations_and_scenarios(self):
        temporary_category_id = uuid.uuid4()
        async with self.sessions() as db:
            account = await db.get(Account, self.account_id)
            account.current_balance = Decimal("10000.00")
            base_category = await db.get(Category, self.category_id)
            db.add(
                IncomeSource(
                    household_id=self.household_id,
                    name="Synthetic recurring income",
                    amount=Decimal("3500.00"),
                    cadence=PayCadence.semimonthly,
                )
            )
            db.add(
                Category(
                    id=temporary_category_id,
                    household_id=self.household_id,
                    group_id=base_category.group_id,
                    name="Synthetic temporary forecast cost",
                )
            )
            budget = Budget(
                household_id=self.household_id,
                month=date(2026, 9, 1),
                expected_income=Decimal("7000.00"),
                additional_income=Decimal("1700.00"),
                additional_income_label="Synthetic reimbursement",
            )
            db.add(budget)
            await db.flush()
            db.add_all(
                [
                    BudgetLine(
                        budget_id=budget.id,
                        category_id=self.category_id,
                        planned_amount=Decimal("500.00"),
                    ),
                    BudgetLine(
                        budget_id=budget.id,
                        category_id=self.other_category_id,
                        planned_amount=Decimal("1000.00"),
                    ),
                    BudgetLine(
                        budget_id=budget.id,
                        category_id=temporary_category_id,
                        planned_amount=Decimal("100.00"),
                        is_temporary=True,
                        known_cost=Decimal("125.00"),
                        expected_date=date(2026, 10, 20),
                    ),
                    PlannedObligation(
                        household_id=self.household_id,
                        name="Synthetic future vehicle payment",
                        amount=Decimal("710.00"),
                        cadence=ObligationCadence.monthly,
                        start_date=date(2026, 10, 1),
                        first_due_date=date(2026, 10, 15),
                        category_id=self.other_category_id,
                        account_id=self.account_id,
                    ),
                ]
            )
            october_budget = Budget(
                household_id=self.household_id,
                month=date(2026, 10, 1),
                expected_income=Decimal("7000.00"),
            )
            db.add(october_budget)
            await db.flush()
            db.add_all(
                [
                    BudgetLine(
                        budget_id=october_budget.id,
                        category_id=self.category_id,
                        planned_amount=Decimal("500.00"),
                    ),
                    BudgetLine(
                        budget_id=october_budget.id,
                        category_id=self.other_category_id,
                        planned_amount=Decimal("1000.00"),
                    ),
                ]
            )
            await db.commit()

            result = await build_budget_forecast(
                db,
                self.household_id,
                BudgetForecastRequest.model_validate(
                    {
                        "start_month": "2026-09",
                        "months": 2,
                        "starting_balance": {"account_id": str(self.account_id)},
                        "events": [
                            {
                                "month": "2026-10",
                                "amount": "-2160.00",
                                "label": "Synthetic installation",
                            },
                            {
                                "month": "2026-10",
                                "amount": "1000.00",
                                "label": "Synthetic rebate",
                            },
                        ],
                    }
                ),
            )
            september_status = await budgets_api.get_budget_status(
                date(2026, 9, 1), self.auth, db
            )
            october_status = await budgets_api.get_budget_status(
                date(2026, 10, 1), self.auth, db
            )

        september, october = result["rows"]
        self.assertEqual(september["recurring_income"], Decimal("7000.00"))
        self.assertEqual(september["one_time_income"], Decimal("1700.00"))
        self.assertEqual(september["recurring_obligations_due"], Decimal("0.00"))
        self.assertEqual(september["planned_discretionary_spending"], Decimal("790.00"))
        self.assertEqual(september["running_balance"], Decimal("17910.00"))
        self.assertEqual(october["one_time_income"], Decimal("0.00"))
        self.assertEqual(october["recurring_obligations_due"], Decimal("710.00"))
        self.assertEqual(october["one_time_event_total"], Decimal("-1160.00"))
        self.assertEqual(october["planned_discretionary_spending"], Decimal("915.00"))
        self.assertEqual(october["running_balance"], Decimal("22125.00"))
        self.assertIn(
            {
                "category_id": temporary_category_id,
                "amount": Decimal("125.00"),
                "temporary": True,
            },
            october["planned_categories"],
        )
        self.assertEqual(october["sources"]["one_time_events"], "user-provided scenario")
        self.assertEqual(
            october["sources"]["recurring_obligations_due"],
            "configured obligation",
        )
        self.assertEqual(september["sources"]["one_time_income"], "saved budget")
        self.assertEqual(september["sources"]["recorded_income"], "recorded")
        self.assertEqual(october["sources"]["running_balance"], "estimated")
        self.assertEqual(
            september_status["totals"]["future_recurring_obligations"],
            Decimal("710.00"),
        )
        self.assertEqual(
            september_status["totals"]["baseline_monthly_plan"],
            Decimal("1600.00"),
        )
        self.assertEqual(
            october_status["totals"]["due_this_month"], Decimal("710.00")
        )

    async def test_planned_obligation_api_persists_explicit_schedule_and_scopes_links(self):
        payload = PlannedObligationCreate(
            name="Synthetic vehicle payment",
            amount=Decimal("710.00"),
            cadence=ObligationCadence.monthly,
            start_date=date(2026, 10, 1),
            first_due_date=date(2026, 10, 15),
            end_date=date(2027, 9, 15),
            category_id=self.category_id,
            account_id=self.account_id,
            notes="Explicit fixture, not detected history",
        )
        async with self.sessions() as db:
            created = await obligations_api.create_obligation(
                payload, self.request, self.auth, db
            )
            listed = await obligations_api.list_obligations(
                include_inactive=False, auth=self.auth, db=db
            )
            updated = await obligations_api.update_obligation(
                created.id,
                PlannedObligationUpdate(is_active=False),
                self.request,
                self.auth,
                db,
            )
            active_after = await obligations_api.list_obligations(
                include_inactive=False, auth=self.auth, db=db
            )

        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].first_due_date, date(2026, 10, 15))
        self.assertEqual(listed[0].category_name, "Groceries")
        self.assertEqual(listed[0].account_name, "Synthetic checking")
        self.assertFalse(updated.is_active)
        self.assertEqual(active_after, [])

        viewer = SimpleNamespace(
            household_id=self.household_id,
            role="viewer",
            user=SimpleNamespace(id=self.user_id),
        )
        async with self.sessions() as db:
            with self.assertRaises(HTTPException) as viewer_failure:
                await obligations_api.create_obligation(
                    payload, self.request, viewer, db
                )
        self.assertEqual(viewer_failure.exception.status_code, 403)

        foreign_household_id = uuid.uuid4()
        foreign_category_id = uuid.uuid4()
        foreign_group_id = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=foreign_household_id, name="Other household"))
            await db.flush()
            db.add(
                CategoryGroup(
                    id=foreign_group_id,
                    household_id=foreign_household_id,
                    name="Other group",
                )
            )
            await db.flush()
            db.add(
                Category(
                    id=foreign_category_id,
                    household_id=foreign_household_id,
                    group_id=foreign_group_id,
                    name="Other category",
                )
            )
            await db.commit()
            with self.assertRaises(HTTPException) as scope_failure:
                await obligations_api.create_obligation(
                    payload.model_copy(update={"category_id": foreign_category_id}),
                    self.request,
                    self.auth,
                    db,
                )
        self.assertEqual(scope_failure.exception.status_code, 404)

    async def test_budget_forecast_rejects_out_of_range_events_and_foreign_accounts(self):
        foreign_household_id = uuid.uuid4()
        foreign_account_id = uuid.uuid4()
        async with self.sessions() as db:
            db.add(Household(id=foreign_household_id, name="Forecast outsider"))
            await db.flush()
            db.add(
                Account(
                    id=foreign_account_id,
                    household_id=foreign_household_id,
                    name="Foreign savings",
                    type=AccountType.savings,
                    kind=AccountKind.asset,
                    current_balance=Decimal("1000.00"),
                    is_manual=True,
                )
            )
            db.add(
                Budget(
                    household_id=self.household_id,
                    month=date(2026, 9, 1),
                    mode=BudgetMode.flex,
                    flex_amount=Decimal("500.00"),
                )
            )
            await db.commit()

            with self.assertRaises(HTTPException) as foreign_failure:
                await build_budget_forecast(
                    db,
                    self.household_id,
                    BudgetForecastRequest.model_validate(
                        {
                            "start_month": "2026-09",
                            "months": 2,
                            "starting_balance": {
                                "account_id": foreign_account_id,
                            },
                        }
                    ),
                )
            with self.assertRaises(HTTPException) as event_failure:
                await build_budget_forecast(
                    db,
                    self.household_id,
                    BudgetForecastRequest.model_validate(
                        {
                            "start_month": "2026-09",
                            "months": 2,
                            "starting_balance": {
                                "account_id": self.account_id,
                            },
                            "events": [
                                {
                                    "month": "2026-11",
                                    "amount": "10.00",
                                    "label": "Outside range",
                                }
                            ],
                        }
                    ),
                )

            legacy_flex_forecast = await build_budget_forecast(
                db,
                self.household_id,
                BudgetForecastRequest.model_validate(
                    {
                        "start_month": "2026-09",
                        "months": 1,
                        "starting_balance": {
                            "account_id": self.account_id,
                        },
                        "include_categories": [self.category_id],
                    }
                ),
            )

        self.assertEqual(foreign_failure.exception.status_code, 404)
        self.assertEqual(event_failure.exception.status_code, 422)
        self.assertEqual(legacy_flex_forecast["rows"][0]["planned_discretionary_spending"], Decimal("0.00"))

    async def test_forecast_uses_saved_income_when_paydays_cannot_be_counted(self):
        async with self.sessions() as db:
            account = await db.get(Account, self.account_id)
            account.current_balance = Decimal("1000.00")
            db.add_all(
                [
                    IncomeSource(
                        household_id=self.household_id,
                        name="Unanchored synthetic biweekly income",
                        amount=Decimal("3000.00"),
                        cadence=PayCadence.biweekly,
                        first_paid_on=None,
                    ),
                    Budget(
                        household_id=self.household_id,
                        month=date(2026, 9, 1),
                        expected_income=Decimal("7000.00"),
                    ),
                ]
            )
            await db.commit()

            result = await build_budget_forecast(
                db,
                self.household_id,
                BudgetForecastRequest.model_validate(
                    {
                        "start_month": "2026-09",
                        "months": 1,
                        "starting_balance": {"account_id": self.account_id},
                    }
                ),
            )

        row = result["rows"][0]
        self.assertEqual(row["recurring_income"], Decimal("7000.00"))
        self.assertEqual(row["expected_income"], Decimal("7000.00"))
        self.assertEqual(row["running_balance"], Decimal("8000.00"))
        self.assertEqual(row["sources"]["recurring_income"], "saved budget")
        self.assertEqual(row["sources"]["expected_income"], "saved budget")

    async def test_net_worth_change_identifies_a_new_manual_loan_as_recognition(self):
        loan_id = uuid.uuid4()
        async with self.sessions() as db:
            db.add(
                Account(
                    id=loan_id,
                    household_id=self.household_id,
                    connection_id=None,
                    provider_account_id=None,
                    name="Synthetic newly tracked loan",
                    type=AccountType.loan,
                    kind=AccountKind.liability,
                    current_balance=Decimal("-23000.00"),
                    is_manual=True,
                )
            )
            db.add_all(
                [
                    NetWorthSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 9, 1),
                        assets=Decimal("10000.00"),
                        liabilities=Decimal("0.00"),
                        net_worth=Decimal("10000.00"),
                    ),
                    NetWorthSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 9, 18),
                        assets=Decimal("10500.00"),
                        liabilities=Decimal("23000.00"),
                        net_worth=Decimal("-12500.00"),
                    ),
                ]
            )
            await db.flush()
            db.add_all(
                [
                    NetWorthAccountSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 9, 1),
                        account_id=self.account_id,
                        account_name="Synthetic checking",
                        kind=AccountKind.asset,
                        account_type=AccountType.checking,
                        balance=Decimal("10000.00"),
                        contribution=Decimal("10000.00"),
                        is_manual=False,
                        included=True,
                    ),
                    NetWorthAccountSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 9, 18),
                        account_id=self.account_id,
                        account_name="Synthetic checking",
                        kind=AccountKind.asset,
                        account_type=AccountType.checking,
                        balance=Decimal("10500.00"),
                        contribution=Decimal("10500.00"),
                        is_manual=False,
                        included=True,
                    ),
                    NetWorthAccountSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 9, 18),
                        account_id=loan_id,
                        account_name="Synthetic newly tracked loan",
                        kind=AccountKind.liability,
                        account_type=AccountType.loan,
                        balance=Decimal("-23000.00"),
                        contribution=Decimal("-23000.00"),
                        is_manual=True,
                        included=True,
                    ),
                ]
            )
            await db.commit()

            change = await build_net_worth_change(
                db,
                self.household_id,
                start=date(2026, 9, 1),
                end=date(2026, 9, 18),
            )

        self.assertTrue(change["breakdown_available"])
        self.assertEqual(change["summary"]["net_worth_change"], Decimal("-22500.00"))
        self.assertEqual(change["summary"]["recognition_change"], Decimal("-23000.00"))
        self.assertEqual(change["summary"]["manual_account_effect"], Decimal("-23000.00"))
        self.assertEqual(change["summary"]["sync_or_market_effect"], Decimal("500.00"))
        self.assertEqual(
            change["newly_included_accounts"][0]["account_name"],
            "Synthetic newly tracked loan",
        )

    async def test_net_worth_snapshot_records_idempotent_account_evidence(self):
        snapshot_date = date(2026, 9, 17)
        async with self.sessions() as db:
            account = await db.get(Account, self.account_id)
            account.current_balance = Decimal("10000.00")
            await record_net_worth_snapshot(db, self.household_id, snapshot_date)
            await db.commit()

            account.current_balance = Decimal("10500.00")
            await record_net_worth_snapshot(db, self.household_id, snapshot_date)
            await db.commit()

            aggregate = await db.scalar(
                select(NetWorthSnapshot).where(
                    NetWorthSnapshot.household_id == self.household_id,
                    NetWorthSnapshot.snapshot_date == snapshot_date,
                )
            )
            details = (
                await db.scalars(
                    select(NetWorthAccountSnapshot).where(
                        NetWorthAccountSnapshot.household_id == self.household_id,
                        NetWorthAccountSnapshot.snapshot_date == snapshot_date,
                    )
                )
            ).all()

        self.assertEqual(aggregate.net_worth, Decimal("10500.00"))
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0].contribution, Decimal("10500.00"))
        self.assertTrue(details[0].included)

    async def test_net_worth_change_is_honest_when_old_snapshots_lack_account_evidence(self):
        async with self.sessions() as db:
            db.add_all(
                [
                    NetWorthSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 8, 1),
                        assets=Decimal("10000.00"),
                        liabilities=Decimal("1000.00"),
                        net_worth=Decimal("9000.00"),
                    ),
                    NetWorthSnapshot(
                        household_id=self.household_id,
                        snapshot_date=date(2026, 9, 1),
                        assets=Decimal("11000.00"),
                        liabilities=Decimal("1500.00"),
                        net_worth=Decimal("9500.00"),
                    ),
                ]
            )
            await db.commit()
            change = await build_net_worth_change(
                db,
                self.household_id,
                start=date(2026, 8, 1),
                end=date(2026, 9, 1),
            )

        self.assertFalse(change["breakdown_available"])
        self.assertEqual(change["summary"]["net_worth_change"], Decimal("500.00"))
        self.assertIn("cannot be reconstructed", change["warning"])
