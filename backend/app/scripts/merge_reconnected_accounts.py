"""Preview, apply or roll back an explicitly reviewed reconnect merge.

The default is SELECT-only. No provider calls or automatic connection removal
occur here. Rollback restores database rows only, before bank consent is revoked.
"""
import argparse
import asyncio
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from types import SimpleNamespace
import uuid

from sqlalchemy import Date, cast, func, select, text, union_all
from sqlalchemy.orm import aliased

from app.database import SessionLocal, engine
from app.models import Category, Transaction
from app.services import backup
from app.services.merchants import merchant_identities, normalize_merchant
from app.services.reconnect_decisions import transaction_decisions
from app.version import VERSION
from app.services.spending_scope import budget_month_of, is_spending


class MergeConflict(RuntimeError):
    """An operator must resolve conflicting evidence before applying changes."""


def dumps(value):
    """Preserve PostgreSQL numeric precision, including numbers inside JSON."""
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise MergeConflict("Non-finite numeric value")
        return str(value)
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(str(k)) + ":" + dumps(v) for k, v in sorted(value.items())) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(dumps(v) for v in value) + "]"
    if isinstance(value, (uuid.UUID, date, datetime)):
        value = str(value) if isinstance(value, uuid.UUID) else value.isoformat()
    return json.dumps(value, allow_nan=False)


def loads(value):
    return json.loads(value, parse_float=Decimal)


def digest(value):
    return hashlib.sha256(dumps(value).encode()).hexdigest()


def credential_like(value):
    if isinstance(value,dict):
        return any(any(marker in re.sub(r"[^a-z]","",str(k).lower()) for marker in
                       ("token","password","secret","privatekey","credential","apikey","authorization"))
                   or credential_like(v) for k,v in value.items())
    if isinstance(value,(list,tuple)):
        return any(credential_like(v) for v in value)
    if isinstance(value,str):
        if re.search(r"rvn_[A-Za-z0-9_-]{15,}|(?:access|public|link)-(?:production|sandbox|development)-|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bBearer\s+\S{8,}",value,re.I):
            return True
        if value.lstrip().startswith(("{","[")):
            try:
                return credential_like(loads(value))
            except (ValueError,TypeError):
                pass
    return False


def checked_row(row):
    if credential_like(row):
        raise MergeConflict("Credential-like content in an affected row requires separate review; no journal was written")
    return row


def quoted(value):
    return '"' + value.replace('"', '""') + '"'


def relation(table):
    return ".".join(quoted(part) for part in table.split(".", 1))


async def catalog(db):
    """Discover every FK, not just the references remembered by the models."""
    rows = (await db.execute(text("""
        SELECT n.nspname || '.' || c.relname AS child,
               pn.nspname || '.' || p.relname AS parent,
               pg_get_constraintdef(f.oid) AS definition,
               array_agg(a.attname ORDER BY k.ord) AS columns,
               array_agg(pa.attname ORDER BY k.ord) AS parent_columns
        FROM pg_constraint f
        JOIN pg_class c ON c.oid=f.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        JOIN pg_class p ON p.oid=f.confrelid JOIN pg_namespace pn ON pn.oid=p.relnamespace
        CROSS JOIN LATERAL unnest(f.conkey, f.confkey) WITH ORDINALITY k(childatt,parentatt,ord)
        JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.childatt
        JOIN pg_attribute pa ON pa.attrelid=p.oid AND pa.attnum=k.parentatt
        WHERE f.contype='f' AND n.nspname NOT IN ('pg_catalog','information_schema')
        GROUP BY f.oid,n.nspname,c.relname,pn.nspname,p.relname
    """))).mappings().all()
    if any(r["parent"] in ("public.accounts","public.transactions") and "id" not in r["parent_columns"] for r in rows):
        raise MergeConflict("A foreign key targets a non-ID account/transaction identity; separate review is required")
    references = sorted({(r["child"], column, r["parent"])
        for r in rows for column, parent_column in zip(r["columns"], r["parent_columns"])
        if r["parent"] in ("public.accounts", "public.transactions") and parent_column == "id"})
    tables = {"public.accounts", "public.transactions", "public.retired_bank_accounts"} | {r[0] for r in references}
    info = {}
    for table in sorted(tables):
        columns = (await db.execute(text("""
            SELECT a.attname FROM pg_attribute a
            WHERE a.attrelid=to_regclass(:table) AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum
        """), {"table": table})).scalars().all()
        keys = (await db.execute(text("""
            SELECT array_agg(a.attname ORDER BY k.ord)
            FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum,ord)
            JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
            WHERE i.indrelid=to_regclass(:table) AND i.indisprimary GROUP BY i.indexrelid
        """), {"table": table})).scalar_one_or_none()
        if not columns or not keys:
            raise MergeConflict(f"Referenced table needs an inspectable primary key: {table}")
        if any("token" in c or "password" in c or "secret" in c for c in columns):
            raise MergeConflict(f"Credential-bearing reference table requires a separate reviewed repair: {table}")
        unique = (await db.execute(text("""
            SELECT i.indexprs IS NOT NULL OR i.indpred IS NOT NULL AS complex,
                   array_agg(a.attname ORDER BY k.ord) FILTER (WHERE k.ord<=i.indnkeyatts) AS columns
            FROM pg_index i CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum,ord)
            LEFT JOIN pg_attribute a ON a.attrelid=i.indrelid AND a.attnum=k.attnum
            WHERE i.indrelid=to_regclass(:table) AND i.indisunique
            GROUP BY i.indexrelid,(i.indexprs IS NOT NULL),(i.indpred IS NOT NULL),i.indnkeyatts
        """), {"table": table})).mappings().all()
        triggers = (await db.execute(text("SELECT tgname FROM pg_trigger WHERE tgrelid=to_regclass(:table) AND NOT tgisinternal"),{"table":table})).scalars().all()
        info[table] = {"columns": list(columns), "pk": list(keys), "unique": sorted([dict(r) for r in unique],key=dumps),"triggers":sorted(triggers)}
    return {"references": references, "tables": info,
            "all_foreign_keys": sorted([dict(r) for r in rows],key=dumps)}


