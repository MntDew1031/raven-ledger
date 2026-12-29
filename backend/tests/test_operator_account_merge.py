"""Operator repair is planned without writes, atomic, idempotent and reversible."""
import argparse
from datetime import date, datetime, timezone
from decimal import Decimal as D
import hashlib
import os
from pathlib import Path
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import uuid

from sqlalchemy import event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import (Account, AccountKind, AccountType, Category, CategoryGroup, Household,
                        InstitutionConnection, Tag, Transaction, User, transaction_tags)
from app.scripts import merge_reconnected_accounts as merge


@unittest.skipUnless(os.environ.get("RAVEN_TEST_DATABASE_URL"), "requires disposable PostgreSQL")
class TestOperatorMerge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        supplied = make_url(os.environ["RAVEN_TEST_DATABASE_URL"])
        self.name = "raven_operator_merge_"+uuid.uuid4().hex
        self.admin = create_async_engine(supplied,isolation_level="AUTOCOMMIT",poolclass=NullPool)
        async with self.admin.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{self.name}"'))
        self.engine = create_async_engine(supplied.set(database=self.name),poolclass=NullPool)
        self.sessions = async_sessionmaker(self.engine,expire_on_commit=False)
        self.directory = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self.cleanup)
        version_patch = patch.object(merge,"VERSION","1.82.2")
        version_patch.start()
        self.addCleanup(version_patch.stop)
        async with self.engine.begin() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.execute((Path(__file__).resolve().parents[2]/"database/schema.sql").read_text())
            await connection.execute(text("CREATE TABLE future_reference (id UUID PRIMARY KEY, household_id UUID NOT NULL, account_id UUID REFERENCES accounts(id), transaction_id UUID REFERENCES transactions(id), note TEXT)"))
        self.home,self.user,self.old_connection,self.new_connection=[uuid.uuid4() for _ in range(4)]
        self.old_card,self.new_card,self.old_bill,self.new_bill=[uuid.uuid4() for _ in range(4)]
        self.old_cat,self.new_cat,self.housing=[uuid.uuid4() for _ in range(3)]
        self.old_ids,self.new_ids=[],[]
        self.old_only=[]
        self.tag_a,self.tag_b=uuid.uuid4(),uuid.uuid4()
        self.future_id=uuid.uuid4()
        async with self.sessions() as db:
            db.add_all([Household(id=self.home,name="Synthetic operator"),User(id=self.user,email="operator@example.com",display_name="Synthetic",password_hash="unused")])
            await db.flush()
            group=CategoryGroup(household_id=self.home,name="Synthetic spending")
            db.add(group)
            db.add_all([InstitutionConnection(id=self.old_connection,household_id=self.home,provider_item_id="old-item",institution_id="institution",institution_name="Synthetic bank",encrypted_access_token="not-a-real-credential",linked_by_user_id=self.user),
                        InstitutionConnection(id=self.new_connection,household_id=self.home,provider_item_id="new-item",institution_id="institution",institution_name="Synthetic bank",encrypted_access_token="not-a-real-credential",linked_by_user_id=self.user)])
            await db.flush()
            db.add_all([Category(id=self.old_cat,household_id=self.home,group_id=group.id,name="Old category"),
                        Category(id=self.new_cat,household_id=self.home,group_id=group.id,name="New category"),
                        Category(id=self.housing,household_id=self.home,group_id=group.id,name="Housing",budget_month_offset=-1),
                        Tag(id=self.tag_a,household_id=self.home,name="Old tag"),Tag(id=self.tag_b,household_id=self.home,name="New tag")])
            await db.flush()
            for identity,connection,provider,kind,account_type,mask,hidden in [
                (self.old_card,self.old_connection,"old-card",AccountKind.liability,AccountType.credit,"9019",True),
                (self.new_card,self.new_connection,"new-card",AccountKind.liability,AccountType.credit,"9019",False),
                (self.old_bill,self.old_connection,"old-bill",AccountKind.asset,AccountType.checking,"3330",False),
                (self.new_bill,self.new_connection,"new-bill",AccountKind.asset,AccountType.checking,"3330",False),
            ]:
                db.add(Account(id=identity,household_id=self.home,connection_id=connection,provider_account_id=provider,
                    name="Synthetic "+mask,kind=kind,type=account_type,mask=mask,is_hidden=hidden,owner_user_id=self.user,
                    statement_day=25 if identity==self.new_card else None,payment_category_id=self.old_cat if identity==self.new_card else None,
                    current_balance=D("-200") if kind==AccountKind.liability else D("0")))
            await db.flush()
            for index,(month,amount) in enumerate([(7,10),(8,20),(9,30),(9,40),(9,50),(10,60),(10,70)]):
                old,new=uuid.uuid4(),uuid.uuid4()
                self.old_ids.append(old)
                self.new_ids.append(new)
                for account,identity,category,reviewed in [(self.old_card,old,self.old_cat,index!=1),(self.new_card,new,self.new_cat,index==1)]:
                    db.add(Transaction(id=identity,household_id=self.home,account_id=account,category_id=category,
                        provider_transaction_id=("old-" if account==self.old_card else "new-")+str(index),amount=-D(amount),posted_date=date(2026,month,index+1),
                        original_description=f"Synthetic merchant {index}",merchant_name=f"Synthetic merchant {index}",reviewed=reviewed,
                        notes="New-only note" if account==self.new_card and index==0 else None))
            self.rent_old,self.rent_new=uuid.uuid4(),uuid.uuid4()
            for account,identity,assignment in [(self.old_card,self.rent_old,date(2026,7,1)),(self.new_card,self.rent_new,None)]:
                db.add(Transaction(id=identity,household_id=self.home,account_id=account,category_id=self.housing,amount=D("-100"),posted_date=date(2026,8,3),
                    budget_month=assignment,provider_transaction_id="rent-"+str(identity),original_description="Synthetic rent",reviewed=account==self.old_card))
            for index in range(137):
                identity=uuid.uuid4()
                self.old_only.append(identity)
                db.add(Transaction(id=identity,household_id=self.home,account_id=self.old_card,category_id=self.old_cat,amount=D("-1"),posted_date=date(2026,6,1),
                    provider_transaction_id=f"old-only-{index}",original_description=f"Synthetic older history {index}",reviewed=True))
            self.bill_old_tx,self.bill_new_tx,self.genuine_new=uuid.uuid4(),uuid.uuid4(),uuid.uuid4()
            for account,identity in [(self.old_bill,self.bill_old_tx),(self.new_bill,self.bill_new_tx)]:
                db.add(Transaction(id=identity,household_id=self.home,account_id=account,amount=D("-100"),posted_date=date(2026,10,4),is_transfer=True,
                    provider_transaction_id="bill-"+str(identity),original_description="Synthetic card transfer",reviewed=account==self.old_bill))
            db.add(Transaction(id=self.genuine_new,household_id=self.home,account_id=self.new_bill,amount=D("5"),posted_date=date(2026,10,26),
                provider_transaction_id="genuine-new",original_description="Synthetic new-only deposit",reviewed=True))
            await db.flush()
            await db.execute(transaction_tags.insert(),[{"transaction_id":self.old_ids[0],"tag_id":self.tag_a},{"transaction_id":self.new_ids[0],"tag_id":self.tag_a},{"transaction_id":self.new_ids[0],"tag_id":self.tag_b}])
            await db.execute(text("INSERT INTO future_reference VALUES (:id,:home,:account,:tx,'new-only reference')"),{"id":self.future_id,"home":self.home,"account":self.new_card,"tx":self.new_ids[0]})
            await db.commit()
        self.pairs=[(str(self.old_card),str(self.new_card)),(str(self.old_bill),str(self.new_bill))]
        self.allowed=list(map(str,self.old_ids))
        self.expected={"2026-07-01":D("110"),"2026-08-01":D("20"),"2026-09-01":D("120"),"2026-10-01":D("130")}
        self.path=Path(self.directory.name)/"journal.json"

    async def cleanup(self):
        self.directory.cleanup()
        await self.engine.dispose()
        async with self.admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE "{self.name}" WITH (FORCE)'))
        await self.admin.dispose()

    async def snapshot(self):
        async with self.sessions() as db:
            schema=await merge.catalog(db)
            return await merge.context(db,schema,self.pairs)

    async def plan(self, policies=None):
        async with self.sessions() as db,db.begin():
            return await merge.build_plan(db,self.pairs,self.allowed,self.expected,account_policies=policies)

    async def snapshot_policy_fixture(self):
        policies={"keep_old_owner":[str(self.old_card),str(self.old_bill)],
                  "keep_old_on_budget":[str(self.old_bill)],"resolve_snapshots":[]}
        self.snapshot_ids={}
        async with self.sessions() as db,db.begin():
            for identity in (self.old_card,self.old_bill):
                (await db.get(Account,identity)).owner_user_id=None
            (await db.get(Account,self.old_bill)).is_on_budget=False
            for day in range(26,30):
                when=date(2026,10,day)
                for old,new,kind,account_type in [(self.old_card,self.new_card,"liability","credit"),(self.old_bill,self.new_bill,"asset","checking")]:
                    policies["resolve_snapshots"].append(str(old)+"="+when.isoformat())
                    for identity in (old,new):
                        row_id=uuid.uuid4()
                        self.snapshot_ids[(identity,day)]=row_id
                        included=kind=="asset" or identity==new
                        balance=D("0") if kind=="asset" else (-D(day) if included else D("-2000"))
                        contribution=balance
                        await db.execute(text("INSERT INTO net_worth_account_snapshots (id,household_id,snapshot_date,account_id,account_name,kind,account_type,balance,contribution,is_manual,included) VALUES (:id,:home,:day,:account,:name,:kind,:type,:balance,:contribution,false,:included)"),
                            {"id":row_id,"home":self.home,"day":when,"account":identity,"name":"Synthetic "+kind,"kind":kind,"type":account_type,"balance":balance,"contribution":contribution,"included":included})
                await db.execute(text("INSERT INTO net_worth_snapshots (household_id,snapshot_date,assets,liabilities,net_worth) VALUES (:home,:day,0,:liabilities,:net)"),
                                 {"home":self.home,"day":when,"liabilities":D(day),"net":-D(day)})
            self.earlier_snapshot=uuid.uuid4()
            await db.execute(text("INSERT INTO net_worth_account_snapshots (id,household_id,snapshot_date,account_id,account_name,kind,account_type,balance,contribution,is_manual,included) VALUES (:id,:home,'2026-09-01',:account,'Earlier card','liability','credit',-150,-150,false,true)"),
                             {"id":self.earlier_snapshot,"home":self.home,"account":self.old_card})
        return policies

    async def full_database_state(self):
        async with self.sessions() as db:
            tables=(await db.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename"))).scalars().all()
            return {table:sorted((merge.dumps(row) for row in await merge.read_rows(db,"public."+table))) for table in tables}

    async def apply(self,plan,path=None):
        with patch.object(merge,"VERSION","1.82.2"),patch.object(merge,"validate_backup"):
            async with self.sessions() as db,db.begin():
                await merge.apply_plan(db,plan,path=path or self.path,reviewed_plan=plan["digest"],verified_backup="fixture")

    async def test_realistic_dry_run_apply_repeat_and_exact_rollback(self):
        before=await self.snapshot()
        plan=await self.plan()
        self.assertEqual(plan["conflicts"],[])
        self.assertEqual(await self.snapshot(),before)
        self.assertEqual([row["matched_roots"] for row in plan["pair_stats"]],[8,1])
        await self.apply(plan)
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
        self.assertNotIn("not-a-real-credential",self.path.read_text())
        async with self.sessions() as db:
            old=await db.get(Account,self.old_card)
            self.assertFalse(old.is_hidden)
            self.assertEqual(old.provider_account_id,"new-card")
            self.assertEqual((old.statement_day,old.payment_category_id),(25,self.old_cat))
            self.assertIsNone(await db.get(Account,self.new_card))
            self.assertIsNone(await db.get(Account,self.new_bill))
            self.assertEqual((await db.get(Transaction,self.old_ids[0])).notes,"New-only note")
            self.assertTrue((await db.get(Transaction,self.old_ids[1])).reviewed)
            self.assertEqual((await db.get(Transaction,self.rent_old)).budget_month,date(2026,7,1))
            self.assertEqual((await db.get(Transaction,self.genuine_new)).account_id,self.old_bill)
            self.assertEqual((await db.execute(select(Transaction.id).where(Transaction.id.in_(self.old_only)))).scalars().all().__len__(),137)
            self.assertEqual(set((await db.execute(select(transaction_tags.c.tag_id).where(transaction_tags.c.transaction_id==self.old_ids[0]))).scalars()),{self.tag_a,self.tag_b})
            ref=(await db.execute(text("SELECT account_id,transaction_id FROM future_reference"))).one()
            self.assertEqual(tuple(ref),(self.old_card,self.old_ids[0]))
            await merge.verify_plan_state(db,merge.loads(self.path.read_text()),"after")
        args=argparse.Namespace(old=[p[0] for p in self.pairs],new=[p[1] for p in self.pairs],journal=str(self.path),rollback=None,apply=True)
        with patch.object(merge,"SessionLocal",self.sessions):
            result=await merge.run(args)
        self.assertEqual((result["status"],result["changed_rows"]),("already_applied",0))
        async with self.sessions() as db,db.begin():
            await db.execute(text("SELECT id FROM households WHERE id=:id FOR UPDATE"),{"id":self.home})
            await merge.rollback_plan(db,merge.loads(self.path.read_text()))
        self.assertEqual(await self.snapshot(),before)

    async def test_unapproved_category_and_wrong_expected_drop_stop_without_writes(self):
        before=await self.snapshot()
        async with self.sessions() as db,db.begin():
            plan=await merge.build_plan(db,self.pairs,[],{"2026-07-01":D("999")})
            self.assertTrue(any("category conflict" in c for c in plan["conflicts"]))
            self.assertTrue(any("spending drop" in c for c in plan["conflicts"]))
            with patch.object(merge,"VERSION","1.82.2"),self.assertRaises(merge.MergeConflict):
                await merge.apply_plan(db,plan,path=self.path,reviewed_plan=plan["digest"],verified_backup="unused")
        self.assertEqual(await self.snapshot(),before)
        self.assertFalse(self.path.exists())

    async def test_journal_failure_and_version_or_backup_gates_do_not_modify_rows(self):
        before=await self.snapshot()
        plan=await self.plan()
        for version,validation,path in [("1.82.0",None,self.path),("1.82.2",merge.MergeConflict("unverified"),self.path),("1.82.2",None,Path(self.directory.name)/"absent"/"journal.json")]:
            with patch.object(merge,"VERSION",version),patch.object(merge,"validate_backup",side_effect=validation):
                with self.assertRaises((merge.MergeConflict,OSError)):
                    async with self.sessions() as db,db.begin():
                        await merge.apply_plan(db,plan,path=path,reviewed_plan=plan["digest"],verified_backup="fixture")
            self.assertEqual(await self.snapshot(),before)

    async def test_journal_overrides_inherited_permissions_before_writing_any_payload(self):
        plan=await self.plan()
        real_open,real_fchmod,real_dumps=os.open,os.fchmod,merge.dumps
        encoded=[]
        def inherited_open(path,flags,mode):
            descriptor=real_open(path,flags,mode)
            real_fchmod(descriptor,0o770)
            return descriptor
        def checked_payload(value):
            if isinstance(value,dict) and "prepared_at" in value:
                self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
                self.assertEqual(self.path.stat().st_size,0)
                encoded.append(True)
            return real_dumps(value)
        with patch.object(merge.os,"open",side_effect=inherited_open),patch.object(merge,"dumps",side_effect=checked_payload):
            merge.write_journal(self.path,plan)
        self.assertEqual(encoded,[True])
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
        merge.validate_journal(merge.loads(self.path.read_text()))

    async def test_failed_or_ineffective_journal_chmod_stops_before_database_changes_or_payload(self):
        plan=await self.plan()
        before=await self.full_database_state()
        real_open,real_fchmod=os.open,os.fchmod
        def inherited_open(path,flags,mode):
            descriptor=real_open(path,flags,mode)
            real_fchmod(descriptor,0o770)
            return descriptor
        for failure in (OSError("synthetic permission denial"),None):
            with self.subTest(failure=failure):
                with patch.object(merge.os,"open",side_effect=inherited_open), \
                     patch.object(merge.os,"fchmod",side_effect=failure):
                    with self.assertRaises((OSError,merge.MergeConflict)):
                        await self.apply(plan)
                self.assertEqual(self.path.read_bytes(),b"")
                self.assertEqual(await self.full_database_state(),before)
                self.path.unlink()

    async def test_rollback_refuses_a_later_edit(self):
        plan=await self.plan()
        await self.apply(plan)
        async with self.sessions() as db,db.begin():
            row=await db.get(Transaction,self.old_ids[0])
            row.notes="Later human edit"
        async with self.sessions() as db,db.begin():
            with self.assertRaises(merge.MergeConflict):
                await merge.rollback_plan(db,merge.loads(self.path.read_text()))
        async with self.sessions() as db:
            self.assertEqual((await db.get(Transaction,self.old_ids[0])).notes,"Later human edit")

    async def test_dry_run_uses_no_data_mutation_statements(self):
        policies=await self.snapshot_policy_fixture()
        statements=[]
        def capture(_connection,_cursor,statement,*_args):
            statements.append(statement)
        event.listen(self.engine.sync_engine,"before_cursor_execute",capture)
        try:
            await self.plan()
            await self.plan(policies)
        finally:
            event.remove(self.engine.sync_engine,"before_cursor_execute",capture)
        self.assertTrue(statements)
        self.assertLessEqual({s.lstrip().split()[0].upper() for s in statements},{"SELECT","LOCK","WITH"})
        self.assertFalse(any(re.search(r"\b(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER)\b",s.replace("FOR UPDATE",""),re.I) for s in statements))

    async def test_unexpected_notes_and_unique_foreign_reference_conflicts_stop(self):
        async with self.sessions() as db,db.begin():
            old=await db.get(Transaction,self.old_ids[0])
            old.notes="Existing different note"
            await db.execute(text("CREATE UNIQUE INDEX future_account_note ON future_reference(account_id,note)"))
            await db.execute(text("INSERT INTO future_reference VALUES (:id,:home,:account,:tx,'new-only reference')"),
                {"id":uuid.uuid4(),"home":self.home,"account":self.old_card,"tx":self.old_ids[0]})
        before=await self.snapshot()
        plan=await self.plan()
        self.assertTrue(any("conflicting notes" in c for c in plan["conflicts"]))
        self.assertTrue(any("unique reference" in c for c in plan["conflicts"]))
        self.assertEqual(await self.snapshot(),before)

    async def test_household_institution_and_mask_must_line_up(self):
        async with self.sessions() as db,db.begin():
            other=Household(name="Other synthetic home")
            db.add(other)
            await db.flush()
            account=Account(household_id=other.id,name="Other",mask="9019",kind=AccountKind.liability,type=AccountType.credit)
            db.add(account)
            await db.flush()
            other_id=str(account.id)
        async with self.sessions() as db,db.begin():
            with self.assertRaisesRegex(merge.MergeConflict,"household"):
                await merge.build_plan(db,[(str(self.old_card),other_id)])
        async with self.sessions() as db,db.begin():
            connection=await db.get(InstitutionConnection,self.new_connection)
            connection.institution_id="different-institution"
        async with self.sessions() as db,db.begin():
            with self.assertRaisesRegex(merge.MergeConflict,"institutions"):
                await merge.build_plan(db,self.pairs,self.allowed,self.expected)
        async with self.sessions() as db,db.begin():
            connection=await db.get(InstitutionConnection,self.new_connection)
            connection.institution_id="institution"
            account=await db.get(Account,self.new_card)
            account.mask="9999"
        async with self.sessions() as db,db.begin():
            with self.assertRaisesRegex(merge.MergeConflict,"mask"):
                await merge.build_plan(db,self.pairs,self.allowed,self.expected)

    async def test_failure_after_updates_rolls_back_the_whole_merge(self):
        before=await self.snapshot()
        plan=await self.plan()
        original=merge.mutate
        calls=0
        async def fail_after_changes(*args):
            nonlocal calls
            calls+=1
            if calls==5:
                raise merge.MergeConflict("Synthetic mid-transaction failure")
            await original(*args)
        with patch.object(merge,"mutate",side_effect=fail_after_changes):
            with self.assertRaisesRegex(merge.MergeConflict,"mid-transaction"):
                await self.apply(plan)
        self.assertEqual(await self.snapshot(),before)

    async def test_rollback_rejects_tampered_journal_and_new_related_rows(self):
        plan=await self.plan()
        await self.apply(plan)
        changed=merge.loads(self.path.read_text())
        changed["changes"][0]["after"]={}
        async with self.sessions() as db,db.begin():
            with self.assertRaisesRegex(merge.MergeConflict,"digest"):
                await merge.rollback_plan(db,changed)
        async with self.sessions() as db,db.begin():
            db.add(Transaction(household_id=self.home,account_id=self.old_card,amount=D("-3"),posted_date=date(2026,10,29),original_description="Later purchase"))
        async with self.sessions() as db,db.begin():
            with self.assertRaisesRegex(merge.MergeConflict,"after-state"):
                await merge.rollback_plan(db,merge.loads(self.path.read_text()))

    async def test_split_rows_and_new_only_line_decisions_keep_old_ids(self):
        old_line_ids=[]
        async with self.sessions() as db,db.begin():
            for root_id,account in [(self.rent_old,self.old_card),(self.rent_new,self.new_card)]:
                root=await db.get(Transaction,root_id)
                root.is_split=True
                for index,amount in enumerate((D("-60"),D("-40"))):
                    identity=uuid.uuid4()
                    if account==self.old_card:
                        old_line_ids.append(identity)
                    db.add(Transaction(id=identity,household_id=self.home,account_id=account,parent_transaction_id=root_id,
                        category_id=self.housing,amount=amount,posted_date=root.posted_date,original_description="Synthetic rent allocation",
                        reviewed=account==self.old_card,notes="New-only split note" if account==self.new_card and index==0 else None))
        before=await self.snapshot()
        plan=await self.plan()
        self.assertEqual(plan["conflicts"],[])
        await self.apply(plan)
        async with self.sessions() as db:
            lines=(await db.scalars(select(Transaction).where(Transaction.parent_transaction_id==self.rent_old))).all()
            self.assertEqual({r.id for r in lines},set(old_line_ids))
            self.assertIn("New-only split note",[r.notes for r in lines])
        async with self.sessions() as db,db.begin():
            await merge.rollback_plan(db,merge.loads(self.path.read_text()))
        self.assertEqual(await self.snapshot(),before)

    async def test_pending_posted_billpay_transfer_stops_even_when_spent_drop_is_zero(self):
        async with self.sessions() as db,db.begin():
            old=await db.get(Transaction,self.bill_old_tx)
            old.pending=True
        before=await self.snapshot()
        plan=await self.plan()
        self.assertTrue(any("pending transition" in c for c in plan["conflicts"]))
        self.assertEqual(await self.snapshot(),before)

    async def test_a_non_preview_billpay_spending_drop_is_not_silently_accepted(self):
        async with self.sessions() as db,db.begin():
            for identity in (self.bill_old_tx,self.bill_new_tx):
                row=await db.get(Transaction,identity)
                row.is_transfer=False
                row.posted_date=date(2026,11,1)
        plan=await self.plan()
        self.assertTrue(any("2026-11-01: unexpected affected" in c for c in plan["conflicts"]))

    async def test_indirect_cascade_from_a_rewired_primary_key_is_rejected_without_child_loss(self):
        async with self.sessions() as db,db.begin():
            await db.execute(text("CREATE TABLE review_parent(account_id UUID REFERENCES accounts(id), label TEXT, PRIMARY KEY(account_id,label))"))
            await db.execute(text("CREATE TABLE review_child(id UUID PRIMARY KEY, account_id UUID, label TEXT, note TEXT, FOREIGN KEY(account_id,label) REFERENCES review_parent(account_id,label) ON DELETE CASCADE ON UPDATE CASCADE)"))
            await db.execute(text("INSERT INTO review_parent VALUES(:id,'human choice')"),{"id":self.new_card})
            await db.execute(text("INSERT INTO review_child VALUES(:child,:id,'human choice','Must survive')"),{"child":uuid.uuid4(),"id":self.new_card})
        async with self.sessions() as db:
            before=(await db.execute(text("SELECT row_to_json(r)::text FROM review_child r"))).scalars().all()
        plan=await self.plan()
        self.assertTrue(any("downstream foreign keys" in c for c in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        async with self.sessions() as db:
            after=(await db.execute(text("SELECT row_to_json(r)::text FROM review_child r"))).scalars().all()
        self.assertEqual(after,before)

    async def test_indirect_update_cascade_from_a_non_primary_unique_key_is_rejected(self):
        async with self.sessions() as db,db.begin():
            await db.execute(text("CREATE TABLE review_parent(id UUID PRIMARY KEY, account_id UUID REFERENCES accounts(id), label TEXT, UNIQUE(account_id,label))"))
            await db.execute(text("CREATE TABLE review_child(id UUID PRIMARY KEY, account_id UUID, label TEXT, note TEXT, FOREIGN KEY(account_id,label) REFERENCES review_parent(account_id,label) ON UPDATE CASCADE)"))
            await db.execute(text("INSERT INTO review_parent VALUES(:row,:account,'human choice')"),{"row":uuid.uuid4(),"account":self.new_card})
            await db.execute(text("INSERT INTO review_child VALUES(:row,:account,'human choice','Must survive')"),{"row":uuid.uuid4(),"account":self.new_card})
        plan=await self.plan()
        self.assertTrue(any("changing a referenced key" in c for c in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        async with self.sessions() as db:
            self.assertEqual((await db.execute(text("SELECT account_id FROM review_child"))).scalar_one(),self.new_card)

    async def test_labels_default_to_conflict_and_specific_reviewed_choices_are_preserved(self):
        async with self.sessions() as db,db.begin():
            account=await db.get(Account,self.new_card)
            account.name="New user card label"
            transaction=await db.get(Transaction,self.new_ids[0])
            transaction.merchant_name="New user purchase label"
        # The original bank descriptor still establishes the transaction pair.
        plan=await self.plan()
        self.assertTrue(any("conflicting name" in c for c in plan["conflicts"]))
        self.assertFalse(any("merchant_name" in c for c in plan["conflicts"]))
        choices={"account_name":{str(self.old_card):"new"}}
        before=await self.snapshot()
        async with self.sessions() as db,db.begin():
            chosen=await merge.build_plan(db,self.pairs,self.allowed,self.expected,choices)
        self.assertEqual(chosen["conflicts"],[])
        self.assertNotEqual(chosen["digest"],plan["digest"])
        await self.apply(chosen)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Account,self.old_card)).name,"New user card label")
            self.assertEqual((await db.get(Transaction,self.old_ids[0])).merchant_name,"New user purchase label")
        async with self.sessions() as db,db.begin():
            await merge.rollback_plan(db,merge.loads(self.path.read_text()))
        self.assertEqual(await self.snapshot(),before)

    async def test_new_only_merchant_name_is_carried_without_a_policy_override(self):
        async with self.sessions() as db,db.begin():
            old=await db.get(Transaction,self.old_ids[0])
            old.merchant_name=None
            new=await db.get(Transaction,self.new_ids[0])
            new.merchant_name="New-only label"
        plan=await self.plan()
        self.assertEqual(plan["conflicts"],[])
        await self.apply(plan)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Transaction,self.old_ids[0])).merchant_name,"New-only label")

    async def test_nested_credentials_in_a_new_only_json_reference_stop_before_any_artifact(self):
        async with self.sessions() as db,db.begin():
            await db.execute(text("ALTER TABLE future_reference ADD COLUMN payload JSONB"))
            await db.execute(text("UPDATE future_reference SET payload=CAST(:payload AS jsonb)"),
                             {"payload":'{"nested":[{"access_token":"syntheticcredential"}]}'})
        before=await self.snapshot()
        with self.assertRaisesRegex(merge.MergeConflict,"Credential-like") as error:
            await self.plan()
        self.assertNotIn("syntheticcredential",str(error.exception))
        self.assertFalse(self.path.exists())
        self.assertEqual(await self.snapshot(),before)

    async def test_mismatched_billpay_currency_or_corrected_amount_cannot_bypass_spending_gates(self):
        for field,value in (("currency","EUR"),("amount",D("-90"))):
            with self.subTest(field=field):
                async with self.sessions() as db,db.begin():
                    old=await db.get(Transaction,self.bill_old_tx)
                    old.currency="USD"
                    old.amount=D("-100")
                    old.amount_overridden=field=="amount"
                    setattr(old,field,value)
                before=await self.snapshot()
                plan=await self.plan()
                self.assertTrue(any("different currency" in c or "corrected bank amount" in c for c in plan["conflicts"]))
                self.assertFalse(any("spending drop differs" in c for c in plan["conflicts"]))
                with self.assertRaises(merge.MergeConflict):
                    await self.apply(plan)
                self.assertEqual(await self.snapshot(),before)

    async def test_new_indirect_foreign_key_after_apply_stops_rollback_before_a_cascade(self):
        async with self.sessions() as db,db.begin():
            await db.execute(text("CREATE TABLE review_parent(account_id UUID REFERENCES accounts(id), label TEXT, PRIMARY KEY(account_id,label))"))
            await db.execute(text("INSERT INTO review_parent VALUES(:account,'human choice')"),{"account":self.new_card})
        plan=await self.plan()
        self.assertEqual(plan["conflicts"],[])
        await self.apply(plan)
        async with self.sessions() as db,db.begin():
            await db.execute(text("CREATE TABLE review_child(id UUID PRIMARY KEY, account_id UUID,label TEXT,note TEXT,FOREIGN KEY(account_id,label) REFERENCES review_parent(account_id,label) ON DELETE CASCADE)"))
            await db.execute(text("INSERT INTO review_child VALUES(:id,:account,'human choice','Later indirect human data')"),{"id":uuid.uuid4(),"account":self.old_card})
        async with self.sessions() as db,db.begin():
            with self.assertRaisesRegex(merge.MergeConflict,"schema differs"):
                await merge.rollback_plan(db,merge.loads(self.path.read_text()))
        async with self.sessions() as db:
            self.assertEqual((await db.execute(text("SELECT note FROM review_child"))).scalar_one(),"Later indirect human data")
            self.assertEqual((await db.get(Account,self.old_card)).provider_account_id,"new-card")

    async def test_editable_credit_limit_and_institution_label_cannot_be_overwritten(self):
        async with self.sessions() as db,db.begin():
            old=await db.get(Account,self.old_card)
            old.credit_limit=D("1000")
            old.institution_name="Custom institution label"
            new=await db.get(Account,self.new_card)
            new.credit_limit=D("2000")
            new.institution_name="Provider institution label"
        before=await self.snapshot()
        plan=await self.plan()
        self.assertTrue(any("conflicting credit_limit" in c for c in plan["conflicts"]))
        self.assertTrue(any("conflicting institution_name" in c for c in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        self.assertEqual(await self.snapshot(),before)

    async def test_a_shared_old_account_is_not_silently_assigned_to_the_new_linker(self):
        async with self.sessions() as db,db.begin():
            old=await db.get(Account,self.old_card)
            old.owner_user_id=None
        before=await self.snapshot()
        plan=await self.plan()
        self.assertTrue(any("conflicting owner" in c for c in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        self.assertEqual(await self.snapshot(),before)

    async def test_approved_account_and_snapshot_choices_preserve_daily_totals_and_rollback_exactly(self):
        policies=await self.snapshot_policy_fixture()
        before=await self.full_database_state()
        default=await self.plan()
        self.assertNotIn("approved_policies",default)
        self.assertTrue(any("conflicting owner" in item for item in default["conflicts"]))
        self.assertTrue(any("conflicting is_on_budget" in item for item in default["conflicts"]))
        self.assertTrue(any("conflicting unique reference" in item for item in default["conflicts"]))
        plan=await self.plan(policies)
        self.assertEqual(plan["conflicts"],[])
        self.assertEqual(plan["approved_policies"],merge.approved_policies(policies,self.pairs))
        self.assertNotEqual(plan["digest"],default["digest"])
        self.assertEqual(await self.full_database_state(),before)
        async with self.sessions() as db:
            totals_before=(await db.execute(text("SELECT snapshot_date,kind,sum(contribution),sum(balance) FROM net_worth_account_snapshots WHERE included GROUP BY snapshot_date,kind ORDER BY snapshot_date,kind"))).all()
        await self.apply(plan)
        async with self.sessions() as db:
            self.assertIsNone((await db.get(Account,self.old_card)).owner_user_id)
            self.assertIsNone((await db.get(Account,self.old_bill)).owner_user_id)
            self.assertFalse((await db.get(Account,self.old_bill)).is_on_budget)
            totals_after=(await db.execute(text("SELECT snapshot_date,kind,sum(contribution),sum(balance) FROM net_worth_account_snapshots WHERE included GROUP BY snapshot_date,kind ORDER BY snapshot_date,kind"))).all()
            self.assertEqual(totals_before,totals_after)
            rows=await merge.read_rows(db,"public.net_worth_account_snapshots")
            self.assertEqual(len(rows),9)
            for day in range(26,30):
                for account in (self.old_card,self.old_bill):
                    row=next(row for row in rows if row["id"]==str(self.snapshot_ids[(account,day)]))
                    self.assertEqual(row["account_id"],str(account))
                    self.assertTrue(row["included"])
                    self.assertEqual(row["balance"],-D(day) if account==self.old_card else D("0"))
            earlier=next(row for row in rows if row["id"]==str(self.earlier_snapshot))
            self.assertEqual(earlier["balance"],D("-150"))
            self.assertEqual(sorted(merge.dumps(row) for row in await merge.read_rows(db,"public.net_worth_snapshots")),before["net_worth_snapshots"])
        args=argparse.Namespace(old=[p[0] for p in self.pairs],new=[p[1] for p in self.pairs],journal=str(self.path),rollback=None,apply=True)
        with patch.object(merge,"SessionLocal",self.sessions):
            self.assertEqual((await merge.run(args))["changed_rows"],0)
            args.keep_old_owner=[str(self.old_card)]
            with self.assertRaisesRegex(merge.MergeConflict,"differ from the completed"):
                await merge.run(args)
            args.rollback=str(self.path)
            with self.assertRaisesRegex(merge.MergeConflict,"Rollback cannot be combined"):
                await merge.run(args)
        async with self.sessions() as db,db.begin():
            await merge.rollback_plan(db,merge.loads(self.path.read_text()))
        self.assertEqual(await self.full_database_state(),before)

    async def test_snapshot_policy_rejects_conflicting_evidence_and_unselected_dates(self):
        policies=await self.snapshot_policy_fixture()
        before=await self.full_database_state()
        partial={**policies,"resolve_snapshots":policies["resolve_snapshots"][:-1]}
        plan=await self.plan(partial)
        self.assertTrue(any("conflicting unique reference" in item for item in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        self.assertEqual(await self.full_database_state(),before)
        for change,expected in [("included=true,contribution=balance","equally included"),
                                ("account_name='Different historical label'","metadata"),
                                ("account_type='checking'","metadata")]:
            async with self.sessions() as db,db.begin():
                await db.execute(text("UPDATE net_worth_account_snapshots SET "+change+" WHERE id=:id"),{"id":self.snapshot_ids[(self.old_card,26)]})
            changed=await self.full_database_state()
            plan=await self.plan(policies)
            self.assertTrue(any(expected in item for item in plan["conflicts"]))
            with self.assertRaises(merge.MergeConflict):
                await self.apply(plan)
            self.assertEqual(await self.full_database_state(),changed)
            async with self.sessions() as db,db.begin():
                await db.execute(text("UPDATE net_worth_account_snapshots SET included=false,contribution=balance,account_name='Synthetic liability',account_type='credit' WHERE id=:id"),{"id":self.snapshot_ids[(self.old_card,26)]})
        for invalid in [str(self.old_card)+"=2026-11-01",str(self.new_card)+"=2026-10-26",str(uuid.uuid4())+"=2026-10-26"]:
            with self.assertRaises((merge.MergeConflict,ValueError)):
                await self.plan({**policies,"resolve_snapshots":[*policies["resolve_snapshots"],invalid]})
        with self.assertRaisesRegex(merge.MergeConflict,"Duplicate snapshot"):
            await self.plan({**policies,"resolve_snapshots":[*policies["resolve_snapshots"],policies["resolve_snapshots"][0]]})
        self.assertEqual(await self.full_database_state(),before)
        async with self.sessions() as db,db.begin():
            await db.execute(text("ALTER TABLE net_worth_account_snapshots ADD COLUMN future_evidence TEXT"))
            await db.execute(text("UPDATE net_worth_account_snapshots SET future_evidence='New evidence' WHERE id=:id"),{"id":self.snapshot_ids[(self.new_card,26)]})
        before=await self.full_database_state()
        plan=await self.plan(policies)
        self.assertTrue(any("conflicting snapshot metadata" in item for item in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        self.assertEqual(await self.full_database_state(),before)

    async def test_snapshot_deduplication_rejects_downstream_references_and_nonzero_duplicates(self):
        policies=await self.snapshot_policy_fixture()
        async with self.sessions() as db,db.begin():
            await db.execute(text("CREATE TABLE snapshot_annotation (id UUID PRIMARY KEY,snapshot_id UUID REFERENCES net_worth_account_snapshots(id) ON DELETE CASCADE,note TEXT)"))
            await db.execute(text("INSERT INTO snapshot_annotation VALUES (:id,:snapshot,'Human historical note')"),{"id":uuid.uuid4(),"snapshot":self.snapshot_ids[(self.new_card,26)]})
        before=await self.full_database_state()
        plan=await self.plan(policies)
        self.assertTrue(any("downstream foreign keys" in item for item in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        self.assertEqual(await self.full_database_state(),before)
        async with self.sessions() as db,db.begin():
            await db.execute(text("DROP TABLE snapshot_annotation"))
            await db.execute(text("UPDATE net_worth_account_snapshots SET balance=5,contribution=5 WHERE account_id IN (:old,:new) AND snapshot_date='2026-10-26'"),{"old":self.old_bill,"new":self.new_bill})
        before=await self.full_database_state()
        plan=await self.plan(policies)
        self.assertTrue(any("included nonzero" in item for item in plan["conflicts"]))
        with self.assertRaises(merge.MergeConflict):
            await self.apply(plan)
        self.assertEqual(await self.full_database_state(),before)

    async def test_account_policy_rejects_unused_duplicate_and_outside_pair_selectors(self):
        before=await self.full_database_state()
        for field in ("keep_old_owner","keep_old_on_budget"):
            for values in ([str(self.old_card)],[str(self.old_card),str(self.old_card)],[str(self.new_card)],[str(uuid.uuid4())]):
                with self.assertRaises(merge.MergeConflict):
                    await self.plan({field:values})
        self.assertEqual(await self.full_database_state(),before)

    async def test_provider_owned_descriptors_refresh_without_erasing_human_category_choices(self):
        async with self.sessions() as db,db.begin():
            old=await db.get(Transaction,self.old_ids[0])
            new=await db.get(Transaction,self.new_ids[0])
            old.merchant_name=new.merchant_name="Stable shop"
            old.original_description="Legacy bank descriptor"
            new.original_description="Updated bank descriptor"
            new.normalized_merchant="stable shop updated"
            new.provider_category="PROVIDER_CATEGORY"
            new.authorized_date=date(2026,6,30)
        plan=await self.plan()
        self.assertEqual(plan["conflicts"],[])
        await self.apply(plan)
        async with self.sessions() as db:
            row=await db.get(Transaction,self.old_ids[0])
            self.assertEqual((row.original_description,row.normalized_merchant,row.provider_category,row.authorized_date),
                             ("Updated bank descriptor","stable shop updated","PROVIDER_CATEGORY",date(2026,6,30)))
            self.assertEqual(row.category_id,self.old_cat)
            self.assertTrue(row.reviewed)


class TestBackupGate(unittest.TestCase):
    def test_journal_refuses_unverified_file_type_or_ownership_before_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/"journal.json"
            for info in (SimpleNamespace(st_mode=0o100600,st_uid=os.geteuid()+1),
                         SimpleNamespace(st_mode=0o040600,st_uid=os.geteuid())):
                with patch.object(merge.os,"fstat",return_value=info):
                    with self.assertRaisesRegex(merge.MergeConflict,"private permissions"):
                        merge.write_journal(path,{"changes":[]})
                self.assertEqual(path.read_bytes(),b"")
                path.unlink()

    def test_cleanup_failure_after_success_does_not_report_an_uncommitted_repair(self):
        with patch.object(merge,"run",new=AsyncMock(return_value={"status":"applied","conflicts":[]})) as run, \
             patch.object(merge,"engine",new=SimpleNamespace(dispose=AsyncMock(side_effect=RuntimeError("synthetic cleanup failure")))), \
             patch("sys.argv",["operator"]),patch("builtins.print") as output:
            with self.assertRaises(SystemExit):
                merge.main()
        run.assert_awaited_once()
        report=merge.loads(output.call_args.args[0])
        self.assertIn("outcome is unconfirmed",report["error"])
        self.assertIn("do not disconnect",report["error"])
        self.assertNotIn("no transaction was committed",report["error"])

    def test_a_verified_backup_requires_fresh_matching_bytes_and_key(self):
        now=datetime.now(timezone.utc).isoformat()
        info=merge.backup.BackupInfo(name="raven-20261029T000000Z.dump",created_at=now,bytes=4,sha256=hashlib.sha256(b"test").hexdigest(),
            app_version="1.82.2",encryption_fingerprint="keyfingerprint",verified_at=now,verify_ok=True)
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/info.name
            path.write_bytes(b"test")
            with patch.object(merge,"VERSION","1.82.2"),patch.object(merge.backup,"list_backups",return_value=[info]),patch.object(merge.backup,"resolve",return_value=path),patch.object(merge.backup,"encryption_fingerprint",return_value="keyfingerprint"):
                merge.validate_backup(info.name)
                path.write_bytes(b"wrong")
                with self.assertRaisesRegex(merge.MergeConflict,"checksum"):
                    merge.validate_backup(info.name)
