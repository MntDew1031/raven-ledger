"""Fresh Link preserves decisions; all provider responses and databases are disposable."""
import os
import importlib.util
import asyncio
import unittest
import uuid
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from alembic.migration import MigrationContext
from alembic.operations import Operations

from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import NullPool

from app.models import (Account, AccountKind, AccountType, Category, CategoryGroup,
                        Household, InstitutionConnection, Tag, Transaction, User)
from app.services import plaid_service


class Response:
    def __init__(self, payload):
        self.payload = payload

    def to_dict(self):
        return self.payload


class Provider:
    def __init__(self, account_id, transactions=(), removed=(), institution="institution-1"):
        self.account_id = account_id
        self.transactions = list(transactions)
        self.removed = list(removed)
        self.institution = institution

    def item_get(self, request):
        return Response({"item": {"institution_id": self.institution}})

    def accounts_get(self, request):
        return Response({"accounts": [{"account_id": self.account_id, "name": "Bank name",
            "type": "credit", "subtype": "credit card", "mask": "9019",
            "balances": {"current": D("50"), "iso_currency_code": "USD"}}]})

    def transactions_sync(self, request):
        return Response({"added": self.transactions, "modified": [],
            "removed": [{"transaction_id": identifier} for identifier in self.removed],
            "next_cursor": "after", "has_more": False})