async def read_rows(db, table, where="TRUE", params=None):
    return [loads(value) for value in (await db.execute(text(
        f"SELECT row_to_json(r)::text FROM {relation(table)} r WHERE {where}"), params or {})).scalars()]


def key(row, info):
    return tuple(row[column] for column in info["pk"])


async def context(db, schema, pairs):
    account_ids = sorted({str(value) for pair in pairs for value in pair})
    state = {table: {} for table in schema["tables"]}
    roots = await read_rows(db, "public.accounts", "r.id::text=ANY(:ids)", {"ids": account_ids})
    transactions = await read_rows(db, "public.transactions", "r.account_id::text=ANY(:ids)", {"ids": account_ids})
    tx_ids = [row["id"] for row in transactions]
    for table, rows in (("public.accounts", roots), ("public.transactions", transactions)):
        state[table].update({key(row, schema["tables"][table]): row for row in rows})
    for table, column, parent in schema["references"]:
        ids = account_ids if parent == "public.accounts" else tx_ids
        if not ids:
            continue
        rows = await read_rows(db, table, f"r.{quoted(column)}::text=ANY(:ids)", {"ids": ids})
        state[table].update({key(row, schema["tables"][table]): row for row in rows})
    return state


def state_hash(state):
    return digest({table: sorted(rows.values(), key=dumps) for table, rows in state.items()})


def empty(value):
    return value is None or value == ""


def merge_optional(old, new, fields, conflicts, label):
    result = dict(old)
    for field in fields:
        a, b = old.get(field), new.get(field)
        if empty(a) and not empty(b):
            result[field] = b
        elif not empty(b) and a != b:
            conflicts.append(f"{label}: conflicting {field}")
    return result


def merge_label(old,new,field,choices,conflicts,label):
    checked_row(old)
    checked_row(new)
    a,b=old.get(field),new.get(field)
    if empty(a):
        return b
    if empty(b) or a==b:
        return a
    choice=choices.get(old["id"])
    if choice not in ("old","new"):
        conflicts.append(f"{label}: conflicting {field}: old={a!r}, new={b!r}; choose the specific old row ID")
        return a
    return a if choice=="old" else b


def transaction_merge(old, new, allow_categories, conflicts):
    label = f"transaction {old['id']} / {new['id']}"
    result = merge_optional(old, new, ("notes", "paid_by_user_id"), conflicts, label)
    for field in ("merchant_name","original_description","normalized_merchant","provider_category","authorized_date"):
        result[field]=new[field]
    if old.get("merchant_overridden"):
        # A merchant a person renamed is their decision, not a bank descriptor.
        result.update(merchant_name=old["merchant_name"], normalized_merchant=old["normalized_merchant"],
                      merchant_overridden=True)
    if old["amount"] != new["amount"] or old["currency"] != new["currency"]:
        conflicts.append(f"{label}: amount or currency differs")
    for field in ("excluded_from_budget", "is_transfer", "amount_overridden"):
        if old[field] != new[field]:
            conflicts.append(f"{label}: conflicting {field}")
    if old["category_id"] != new["category_id"]:
        if old["id"] in allow_categories:
            pass
        elif old["category_id"] is None and not old["reviewed"]:
            result["category_id"] = new["category_id"]
        else:
            conflicts.append(f"{label}: category conflict is not approved")
    # A missing new assignment cannot clear the older explicit rent assignment.
    result = merge_optional(result, new, ("budget_month",), conflicts, label)
    result["reviewed"] = old["reviewed"] or new["reviewed"]
    if not old["reviewed"] and new["reviewed"]:
        result["categorization_source"] = new["categorization_source"]
    if old["pending"] != new["pending"]:
        conflicts.append(f"{label}: pending transition needs explicit bank lineage review")
    result.update(provider_transaction_id=new["provider_transaction_id"],
                  pending_provider_transaction_id=new["pending_provider_transaction_id"], reconnect_connection_id=None)
    return result


def row_identity(row):
    return row["posted_date"], row["amount"], row["currency"], row["pending"]


