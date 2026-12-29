"""Inventory reads only explicit non-credential fields from disposable PostgreSQL."""
import json
import os
from pathlib import Path
import unittest
import uuid

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import Account, AccountKind, AccountType, Household, InstitutionConnection, User
from app.scripts.inventory_bank_connections import inventory, render_table


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestOperatorInventory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.name = f"raven_inventory_test_{uuid.uuid4().hex}"
        self.admin = create_async_engine(supplied, isolation_level="AUTOCOMMIT", poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.name}"'))
        self.engine = create_async_engine(supplied.set(database=self.name), poolclass=NullPool)
        self.addAsyncCleanup(self.cleanup)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.execute((Path(__file__).resolve().parents[2] / "database/schema.sql").read_text())
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.household = uuid.uuid4()
        self.card = uuid.uuid4()

    async def cleanup(self):
        await self.engine.dispose()
        assert self.name.startswith("raven_inventory_test_")
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.name}" WITH (FORCE)'))
        await self.admin.dispose()

    async def test_inventory_includes_hidden_accounts_and_records_owners_without_tokens(self):
        async with self.sessions() as db:
            home = Household(id=self.household, name="Synthetic inventory")
            other = Household(name="Other synthetic household")
            alex = User(email="alex@example.com", display_name="Alex", password_hash="unused")
            jordan = User(email="jordan@example.com", display_name="Jordan", password_hash="unused")
            db.add_all([home, other, alex, jordan])
            await db.flush()
            a = InstitutionConnection(household_id=home.id, provider_item_id="synthetic-chase-a", institution_name="Chase",
                encrypted_access_token="DO-NOT-PRINT-TOKEN", linked_by_user_id=alex.id)
            b = InstitutionConnection(household_id=home.id, provider_item_id="synthetic-chase-b", institution_name="Chase",
                encrypted_access_token="DO-NOT-PRINT-TOKEN", linked_by_user_id=jordan.id,
                status="error", error_code="ITEM_LOGIN_REQUIRED")
            elsewhere = InstitutionConnection(household_id=other.id, provider_item_id="other-item",
                institution_name="Other bank", encrypted_access_token="DO-NOT-PRINT-TOKEN")
            db.add_all([a, b, elsewhere])
            await db.flush()
            db.add_all([Account(id=self.card, household_id=home.id, connection_id=a.id, name="Alex card", mask="1111",
                type=AccountType.credit, kind=AccountKind.liability, owner_user_id=alex.id, is_hidden=True),
                Account(household_id=home.id, connection_id=b.id, name="Jordan card", mask="2222",
                type=AccountType.credit, kind=AccountKind.liability, owner_user_id=jordan.id)])
            await db.commit()
        async with self.sessions() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            report = await inventory(db, account_id=self.card)
        assert report["raven_connection_count"] == 2
        assert report["plaid_trial_slots_used"] is None
        assessment = report["ownership_assessments"][0]
        assert assessment["recorded_owners_are_distinct"] is True
        assert assessment["overlapping_mask_type_currency"] is False
        output = json.dumps(report, default=str) + render_table(report)
        assert "DO-NOT-PRINT-TOKEN" not in output
        assert "encrypted_access_token" not in output
        assert "other-item" not in output
        assert "Alex card" in output and "hidden" in output
        assert "Jordan" in output and "ITEM_LOGIN_REQUIRED" in output
        assert "item/remove does not reclaim" in output

    async def test_unknown_account_and_sandbox_are_refused(self):
        async with self.sessions() as db:
            sandbox = Household(name="Synthetic sandbox", is_sandbox=True)
            db.add(sandbox)
            await db.commit()
            with self.assertRaises(ValueError):
                await inventory(db, household_id=sandbox.id)
            with self.assertRaises(ValueError):
                await inventory(db, account_id=uuid.uuid4())