def posted(identifier="new-transaction", **changes):
    return {"account_id": "new-account", "transaction_id": identifier,
        "name": "Synthetic Market", "merchant_name": "Synthetic Market",
        "amount": D("50"), "date": date(2026,10,2), "pending": False,
        "iso_currency_code": "USD", **changes}


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestReconnect(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.database_name = f"raven_reconnect_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.database_name}"'))
        self.engine = create_async_engine(supplied.set(database=self.database_name), poolclass=NullPool)
        self.addAsyncCleanup(self.cleanup)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.execute((Path(__file__).resolve().parents[2]/"database/schema.sql").read_text())
        self.household, self.user = uuid.uuid4(), uuid.uuid4()
        self.old, self.new, self.account = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        self.category, self.tag = uuid.uuid4(), uuid.uuid4()
        async with self.sessions() as db:
            db.add_all([Household(id=self.household, name="Synthetic reconnect"),
                User(id=self.user, email="synthetic@example.invalid", display_name="Synthetic", password_hash="unused")])
            await db.flush()
            group = CategoryGroup(household_id=self.household, name="Synthetic")
            db.add_all([group, InstitutionConnection(id=self.old, household_id=self.household,
                provider_item_id="old-item", encrypted_access_token="unused", institution_id="institution-1",
                institution_name="Synthetic bank", linked_by_user_id=self.user, cursor="before"),
                InstitutionConnection(id=self.new, household_id=self.household, provider_item_id="new-item",
                encrypted_access_token="unused", institution_id="institution-1", institution_name="Synthetic bank",
                linked_by_user_id=self.user)])
            await db.flush()
            db.add_all([Category(id=self.category, household_id=self.household, group_id=group.id, name="Human category"),
                Tag(id=self.tag, household_id=self.household, name="Human tag"),
                Account(id=self.account, household_id=self.household, connection_id=self.old,
                    provider_account_id="old-account", name="Human account name", institution_name="Synthetic bank",
                    mask="9019", type=AccountType.credit, kind=AccountKind.liability, owner_user_id=self.user,
                    statement_day=25, opening_balance=D("-10"), current_balance=D("-50"),
                    is_hidden=True, is_on_budget=False)])
            await db.commit()

    async def cleanup(self):
        await self.engine.dispose()
        assert self.database_name.startswith("raven_reconnect_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.database_name}" WITH (FORCE)'))
        await self.admin.dispose()

    async def transaction(self, **changes):
        async with self.sessions() as db:
            tag = await db.get(Tag, self.tag)
            row = Transaction(household_id=self.household, account_id=self.account,
                provider_transaction_id=changes.pop("provider_transaction_id", "old-transaction"),
                posted_date=changes.pop("posted_date", date(2026,10,2)),
                amount=changes.pop("amount", D("-50")), category_id=self.category,
                original_description="Synthetic Market", normalized_merchant="synthetic market",
                reviewed=True, notes="Keep human note", budget_month=date(2026,9,1),
                excluded_from_budget=True, is_transfer=True, paid_by_user_id=self.user, tags=[tag], **changes)
            db.add(row)
            await db.commit()
            return row.id

    async def sync(self, provider, connection=None):
        with patch.object(plaid_service, "plaid_client", return_value=provider), patch.object(plaid_service, "decrypt_secret", return_value="synthetic"):
            async with self.sessions() as db:
                row = await db.get(InstitutionConnection, connection or self.new)
                await plaid_service.sync_connection(db, row)

    async def test_fresh_link_keeps_account_and_all_transaction_decisions(self):
        identifier = await self.transaction()
        await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            account = await db.get(Account, self.account)
            self.assertEqual((account.connection_id, account.provider_account_id, account.name,
                              account.owner_user_id, account.statement_day, account.opening_balance),
                             (self.new, "new-account", "Human account name", self.user, 25, D("-10")))
            self.assertEqual((account.is_hidden, account.is_on_budget), (True, False))
            row = await db.scalar(select(Transaction).options(selectinload(Transaction.tags)).where(Transaction.id == identifier))
            self.assertEqual((row.provider_transaction_id, row.reviewed, row.category_id, row.budget_month,
                              row.notes, row.excluded_from_budget, row.is_transfer, [tag.id for tag in row.tags]),
                             ("new-transaction", True, self.category, date(2026,9,1), "Keep human note", True, True, [self.tag]))
            self.assertEqual(row.paid_by_user_id, self.user)
        await self.sync(Provider("old-account", [posted("old-transaction", account_id="old-account")]), self.old)
        await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.new)

    async def test_pending_promotes_in_place_and_preserves_split_ids(self):
        identifier = await self.transaction(pending=True, posted_date=date(2026,10,1), is_split=True)
        async with self.sessions() as db:
            tag = await db.get(Tag, self.tag)
            line = Transaction(household_id=self.household, account_id=self.account, parent_transaction_id=identifier,
                posted_date=date(2026,10,1), amount=D("-50"), category_id=self.category,
                original_description="Synthetic Market", reviewed=True, notes="Keep split allocation",
                budget_month=date(2026,8,1), tags=[tag], paid_by_user_id=self.user)
            db.add(line)
            await db.commit()
            line_id = line.id
        await self.sync(Provider("new-account", [posted(pending_transaction_id="new-pending", authorized_date=date(2026,10,1))]))
        async with self.sessions() as db:
            row = await db.get(Transaction, identifier)
            line = await db.scalar(select(Transaction).options(selectinload(Transaction.tags)).where(Transaction.id == line_id))
            self.assertFalse(row.pending)
            self.assertEqual((row.provider_transaction_id, row.reviewed, row.is_split), ("new-transaction", True, True))
            self.assertEqual((line.parent_transaction_id, line.notes, line.reviewed), (identifier, "Keep split allocation", True))
            self.assertEqual(line.posted_date, date(2026,10,2))
            self.assertEqual((line.budget_month, line.category_id, line.paid_by_user_id, [tag.id for tag in line.tags]),
                (date(2026,8,1), self.category, self.user, [self.tag]))
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 2)

    async def test_ambiguous_history_aborts_binding_and_cursor(self):
        await self.transaction()
        await self.transaction(provider_transaction_id="other-old")
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            account = await db.get(Account, self.account)
            self.assertEqual((account.connection_id, account.provider_account_id), (self.old, "old-account"))
            self.assertIsNone((await db.get(InstitutionConnection, self.new)).cursor)
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 2)

    async def test_equal_identical_purchases_preserve_both_rows_in_stable_order(self):
        identifiers = [await self.transaction(), await self.transaction(provider_transaction_id="second-old")]
        await self.sync(Provider("new-account", [posted("new-z"), posted("new-a")]))
        async with self.sessions() as db:
            rows = (await db.scalars(select(Transaction).order_by(Transaction.posted_date, Transaction.id))).all()
            self.assertEqual([row.id for row in rows], sorted(identifiers))
            self.assertEqual([row.provider_transaction_id for row in rows], ["new-a", "new-z"])
            self.assertTrue(all(row.reviewed and row.notes == "Keep human note" for row in rows))
        await self.sync(Provider("new-account", [posted("new-a"), posted("new-z")]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 2)

    async def test_equal_count_with_different_human_decisions_still_stops(self):
        await self.transaction()
        different = await self.transaction(provider_transaction_id="second-old")
        for field, value in (("notes", "Different human note"), ("reviewed", False),
                             ("category_id", None),
                             ("budget_month", date(2026, 8, 1)), ("is_transfer", False),
                             ("excluded_from_budget", False), ("paid_by_user_id", None),
                             ("amount_overridden", True), ("tags", [])):
            with self.subTest(field=field):
                async with self.sessions() as db:
                    row = await db.scalar(select(Transaction).options(selectinload(Transaction.tags)).where(Transaction.id == different))
                    original = getattr(row, field)
                    setattr(row, field, value)
                    await db.commit()
                with self.assertRaises(plaid_service.TransactionSyncConflict):
                    await self.sync(Provider("new-account", [posted("new-a"), posted("new-z")]))
                async with self.sessions() as db:
                    row = await db.scalar(select(Transaction).options(selectinload(Transaction.tags)).where(Transaction.id == different))
                    setattr(row, field, original)
                    await db.commit()
                    self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_identical_reviewed_purchases_keep_distinct_provenance_without_stalling(self):
        identifiers = [await self.transaction(categorization_source="rule"),
                       await self.transaction(provider_transaction_id="old-b", categorization_source="manual")]
        await self.sync(Provider("new-account", [posted("new-b"), posted("new-a")]))
        async with self.sessions() as db:
            rows = (await db.scalars(select(Transaction).order_by(Transaction.posted_date, Transaction.id))).all()
            self.assertEqual([row.id for row in rows], sorted(identifiers))
            self.assertEqual({row.id: row.categorization_source for row in rows},
                {identifiers[0]: "rule", identifiers[1]: "manual"})
            self.assertEqual([row.provider_transaction_id for row in rows], ["new-a", "new-b"])

    async def test_different_unreviewed_provenance_still_requires_review(self):
        identifiers = [await self.transaction(categorization_source="rule"),
                       await self.transaction(provider_transaction_id="old-b", categorization_source="manual")]
        async with self.sessions() as db:
            for identifier in identifiers:
                (await db.get(Transaction, identifier)).reviewed = False
            await db.commit()
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted("new-a"), posted("new-b")]))

    async def test_generic_bank_descriptor_does_not_merge_distinct_merchants(self):
        identifiers = [await self.transaction(merchant_name="Cafe A"),
                       await self.transaction(provider_transaction_id="old-b", merchant_name="Cafe B")]
        async with self.sessions() as db:
            for identifier in identifiers:
                (await db.get(Transaction, identifier)).original_description = "Card purchase"
            await db.commit()
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [
                posted("new-a", merchant_name="Cafe A", original_description="Card purchase"),
                posted("new-c", merchant_name="Cafe C", original_description="Card purchase")]))
        async with self.sessions() as db:
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)
            self.assertEqual({row.provider_transaction_id for row in (await db.scalars(select(Transaction))).all()},
                {"old-transaction", "old-b"})

    async def test_identical_enriched_merchant_groups_may_use_stable_original_descriptors(self):
        identifiers = [await self.transaction(merchant_name="Old enriched cafe"),
                       await self.transaction(provider_transaction_id="old-b", merchant_name="Old enriched cafe")]
        await self.sync(Provider("new-account", [
            posted("new-b", merchant_name="New enriched cafe", original_description="Synthetic Market"),
            posted("new-a", merchant_name="New enriched cafe", original_description="Synthetic Market")]))
        async with self.sessions() as db:
            self.assertEqual({row.id for row in (await db.scalars(select(Transaction))).all()}, set(identifiers))

    async def test_identical_split_purchases_keep_each_original_split_and_tag(self):
        identifiers = [await self.transaction(is_split=True), await self.transaction(provider_transaction_id="second-old", is_split=True)]
        async with self.sessions() as db:
            tag = await db.get(Tag, self.tag)
            lines = [Transaction(household_id=self.household, account_id=self.account,
                parent_transaction_id=identifier, posted_date=date(2026, 10, 2), amount=D("-50"),
                category_id=self.category, original_description="Synthetic split", reviewed=True,
                notes="Same child decision", tags=[tag]) for identifier in identifiers]
            db.add_all(lines)
            await db.commit()
            line_ids = {line.id for line in lines}
        await self.sync(Provider("new-account", [posted("new-z"), posted("new-a")]))
        async with self.sessions() as db:
            lines = (await db.scalars(select(Transaction).where(Transaction.parent_transaction_id.is_not(None))
                .options(selectinload(Transaction.tags)))).all()
            self.assertEqual({line.id for line in lines}, line_ids)
            self.assertEqual({line.parent_transaction_id for line in lines}, set(identifiers))
            self.assertTrue(all(line.reviewed and line.notes == "Same child decision" and
                [tag.id for tag in line.tags] == [self.tag] for line in lines))

    async def test_equal_count_with_different_split_decisions_still_stops(self):
        identifiers = [await self.transaction(is_split=True), await self.transaction(provider_transaction_id="second-old", is_split=True)]
        async with self.sessions() as db:
            for index, identifier in enumerate(identifiers):
                db.add(Transaction(household_id=self.household, account_id=self.account,
                    parent_transaction_id=identifier, posted_date=date(2026, 10, 2), amount=D("-50"),
                    category_id=self.category, original_description="Synthetic split", reviewed=True,
                    notes=f"Different split note {index}"))
            await db.commit()
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted("new-a"), posted("new-z")]))

    async def test_other_owners_same_mask_is_not_rebound(self):
        async with self.sessions() as db:
            other = User(email="other@example.invalid", display_name="Other", password_hash="unused")
            db.add(other)
            await db.flush()
            (await db.get(Account, self.account)).owner_user_id = other.id
            await db.commit()
        await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 2)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_known_duplicate_accounts_are_not_merged_on_existing_sync(self):
        await self.transaction()
        async with self.sessions() as db:
            db.add(Account(household_id=self.household, connection_id=self.new, provider_account_id="new-account",
                name="Existing duplicate", type=AccountType.credit, kind=AccountKind.liability, mask="9019"))
            (await db.get(InstitutionConnection, self.new)).cursor = "existing"
            await db.commit()
        await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 2)
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 2)

    async def test_corrected_amount_stops_reconnect_without_creating_a_second_charge(self):
        await self.transaction(amount=D("-45"), amount_overridden=True)
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_async_initial_history_preserves_decisions_on_a_later_sync(self):
        identifier = await self.transaction()
        await self.sync(Provider("new-account"))
        async with self.sessions() as db:
            self.assertEqual((await db.get(Transaction, identifier)).reconnect_connection_id, self.new)
        await self.sync(Provider("new-account", [posted()]))
        await self.sync(Provider("new-account", [posted("separate-genuine-charge")]))
        async with self.sessions() as db:
            row = await db.get(Transaction, identifier)
            self.assertEqual((row.provider_transaction_id, row.reviewed, row.reconnect_connection_id), ("new-transaction", True, None))
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 2)

    async def test_resolved_pending_identity_does_not_claim_unresolved_history_on_later_update(self):
        first = await self.transaction(pending=True, posted_date=date(2026, 10, 1))
        second = await self.transaction(provider_transaction_id="old-b", posted_date=date(2026, 10, 2))
        await self.sync(Provider("new-account", [posted("new-a", pending=True, date=date(2026, 10, 1))]))
        await self.sync(Provider("new-account", [posted("new-a", date=date(2026, 10, 2))]))
        async with self.sessions() as db:
            rows = {row.id: row for row in (await db.scalars(select(Transaction))).all()}
            self.assertEqual(set(rows), {first, second})
            self.assertEqual((rows[first].provider_transaction_id, rows[first].pending, rows[first].reviewed),
                ("new-a", False, True))
            self.assertEqual((rows[second].provider_transaction_id, rows[second].reconnect_connection_id),
                ("old-b", self.new))

    async def test_resolved_pending_lineage_is_reserved_before_unresolved_fingerprints(self):
        first = await self.transaction(pending=True, posted_date=date(2026, 10, 1))
        second = await self.transaction(provider_transaction_id="old-b", posted_date=date(2026, 10, 2))
        await self.sync(Provider("new-account", [posted("new-a", pending=True, date=date(2026, 10, 1))]))
        await self.sync(Provider("new-account", [posted("new-posted", pending_transaction_id="new-a")]))
        async with self.sessions() as db:
            rows = {row.id: row for row in (await db.scalars(select(Transaction))).all()}
            self.assertEqual(set(rows), {first, second})
            self.assertEqual((rows[first].provider_transaction_id, rows[first].pending_provider_transaction_id,
                              rows[first].pending, rows[first].reviewed), ("new-posted", "new-a", False, True))
            self.assertEqual(rows[second].provider_transaction_id, "old-b")

    async def test_pending_and_posted_in_same_initial_update_promote_one_root(self):
        identifier = await self.transaction(pending=True, posted_date=date(2026,10,1))
        await self.sync(Provider("new-account", [posted("new-pending", pending=True, date=date(2026,10,1)),
            posted(pending_transaction_id="new-pending", authorized_date=date(2026,10,1))]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            row = await db.get(Transaction, identifier)
            self.assertEqual((row.provider_transaction_id, row.pending, row.reviewed), ("new-transaction", False, True))

    async def test_changed_pending_amount_stops_instead_of_counting_both_versions(self):
        await self.transaction(pending=True, posted_date=date(2026,10,1), amount=D("-45"))
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted(authorized_date=date(2026,10,1))]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_changed_pending_split_amount_stops_with_split_error(self):
        await self.transaction(pending=True, posted_date=date(2026,10,1), amount=D("-45"), is_split=True)
        with self.assertRaises(plaid_service.SplitAmountChanged):
            await self.sync(Provider("new-account", [posted(authorized_date=date(2026,10,1))]))

    async def test_transaction_currency_conflict_cannot_donate_a_decision(self):
        await self.transaction(currency="EUR")
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_stable_bank_descriptor_matches_different_enriched_names(self):
        identifier = await self.transaction(merchant_name="Old synthetic enrichment")
        await self.sync(Provider("new-account", [posted(merchant_name="New synthetic enrichment",
            original_description="SYNTHETIC MARKET #301")]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            row = await db.get(Transaction, identifier)
            self.assertEqual((row.provider_transaction_id, row.reviewed, row.notes),
                ("new-transaction", True, "Keep human note"))

    async def test_known_provider_identity_is_reserved_before_fingerprint_matching_in_both_orders(self):
        await self.transaction()
        for items in ([posted(), posted("old-transaction")], [posted("old-transaction"), posted()]):
            with self.subTest(items=[item["transaction_id"] for item in items]):
                with self.assertRaises(plaid_service.TransactionSyncConflict):
                    await self.sync(Provider("new-account", items))
                async with self.sessions() as db:
                    self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
                    self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_older_pending_without_authorization_evidence_stops(self):
        await self.transaction(pending=True, posted_date=date(2026,9,27))
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)

    async def test_older_pending_with_changed_amount_also_stops(self):
        await self.transaction(pending=True, posted_date=date(2026,9,27), amount=D("-45"))
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted()]))

    async def test_retained_identity_does_not_override_currency_guard(self):
        await self.transaction(currency="EUR")
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted("old-transaction")]))

    async def test_older_pending_with_matching_authorization_date_promotes(self):
        identifier = await self.transaction(pending=True, posted_date=date(2026,9,27))
        await self.sync(Provider("new-account", [posted(authorized_date=date(2026,9,27))]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            row = await db.get(Transaction, identifier)
            self.assertEqual((row.provider_transaction_id, row.reviewed, row.pending), ("new-transaction", True, False))

    async def test_same_mask_at_other_institution_is_not_rebound(self):
        async with self.sessions() as db:
            (await db.get(InstitutionConnection, self.old)).institution_id = "different-institution"
            await db.commit()
        await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 2)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_ambiguous_account_identity_stops_before_history(self):
        async with self.sessions() as db:
            db.add(Account(household_id=self.household, connection_id=self.old,
                provider_account_id="second-old-account", name="Same last digits", institution_name="Synthetic bank",
                mask="9019", type=AccountType.credit, kind=AccountKind.liability, owner_user_id=self.user))
            await db.commit()
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted()]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 0)
            self.assertIsNone((await db.get(InstitutionConnection, self.new)).cursor)

    async def test_duplicate_incoming_fingerprint_does_not_reuse_one_human_decision_twice(self):
        await self.transaction()
        with self.assertRaises(plaid_service.TransactionSyncConflict):
            await self.sync(Provider("new-account", [posted(), posted("second-new")]))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.old)

    async def test_retired_feed_still_updates_its_other_account(self):
        await self.transaction()
        await self.sync(Provider("new-account", [posted()]))
        provider = Provider("old-account", [posted("old-transaction", account_id="old-account"),
            posted("billpay-transaction", account_id="billpay", amount=D("-25"))])
        accounts_get = provider.accounts_get
        def accounts(request):
            payload = accounts_get(request).to_dict()
            payload["accounts"].append({"account_id": "billpay", "name": "BillPay", "type": "depository",
                "subtype": "checking", "mask": "3330", "balances": {"current": D("25"), "iso_currency_code": "USD"}})
            return Response(payload)
        provider.accounts_get = accounts
        await self.sync(provider, self.old)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 2)
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 2)
            self.assertEqual((await db.get(Account, self.account)).connection_id, self.new)

    async def test_reauthentication_stops_background_sync_until_update_mode_completes(self):
        async with self.sessions() as db:
            (await db.get(InstitutionConnection, self.old)).error_code = "ITEM_LOGIN_REQUIRED"
            await db.commit()
        provider = Provider("old-account")
        with patch.object(provider, "accounts_get") as accounts:
            with self.assertRaises(plaid_service.ReauthenticationRequired):
                await self.sync(provider, self.old)
            accounts.assert_not_called()

    async def test_concurrent_fresh_items_do_not_duplicate_or_deadlock(self):
        await self.transaction()
        second = uuid.uuid4()
        async with self.sessions() as db:
            db.add(InstitutionConnection(id=second, household_id=self.household, provider_item_id="second-item",
                encrypted_access_token="second-access", institution_name="Synthetic bank", linked_by_user_id=self.user))
            (await db.get(InstitutionConnection, self.old)).institution_id = None
            fresh = await db.get(InstitutionConnection, self.new)
            fresh.institution_id = None
            fresh.encrypted_access_token = "first-access"
            await db.commit()
        providers = {"first-access": Provider("new-account", [posted()]),
            "second-access": Provider("second-account", [posted("second-transaction", account_id="second-account")])}
        class Routing:
            def item_get(self, request):
                return Response({"item": {"institution_id": "institution-1"}})
            def accounts_get(self, request):
                return providers[request.to_dict()["access_token"]].accounts_get(request)
            def transactions_sync(self, request):
                return providers[request.to_dict()["access_token"]].transactions_sync(request)
        async def sync(identifier):
            async with self.sessions() as db:
                await plaid_service.sync_connection(db, await db.get(InstitutionConnection, identifier))
        with patch.object(plaid_service, "plaid_client", return_value=Routing()), patch.object(plaid_service, "decrypt_secret", side_effect=lambda value: value):
            await asyncio.wait_for(asyncio.gather(sync(self.new), sync(second)), timeout=8)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count(Account.id))), 1)
            self.assertEqual(await db.scalar(select(func.count(Transaction.id))), 1)
            self.assertTrue(await db.scalar(select(Transaction.reviewed)))

    async def test_migration_is_idempotent_on_fresh_and_upgrade_schema(self):
        path = Path(__file__).resolve().parents[1]/"migrations/versions/20261029_01_retired_bank_accounts.py"
        spec = importlib.util.spec_from_file_location("reconnect_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        async with self.engine.begin() as connection:
            def upgrade(sync):
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
            await connection.run_sync(upgrade)
            await connection.run_sync(upgrade)
            await connection.execute(text("DROP TABLE retired_bank_accounts"))
            await connection.execute(text("ALTER TABLE transactions DROP COLUMN reconnect_connection_id"))
            await connection.run_sync(upgrade)
            await connection.run_sync(upgrade)
            self.assertEqual(await connection.scalar(text("SELECT count(*) FROM pg_constraint WHERE conrelid='retired_bank_accounts'::regclass AND contype='f'")), 3)