def match_transactions(olds, news, conflicts, decisions):
    for new in news:
        for old in olds:
            if not (merchant_identities(old["merchant_name"],old["original_description"]) &
                    merchant_identities(new["merchant_name"],new["original_description"])):
                continue
            if old["posted_date"] == new["posted_date"]:
                if old["currency"] != new["currency"]:
                    conflicts.append(f"transaction {old['id']} / {new['id']}: plausible bank duplicate has different currency")
                if old["amount"] != new["amount"] and (old["amount_overridden"] or new["amount_overridden"]):
                    conflicts.append(f"transaction {old['id']} / {new['id']}: a corrected bank amount needs explicit review")
            if old["pending"] == new["pending"]:
                continue
            gap=abs((date.fromisoformat(old["posted_date"])-date.fromisoformat(new["posted_date"])).days)
            if old["amount"] == new["amount"] or gap<=3:
                conflicts.append(f"transaction {old['id']} / {new['id']}: pending transition needs explicit bank lineage review")
    candidates = {new["id"]: [old for old in olds if row_identity(old) == row_identity(new)
        and merchant_identities(old["merchant_name"], old["original_description"]) &
            merchant_identities(new["merchant_name"], new["original_description"])] for new in news}
    groups = defaultdict(list)
    for new in news:
        groups[tuple(sorted(row["id"] for row in candidates[new["id"]]))].append(new)
    pairs = []
    for ids, incoming in groups.items():
        if not ids:
            continue
        existing = [row for row in olds if row["id"] in ids]
        if len(existing) != len(incoming):
            conflicts.append(f"transaction candidates have unequal counts: old={len(existing)}, new={len(incoming)}")
            continue
        if len(existing) > 1:
            def primary(row):
                return normalize_merchant(row["normalized_merchant"] or row["merchant_name"] or row["original_description"])
            if len({primary(row) for row in existing}) != 1 or len({primary(row) for row in incoming}) != 1:
                conflicts.append("different merchants share an ambiguous bank descriptor")
                continue
            if len({decisions(row) for row in existing}) != 1:
                conflicts.append("identical purchases carry different old human decisions")
                continue
        pairs.extend(zip(sorted(existing, key=lambda r: (r["posted_date"],r["id"])),
                         sorted(incoming, key=lambda r: (r["posted_date"],r["id"]))))
    if len({old["id"] for old, _ in pairs}) != len(pairs):
        conflicts.append("overlapping transaction candidate groups")
    return pairs


async def spent(db, changes=None):
    model = Transaction
    if changes:
        affected = [uuid.UUID(c["before"]["id"]) for c in changes if c["table"] == "public.transactions" and c["before"]]
        after = [c["after"] for c in changes if c["table"] == "public.transactions" and c["after"]]
        cols = list(Transaction.__table__.columns)
        fields = ",".join("r."+quoted(c.name) for c in cols)
        records = text("SELECT " + fields + " FROM json_populate_recordset(NULL::public.transactions, CAST(:rows AS json)) r").bindparams(rows=dumps(after)).columns(*cols).subquery()
        projected = union_all(select(*cols).where(Transaction.id.not_in(affected)), select(*records.c)).cte("projected_transactions")
        model = aliased(Transaction, projected, adapt_on_names=True)
    month = cast(budget_month_of(model=model, category=Category), Date)
    query = select(model.household_id, month, func.sum(-model.amount)).outerjoin(Category, Category.id == model.category_id)
    # Household is supplied by the caller via the query, never inferred from visibility.
    return model, month, query


async def monthly_spent(db, household_id, changes=None):
    model, month, query = await spent(db, changes)
    return {m.isoformat(): amount for _, m, amount in (await db.execute(query.where(
        model.household_id == uuid.UUID(household_id), is_spending(uuid.UUID(household_id), model)
    ).group_by(model.household_id, month))).all()}


def approved_policies(values, pairs):
    """Normalize only the explicitly selected account/date decisions."""
    values = values or {}
    if set(values)-{"keep_old_owner", "keep_old_on_budget", "resolve_snapshots"}:
        raise MergeConflict("Unsupported account decision policy")
    old_accounts = {old for old, _ in pairs}
    result = {}
    for field in ("keep_old_owner", "keep_old_on_budget"):
        identities = [str(uuid.UUID(str(value))) for value in values.get(field, [])]
        if len(identities) != len(set(identities)) or set(identities)-old_accounts:
            raise MergeConflict(f"{field}: duplicate selector or account outside the selected old/new pairs")
        if identities:
            result[field] = sorted(identities)
    snapshots = []
    for value in values.get("resolve_snapshots", []):
        identity, separator, day = value.partition("=")
        identity = str(uuid.UUID(identity))
        if not separator or date.fromisoformat(day).isoformat() != day:
            raise MergeConflict("Snapshot selectors must use OLD_ACCOUNT_UUID=YYYY-MM-DD")
        if identity not in old_accounts:
            raise MergeConflict("Snapshot selector refers to an account outside the selected old/new pairs")
        snapshots.append(identity+"="+day)
    if len(snapshots) != len(set(snapshots)):
        raise MergeConflict("Duplicate snapshot selector")
    if snapshots:
        result["resolve_snapshots"] = sorted(snapshots)
    return result


