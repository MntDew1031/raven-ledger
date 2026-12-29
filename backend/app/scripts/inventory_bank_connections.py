"""Read-only operator inventory; deliberately selects no credential columns."""
import argparse
import asyncio
from collections import defaultdict
from datetime import datetime, timezone
import json
import uuid

from sqlalchemy import select, text
from sqlalchemy.orm import aliased

from app.database import SessionLocal
from app.models import Account, Household, InstitutionConnection, User
from app.services.merchants import normalize_merchant
from app.version import VERSION


async def inventory(db, *, household_id=None, account_id=None):
    if (household_id is None) == (account_id is None):
        raise ValueError("Select exactly one household or account")
    if account_id is not None:
        household_id = await db.scalar(select(Account.household_id).where(Account.id == account_id))
    household = await db.get(Household, household_id) if household_id else None
    if household is None or household.is_sandbox:
        raise ValueError("A real household was not found")
    rows = (await db.execute(select(
        InstitutionConnection.id, InstitutionConnection.institution_id,
        InstitutionConnection.institution_name, InstitutionConnection.provider_item_id,
        InstitutionConnection.linked_by_user_id, User.display_name.label("linked_by_name"),
        InstitutionConnection.status, InstitutionConnection.error_code,
        InstitutionConnection.last_synced_at,
    ).outerjoin(User, User.id == InstitutionConnection.linked_by_user_id)
        .where(InstitutionConnection.household_id == household_id)
        .order_by(InstitutionConnection.institution_name, InstitutionConnection.created_at))).mappings().all()
    owner = aliased(User)
    accounts = (await db.execute(select(
        Account.id, Account.connection_id, Account.name, Account.mask,
        Account.type, Account.kind, Account.currency, Account.is_hidden,
        Account.owner_user_id, owner.display_name.label("owner_name"),
    ).outerjoin(owner, owner.id == Account.owner_user_id)
        .where(Account.household_id == household_id)
        .order_by(Account.name, Account.id))).mappings().all()
    by_connection = defaultdict(list)
    for account in accounts:
        by_connection[account["connection_id"]].append(dict(account))
    connections = [{**row, "accounts": by_connection[row["id"]]} for row in rows]
    groups = defaultdict(list)
    for connection in connections:
        groups[normalize_merchant(connection["institution_name"] or "")].append(connection)
    assessments = []
    for institution, group in groups.items():
        if len(group) < 2:
            continue
        owners = [{account["owner_user_id"] for account in connection["accounts"]} for connection in group]
        identities = [{(account["mask"], account["type"], account["currency"])
                       for account in connection["accounts"] if account["mask"]} for connection in group]
        overlaps = any(identities[i] & identities[j] for i in range(len(group)) for j in range(i + 1, len(group)))
        distinct_owners = (all(owners) and all(None not in values for values in owners)
                           and all(not owners[i] & owners[j] for i in range(len(group)) for j in range(i + 1, len(group))))
        assessments.append({"institution": institution,
            "connection_ids": [connection["id"] for connection in group],
            "recorded_owners_are_distinct": bool(distinct_owners),
            "overlapping_mask_type_currency": overlaps,
            "conclusion": ("Matching masked account identifiers: investigate duplicates; masks alone are not proof."
                if overlaps else "Different recorded owners and no matching masked identifiers."
                if distinct_owners else "Ownership or account identity is insufficient to classify; do not assume duplicates.")})
    return {"captured_at": datetime.now(timezone.utc).isoformat(), "app_version": VERSION,
        "household_id": household_id, "raven_connection_count": len(connections),
        "plaid_trial_slots_used": None,
        "trial_count_note": "Read the Plaid Dashboard for cumulative Trial usage; item/remove does not reclaim a Trial slot.",
        "connections": connections, "ownership_assessments": assessments}


def render_table(report):
    def cell(value):
        return str(value if value is not None else "Unrecorded").replace("|", "\\|").replace("\n", " ")
    lines = ["Institution | Plaid item ID | Accounts / masks / recorded owners | Linked by | Status | Last sync (UTC)",
             "--- | --- | --- | --- | --- | ---"]
    for row in report["connections"]:
        accounts = "; ".join(f"{a['name']} …{a['mask'] or '?'} — {a['owner_name'] or 'Shared/unassigned'}"
                             + (" (hidden)" if a["is_hidden"] else "") for a in row["accounts"]) or "No accounts"
        lines.append(" | ".join(cell(value) for value in (row["institution_name"], row["provider_item_id"],
            accounts, row["linked_by_name"], row["status"] + (f" / {row['error_code']}" if row["error_code"] else ""), row["last_synced_at"])))
    return "\n".join(lines)


async def run(args):
    async with SessionLocal() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        report = await inventory(db, household_id=args.household, account_id=args.account)
    print(render_table(report) if args.format == "markdown" else json.dumps(report, default=str, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--household", type=uuid.UUID)
    selection.add_argument("--account", type=uuid.UUID, help="Derive household from this explicit account ID, including hidden accounts")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except Exception:
        raise SystemExit("Inventory could not be read; no changes made. Check the selected household and backend access.") from None


if __name__ == "__main__":
    main()