def resolve_snapshots(state, schema, pairs, selectors, conflicts):
    """Keep the old evidence ID without changing the included daily totals."""
    table = "public.net_worth_account_snapshots"
    if not selectors:
        return
    if table not in state or schema["tables"][table]["pk"] != ["id"]:
        raise MergeConflict("Snapshot policy requires the reviewed per-account snapshot schema")
    new_accounts = dict(pairs)
    financial = {"balance", "contribution", "included"}
    identities = {"id", "account_id"}
    required = financial | identities | {"household_id", "snapshot_date", "account_name", "kind", "account_type", "is_manual"}
    for selector in selectors:
        old_id, day = selector.split("=")
        rows = [row for row in state[table].values() if row["account_id"] in (old_id, new_accounts[old_id]) and row["snapshot_date"] == day]
        if len(rows) != 2 or {row["account_id"] for row in rows} != {old_id, new_accounts[old_id]}:
            raise MergeConflict(f"snapshot {selector}: policy needs exactly one old and one new snapshot")
        old = next(row for row in rows if row["account_id"] == old_id)
        new = next(row for row in rows if row["account_id"] != old_id)
        label = f"snapshot {selector}"
        if not required.issubset(old) or set(old) != set(new):
            raise MergeConflict(f"{label}: snapshot fields differ from the reviewed schema")
        metadata = set(old)-financial-identities
        if any(old[field] != new[field] for field in metadata):
            conflicts.append(f"{label}: conflicting snapshot metadata")
            continue
        business = set(old)-identities
        identical = all(old[field] == new[field] for field in business)
        if identical:
            if old["included"] and (old["balance"] != 0 or old["contribution"] != 0):
                conflicts.append(f"{label}: duplicate included nonzero evidence needs separate review")
                continue
            retained = old
        elif old["included"] != new["included"]:
            included = old if old["included"] else new
            retained = {**old, **{field: included[field] for field in financial}}
        else:
            conflicts.append(f"{label}: conflicting equally included snapshot evidence")
            continue
        # Metadata equality above keeps asset/liability buckets identical too.
        before = sum((row["contribution"] for row in rows if row["included"]), Decimal(0))
        after = retained["contribution"] if retained["included"] else Decimal(0)
        if before != after:
            conflicts.append(f"{label}: included snapshot contribution would change")
            continue
        state[table][key(old, schema["tables"][table])] = retained
        del state[table][key(new, schema["tables"][table])]


async def build_plan(db, pairs, allow_categories=frozenset(), expected=None, label_choices=None, account_policies=None):
    if not pairs or len({str(v) for pair in pairs for v in pair}) != len(pairs)*2:
        raise MergeConflict("Choose distinct old/new account pairs")
    pairs = [(str(uuid.UUID(str(old))), str(uuid.UUID(str(new)))) for old, new in pairs]
    policies = approved_policies(account_policies, pairs)
    label_choices=label_choices or {}
    if set(label_choices)-{"account_name"} or any(choice not in ("old","new") for values in label_choices.values() for choice in values.values()):
        raise MergeConflict("Unsupported label decision policy")
    account_ids = [value for pair in pairs for value in pair]
    homes = (await db.execute(text("SELECT DISTINCT household_id FROM accounts WHERE id::text=ANY(:ids)"),
                              {"ids": account_ids})).scalars().all()
    if len(homes) != 1:
        raise MergeConflict("Accounts must belong to the same household")
    await db.execute(text("SELECT id FROM households WHERE id=:id FOR UPDATE"), {"id": homes[0]})
    for table in ("public.accounts", "public.transactions"):
        await db.execute(text(f"LOCK TABLE {relation(table)} IN EXCLUSIVE MODE"))
    schema = await catalog(db)
    for table in sorted(schema["tables"]):
        await db.execute(text(f"LOCK TABLE {relation(table)} IN EXCLUSIVE MODE"))
    locked_schema=await catalog(db)
    if digest(locked_schema) != digest(schema):
        raise MergeConflict("Schema changed while repair locks were acquired; rerun the dry run")
    original = await context(db, schema, pairs)
    state = loads(dumps({table: list(rows.values()) for table, rows in original.items()}))
    state = {table: {key(row, schema["tables"][table]): row for row in rows} for table, rows in state.items()}
    account_rows = {r["id"]: r for r in original["public.accounts"].values()}
    if any(value not in account_rows for pair in pairs for value in pair):
        raise MergeConflict("An account is absent; use the original journal to verify an already-applied merge")
    households = {account_rows[value]["household_id"] for pair in pairs for value in pair}
    if len(households) != 1:
        raise MergeConflict("Accounts must belong to the same household")
    household = households.pop()
    connections = {str(r.id): dict(r._mapping) for r in (await db.execute(text(
        "SELECT id,household_id,institution_id,institution_name FROM institution_connections WHERE household_id=:id"
    ), {"id": uuid.UUID(household)})).all()}
    conflicts, account_map, tx_map, pair_stats = [], {}, {}, []
    roots = [r for r in original["public.transactions"].values() if r["parent_transaction_id"] is None]
    for root in roots:
        lines = [r for r in original["public.transactions"].values() if r["parent_transaction_id"] == root["id"]]
        if bool(lines) != root["is_split"] or (lines and sum((r["amount"] for r in lines),Decimal(0)) != root["amount"]):
            raise MergeConflict(f"transaction {root['id']}: split evidence is incomplete or inconsistent")
    def decisions(row):
        def decision_row(value):
            children = [line for line in original["public.transactions"].values() if line["parent_transaction_id"] == value["id"]]
            tags = [SimpleNamespace(id=link["tag_id"]) for link in original.get("public.transaction_tags",{}).values() if link["transaction_id"] == value["id"]]
            return SimpleNamespace(**value,tags=tags,splits=[decision_row(line) for line in children])
        return transaction_decisions(decision_row(row))
    updates = {}
    for old_id, new_id in pairs:
        old, new = account_rows[old_id], account_rows[new_id]
        if (not old["mask"] or old["mask"] != new["mask"] or old["type"] != new["type"] or old["kind"] != new["kind"] or old["currency"] != new["currency"]):
            raise MergeConflict("Account mask, type, kind and currency must line up")
        a, b = connections.get(old["connection_id"]), connections.get(new["connection_id"])
        if not a or not b or old["connection_id"] == new["connection_id"] or not old["provider_account_id"] or not new["provider_account_id"]:
            raise MergeConflict("Both accounts need distinct existing provider connections and identities")
        if a["institution_id"] and b["institution_id"]:
            same_institution = a["institution_id"] == b["institution_id"]
        else:
            same_institution = bool(normalize_merchant(a["institution_name"] or "")) and normalize_merchant(a["institution_name"] or "") == normalize_merchant(b["institution_name"] or "")
        if not same_institution:
            raise MergeConflict("Provider institutions do not line up")
        merged = merge_optional(old, new, ("opening_balance","interest_rate","minimum_payment","payment_category_id","statement_day","interest_applied_through","credit_limit","institution_name"), conflicts, f"account {old_id}")
        if old_id in policies.get("keep_old_owner", []):
            if old["owner_user_id"] == new["owner_user_id"]:
                raise MergeConflict(f"account {old_id}: unused keep-old-owner policy")
        elif old["owner_user_id"] != new["owner_user_id"]:
            conflicts.append(f"account {old_id}: conflicting owner (NULL means shared, not missing)")
        merged["name"]=merge_label(old,new,"name",label_choices.get("account_name",{}),conflicts,f"account {old_id}")
        if old_id in policies.get("keep_old_on_budget", []):
            if old["is_on_budget"] == new["is_on_budget"]:
                raise MergeConflict(f"account {old_id}: unused keep-old-on-budget policy")
        elif old["is_on_budget"] != new["is_on_budget"]:
            conflicts.append(f"account {old_id}: conflicting is_on_budget")
        merged.update(connection_id=new["connection_id"], provider_account_id=new["provider_account_id"], is_hidden=False, is_manual=False)
        for field in ("current_balance", "available_balance", "last_synced_at", "official_name", "subtype"):
            merged[field] = new[field]
        updates[("public.accounts", (old_id,))] = merged
        account_map[new_id] = old_id
        old_roots = [r for r in roots if r["account_id"] == old_id]
        new_roots = [r for r in roots if r["account_id"] == new_id]
        matched = match_transactions([r for r in old_roots if r["provider_transaction_id"]],
                                     [r for r in new_roots if r["provider_transaction_id"]],conflicts,decisions)
        for old_tx in old_roots:
            if old_tx["provider_transaction_id"]:
                updates[("public.transactions",(old_tx["id"],))] = {**old_tx,"reconnect_connection_id":new["connection_id"]}
        for old_tx, new_tx in matched:
            updates[("public.transactions", (old_tx["id"],))] = transaction_merge(old_tx, new_tx, set(allow_categories), conflicts)
            tx_map[new_tx["id"]] = old_tx["id"]
            old_lines = [r for r in original["public.transactions"].values() if r["parent_transaction_id"] == old_tx["id"]]
            new_lines = [r for r in original["public.transactions"].values() if r["parent_transaction_id"] == new_tx["id"]]
            if old_tx["is_split"] and new_tx["is_split"]:
                line_pairs = match_transactions(old_lines, new_lines, conflicts, decisions)
                if len(line_pairs) != len(old_lines) or len(line_pairs) != len(new_lines):
                    conflicts.append(f"transaction {old_tx['id']}: split allocations differ")
                for old_line, new_line in line_pairs:
                    updates[("public.transactions", (old_line["id"],))] = transaction_merge(old_line, new_line, set(allow_categories), conflicts)
                    tx_map[new_line["id"]] = old_line["id"]
            elif new_tx["is_split"]:
                updates[("public.transactions", (old_tx["id"],))]["is_split"] = True
        retired = {"connection_id": old["connection_id"], "provider_account_id": old["provider_account_id"],
                   "household_id": household, "account_id": old_id,
                   "created_at": old["updated_at"], "updated_at": old["updated_at"]}
        existing = state["public.retired_bank_accounts"].get(key(retired,schema["tables"]["public.retired_bank_accounts"]))
        if existing and existing["account_id"] != old_id:
            conflicts.append(f"account {old_id}: retired identity already belongs elsewhere")
        elif not existing:
            state["public.retired_bank_accounts"][key(retired,schema["tables"]["public.retired_bank_accounts"])] = retired
        pair_stats.append({"old":old_id,"new":new_id,"matched_roots":len(matched),"unmatched_old":len(old_roots)-len(matched),"new_only_roots":len(new_roots)-len(matched)})
    if set(label_choices.get("account_name",{}))-{old for old,_ in pairs}:
        raise MergeConflict("A label policy refers to a row outside the matched account/transaction pairs")
    for (table, pk), row in updates.items():
        state[table][pk] = row
    resolve_snapshots(state, schema, pairs, policies.get("resolve_snapshots", []), conflicts)
    deleted = {"public.accounts": set(account_map), "public.transactions": set(tx_map)}
    for table, column, parent in schema["references"]:
        mapping = account_map if parent == "public.accounts" else tx_map
        for pk, row in list(state[table].items()):
            if table in deleted and row.get("id") in deleted[table]:
                continue
            if row.get(column) not in mapping:
                continue
            if "household_id" in row and row["household_id"] != household:
                conflicts.append(f"{table}: cross-household reference")
                continue
            moved = {**row, column: mapping[row[column]]}
            new_key = key(moved, schema["tables"][table])
            if new_key != pk and new_key in state[table]:
                if state[table][new_key] != moved:
                    conflicts.append(f"{table}: conflicting primary-key reference")
                else:
                    if any(f["parent"] == table for f in schema["all_foreign_keys"]):
                        conflicts.append(f"{table}: duplicate reference has dependent foreign keys")
                    else:
                        del state[table][pk]
                continue
            del state[table][pk]
            state[table][new_key] = moved
    for table, ids in deleted.items():
        for pk, row in list(state[table].items()):
            if row["id"] in ids:
                del state[table][pk]
    # Detect uniqueness against untouched rows as well as the affected graph.
    for table, info in schema["tables"].items():
        changed = [r for pk,r in state[table].items() if original[table].get(pk) != r]
        if not changed:
            continue
        if any(index["complex"] for index in info["unique"]):
            conflicts.append(f"{table}: complex unique index needs a separately reviewed merge")
            continue
        all_rows = await read_rows(db, table)
        final = {key(r,info):r for r in all_rows}
        for pk in original[table]:
            final.pop(pk, None)
        final.update(state[table])
        for index in info["unique"]:
            seen = set()
            for row in final.values():
                values = tuple(dumps(row[c]) for c in index["columns"])
                if any(row[c] is None for c in index["columns"]):
                    continue
                if values in seen:
                    conflicts.append(f"{table}: conflicting unique reference ({', '.join(index['columns'])})")
                    break
                seen.add(values)
    changes = []
    for table, info in schema["tables"].items():
        # PK changes are explicit delete/insert journal entries.
        for pk in set(original[table]) | set(state[table]):
            before, after = original[table].get(pk), state[table].get(pk)
            if before != after:
                checked_row(before)
                checked_row(after)
                changes.append({"table":table,"pk":dict(zip(info["pk"],pk)),"before":before,"after":after})
    changes.sort(key=lambda c:(c["table"],dumps(c["pk"])))
    for change in changes:
        table=change["table"]
        if schema["tables"][table]["triggers"]:
            conflicts.append(f"{table}: custom triggers require separate side-effect review")
        incoming=[fk for fk in schema["all_foreign_keys"] if fk["parent"] == table]
        if change["after"] is None and table not in ("public.accounts","public.transactions") and incoming:
            conflicts.append(f"{table}: removing a reference with downstream foreign keys requires separate review")
        elif change["before"] and change["after"]:
            changed={column for column in change["before"] if change["before"][column] != change["after"][column]}
            if any(changed.intersection(fk["parent_columns"]) for fk in incoming):
                conflicts.append(f"{table}: changing a referenced key could cascade to unjournaled rows")
    before = await monthly_spent(db, household)
    after = await monthly_spent(db, household, changes)
    months = {month:{"before":before.get(month,Decimal(0)),"after":after.get(month,Decimal(0)),
                     "drop":before.get(month,Decimal(0))-after.get(month,Decimal(0))} for month in sorted(set(before)|set(after))}
    for month, target in (expected or {}).items():
        if abs(months.get(month,{"drop":Decimal(0)})["drop"]-Decimal(target)) > Decimal("0.01"):
            conflicts.append(f"{month}: spending drop differs from approved preview")
    for month, amounts in months.items():
        if expected is not None and month not in expected and abs(amounts["drop"]) > Decimal("0.01"):
            conflicts.append(f"{month}: unexpected affected spending month")
    plan = {"format":1,"operation":"merge_reconnected_accounts","version":VERSION,"household_id":household,
            "pairs":pairs,"pair_stats":pair_stats,"tables":schema["tables"],"changes":changes,
            "schema_digest":digest(schema),
            "before_hash":state_hash(original),"after_hash":state_hash(state),"months":months,
            "conflicts":sorted(set(conflicts)),"allow_categories":sorted(map(str,allow_categories)),
            "expected":expected,"label_choices":label_choices,"foreign_keys":schema["references"]}
    if policies:
        plan["approved_policies"] = policies
    plan["digest"] = digest(plan)
    return plan


def journal_path(pairs):
    return backup.backup_dir() / ("raven-account-merge-" + digest(sorted(map(list,pairs)))[:24] + ".json")


def write_journal(path, plan):
    path = Path(path)
    if not path.parent.is_dir():
        raise MergeConflict("Journal directory must already exist on persistent storage")
    for change in plan["changes"]:
        checked_row(change["before"])
        checked_row(change["after"])
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor,"w") as stream:
        os.fchmod(stream.fileno(),0o600)
        info = os.fstat(stream.fileno())
        if info.st_mode & 0o777 != 0o600 or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise MergeConflict("Journal private permissions could not be verified; no journal payload was written")
        stream.write(dumps({**plan,"prepared_at":datetime.now(timezone.utc).isoformat()}))
        stream.flush()
        os.fsync(stream.fileno())


def validate_journal(plan):
    if plan.get("format") != 1 or plan.get("operation") != "merge_reconnected_accounts" or plan.get("version") != "1.82.2":
        raise MergeConflict("Unsupported repair journal")
    payload = {k:v for k,v in plan.items() if k not in ("digest","prepared_at")}
    if digest(payload) != plan.get("digest"):
        raise MergeConflict("Repair journal digest does not match")


def validate_backup(name):
    manifest = next((info for info in backup.list_backups() if info.name == name), None)
    if not manifest or manifest.verify_ok is not True or not manifest.verified_at:
        raise MergeConflict("A restore-verified backup is required")
    now = datetime.now(timezone.utc)
    for stamp in (manifest.created_at, manifest.verified_at):
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None or not timedelta(0) <= now-parsed <= timedelta(hours=1):
            raise MergeConflict("Backup and restore verification must be less than one hour old")
    if manifest.app_version != VERSION or manifest.encryption_fingerprint != backup.encryption_fingerprint():
        raise MergeConflict("Backup version or encryption-key fingerprint does not match")
    if not manifest.sha256 or backup._digest(backup.resolve(name)) != manifest.sha256:
        raise MergeConflict("Backup checksum does not match")


async def mutate(db, table, before, after, pk):
    columns = sorted((after or before).keys())
    if before is None:
        names = ",".join(map(quoted,columns))
        await db.execute(text(f"INSERT INTO {relation(table)} ({names}) SELECT {names} FROM json_populate_record(NULL::{relation(table)}, CAST(:row AS json))"), {"row":dumps(after)})
    elif after is None:
        condition = " AND ".join(f"t.{quoted(k)} IS NOT DISTINCT FROM r.{quoted(k)}" for k in pk)
        await db.execute(text(f"DELETE FROM {relation(table)} t USING json_populate_record(NULL::{relation(table)}, CAST(:row AS json)) r WHERE {condition}"), {"row":dumps(before)})
    else:
        condition = " AND ".join(f"t.{quoted(k)} IS NOT DISTINCT FROM b.{quoted(k)}" for k in pk)
        setters = ",".join(f"{quoted(c)}=r.{quoted(c)}" for c in columns)
        await db.execute(text(f"UPDATE {relation(table)} t SET {setters} FROM json_populate_record(NULL::{relation(table)}, CAST(:after AS json)) r, json_populate_record(NULL::{relation(table)}, CAST(:before AS json)) b WHERE {condition}"), {"before":dumps(before),"after":dumps(after)})


def ordered_changes(plan):
    changes = plan["changes"]
    # References move before duplicate roots disappear. Old identities are
    # rebound only after the duplicate provider identities have been freed.
    reference_deletes = [c for c in changes if c["table"] not in ("public.accounts","public.transactions") and c["after"] is None]
    reference_updates = [c for c in changes if c["table"] not in ("public.accounts","public.transactions") and c["before"] is not None and c["after"] is not None]
    account_ids = {pair[1] for pair in plan["pairs"]}
    moved_tx = [c for c in changes if c["table"] == "public.transactions" and c["after"] is not None and
                (c["before"]["account_id"] in account_ids or c["before"]["parent_transaction_id"] != c["after"]["parent_transaction_id"])]
    tx_deletes = sorted([c for c in changes if c["table"] == "public.transactions" and c["after"] is None],
                        key=lambda c:c["before"]["parent_transaction_id"] is None)
    tx_updates = [c for c in changes if c["table"] == "public.transactions" and c["after"] is not None and c not in moved_tx]
    account_deletes = [c for c in changes if c["table"] == "public.accounts" and c["after"] is None]
    account_updates = [c for c in changes if c["table"] == "public.accounts" and c["after"] is not None]
    inserts = [c for c in changes if c["before"] is None]
    return reference_deletes+reference_updates+moved_tx+tx_deletes+tx_updates+account_deletes+account_updates+inserts


async def verify_plan_state(db, plan, which):
    schema = await catalog(db)
    if digest(schema) != plan.get("schema_digest"):
        raise MergeConflict("Database schema differs from the repair journal")
    state = await context(db,schema,plan["pairs"])
    if state_hash(state) != plan[which+"_hash"]:
        raise MergeConflict(f"Current rows differ from journal {which}-state; no changes were made")


async def apply_plan(db, plan, *, path, reviewed_plan, verified_backup):
    validate_journal(plan)
    if VERSION != "1.82.2":
        raise MergeConflict("Deploy and verify version1.82.2 before applying a repair")
    if plan["conflicts"]:
        raise MergeConflict("Unexpected conflicts prevent repair")
    if not plan["expected"]:
        raise MergeConflict("Explicit expected per-month spending drops are required")
    if reviewed_plan != plan["digest"]:
        raise MergeConflict("The reviewed dry-run digest no longer matches")
    validate_backup(verified_backup)
    await verify_plan_state(db,plan,"before")
    write_journal(path,plan)
    for _, new in plan["pairs"]:
        await db.execute(text("UPDATE accounts SET provider_account_id=NULL WHERE id=:id"), {"id":uuid.UUID(new)})
    for change in ordered_changes(plan):
        await mutate(db,change["table"],change["before"],change["after"],plan["tables"][change["table"]]["pk"])
    await verify_plan_state(db,plan,"after")
    actual = await monthly_spent(db,plan["household_id"])
    if any(actual.get(month,Decimal(0)) != amounts["after"] for month,amounts in plan["months"].items()):
        raise MergeConflict("Applied spending differs from the reviewed plan")


async def rollback_plan(db, plan):
    validate_journal(plan)
    for table in ("public.accounts","public.transactions"):
        await db.execute(text(f"LOCK TABLE {relation(table)} IN EXCLUSIVE MODE"))
    for table in sorted(plan["tables"]):
        await db.execute(text(f"LOCK TABLE {relation(table)} IN EXCLUSIVE MODE"))
    await verify_plan_state(db,plan,"after")
    # Free the new provider identities before reinserting the removed accounts.
    for old, _ in plan["pairs"]:
        await db.execute(text("UPDATE accounts SET provider_account_id=NULL WHERE id=:id"), {"id":uuid.UUID(old)})
    for change in reversed(ordered_changes(plan)):
        await mutate(db,change["table"],change["after"],change["before"],plan["tables"][change["table"]]["pk"])
    await verify_plan_state(db,plan,"before")


def summary(plan, status="dry_run", path=None):
    changed_by_table={table:sum(c["table"]==table for c in plan["changes"]) for table in sorted({c["table"] for c in plan["changes"]})}
    removed_by_table={table:sum(c["table"]==table and c["after"] is None for c in plan["changes"]) for table in changed_by_table}
    return {"status":status,"version":VERSION,"household_id":plan["household_id"],
            "pairs":plan["pair_stats"],"plan_digest":plan["digest"],"months":plan["months"],
            "conflicts":plan["conflicts"],"changed_rows":len(plan["changes"]),
            "removed_rows":sum(c["after"] is None for c in plan["changes"]),
            "changed_rows_by_table":changed_by_table,"removed_rows_by_table":removed_by_table,
            "foreign_keys_inspected":plan["foreign_keys"],"journal":str(path) if path else None,
            **({"approved_policies":plan["approved_policies"]} if plan.get("approved_policies") else {})}


def expected_values(values):
    result = {}
    for value in values:
        month, amount = value.split("=",1)
        parsed = date.fromisoformat(month+"-01")
        number = Decimal(amount)
        if not number.is_finite() or number < 0 or parsed.isoformat() in result:
            raise ValueError("Expected drops must be unique finite nonnegative amounts")
        result[parsed.isoformat()] = number
    return result


async def run(args):
    policy_values = {field:getattr(args,field,[]) for field in ("keep_old_owner","keep_old_on_budget")}
    policy_values["resolve_snapshots"] = getattr(args,"resolve_snapshot",[])
    if args.rollback:
        if any(policy_values.values()):
            raise MergeConflict("Rollback cannot be combined with new merge policy selectors")
        plan = loads(Path(args.rollback).read_text())
        async with SessionLocal() as db, db.begin():
            await db.execute(text("SELECT id FROM households WHERE id=:id FOR UPDATE"), {"id":uuid.UUID(plan["household_id"])})
            await rollback_plan(db,plan)
        return summary(plan,"rolled_back",args.rollback)
    if len(args.old) != len(args.new) or not args.old:
        raise MergeConflict("Supply matching --old and --new account IDs")
    pairs = list(zip(args.old,args.new))
    policies = approved_policies(policy_values,pairs)
    path = Path(args.journal) if args.journal else journal_path(pairs)
    async with SessionLocal() as db, db.begin():
        present = (await db.execute(text("SELECT count(*) FROM accounts WHERE id::text=ANY(:ids)"), {"ids":args.new})).scalar_one()
        if present == 0 and path.is_file():
            previous = loads(path.read_text())
            validate_journal(previous)
            if previous["pairs"] != [list(pair) for pair in pairs]:
                raise MergeConflict("Existing journal belongs to different account pairs")
            if policies and policies != previous.get("approved_policies",{}):
                raise MergeConflict("Requested policies differ from the completed repair journal")
            await verify_plan_state(db,previous,"after")
            result=summary(previous,"already_applied",path)
            result.update(changed_rows=0,removed_rows=0,changed_rows_by_table={},removed_rows_by_table={})
            return result
        labels={"account_name":{}}
        for field,choice,values in (("account_name","old",args.keep_old_account_name),("account_name","new",args.use_new_account_name)):
            for identity in values:
                identity=str(uuid.UUID(identity))
                if identity in labels[field] and labels[field][identity] != choice:
                    raise MergeConflict("The same row has conflicting label policy flags")
                labels[field][identity]=choice
        plan = await build_plan(db,pairs,args.keep_old_category,expected_values(args.expected_drop) if args.expected_drop else None,labels,policies)
        if args.apply:
            await apply_plan(db,plan,path=path,reviewed_plan=args.reviewed_plan,verified_backup=args.verified_backup)
            return summary(plan,"applied",path)
        return summary(plan)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--old",action="append",default=[],type=str)
    parser.add_argument("--new",action="append",default=[],type=str)
    parser.add_argument("--keep-old-category",action="append",default=[])
    for flag in ("keep-old-account-name","use-new-account-name"):
        parser.add_argument("--"+flag,action="append",default=[],metavar="OLD_ROW_UUID")
    for flag in ("keep-old-owner","keep-old-on-budget"):
        parser.add_argument("--"+flag,action="append",default=[],metavar="OLD_ACCOUNT_UUID")
    parser.add_argument("--resolve-snapshot",action="append",default=[],metavar="OLD_ACCOUNT_UUID=YYYY-MM-DD")
    parser.add_argument("--expected-drop",action="append",default=[],metavar="YYYY-MM=AMOUNT")
    parser.add_argument("--journal")
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--reviewed-plan")
    parser.add_argument("--verified-backup")
    parser.add_argument("--rollback")
    args = parser.parse_args()
    if args.rollback and (args.apply or args.old or args.new):
        parser.error("Rollback cannot be combined with a merge")
    try:
        async def command():
            try:
                return await run(args)
            finally:
                await engine.dispose()
        result = asyncio.run(command())
    except Exception as exc:
        detail=str(exc) if isinstance(exc,(MergeConflict,ValueError,OSError)) else f"Repair outcome is unconfirmed ({type(exc).__name__}); check the journal and account state before retrying, and do not disconnect a bank connection"
        print(dumps({"status":"stopped","error":detail}))
        raise SystemExit(2) from None
    print(dumps(result))
    if result.get("conflicts"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
