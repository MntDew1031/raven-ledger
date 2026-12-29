import json
import hashlib
import hmac
import time
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import plaid
import jwt
from plaid.api import plaid_api
from plaid.model.accounts_get_request import AccountsGetRequest
from plaid.model.country_code import CountryCode
from plaid.model.item_public_token_exchange_request import (
    ItemPublicTokenExchangeRequest,
)
from plaid.model.item_remove_request import ItemRemoveRequest
from plaid.model.item_get_request import ItemGetRequest
from plaid.model.link_token_create_request import LinkTokenCreateRequest
from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
from plaid.model.products import Products
from plaid.model.transactions_sync_request import TransactionsSyncRequest
from plaid.model.webhook_verification_key_get_request import (
    WebhookVerificationKeyGetRequest,
)
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models import (
    Account,
    AccountKind,
    AccountType,
    Household,
    InstitutionConnection,
    RetiredBankAccount,
    Transaction,
)
from app.security import decrypt_secret, encrypt_secret
from app.services.merchants import merchant_identities, normalize_merchant
from app.services.reconnect_decisions import transaction_decisions
from app.services.net_worth import record_net_worth_snapshot

settings = get_settings()
_webhook_keys: dict[str, tuple[dict, float]] = {}
REAUTHENTICATION_CODES = {"ITEM_LOGIN_REQUIRED", "PENDING_EXPIRATION", "PENDING_DISCONNECT"}


def plaid_client() -> plaid_api.PlaidApi:
    if not settings.plaid_client_id or not settings.plaid_secret:
        raise RuntimeError("Plaid credentials are not configured")
    host = (
        plaid.Environment.Sandbox
        if settings.plaid_environment == "sandbox"
        else plaid.Environment.Production
    )
    configuration = plaid.Configuration(
        host=host,
        api_key={
            "clientId": settings.plaid_client_id,
            "secret": settings.plaid_secret,
        },
    )
    return plaid_api.PlaidApi(plaid.ApiClient(configuration))


def _link_options() -> dict:
    """
    Optional Link parameters. `redirect_uri` is what lets an OAuth institution
    return the user to Raven Ledger after they authenticate at their bank,
    which is required for OAuth banks in a mobile browser. Plaid rejects the
    request if either value is sent empty, so absent keys stay absent.
    """
    options: dict = {}
    if settings.plaid_webhook_url:
        options["webhook"] = settings.plaid_webhook_url
    if settings.plaid_redirect_uri:
        options["redirect_uri"] = settings.plaid_redirect_uri
    return options


def create_link_token(user_id: uuid.UUID) -> str:
    optional = _link_options()
    request = LinkTokenCreateRequest(
        products=[
            Products("transactions"),
        ],
        optional_products=[
            Products("investments"),
            Products("liabilities"),
        ],
        client_name="Raven Ledger",
        country_codes=[CountryCode("US")],
        language="en",
        user=LinkTokenCreateRequestUser(client_user_id=str(user_id)),
        **optional,
    )
    return plaid_client().link_token_create(request).to_dict()["link_token"]


def create_update_link_token(
    user_id: uuid.UUID,
    encrypted_access_token: str,
) -> str:
    optional = _link_options()
    request = LinkTokenCreateRequest(
        client_name="Raven Ledger",
        country_codes=[CountryCode("US")],
        language="en",
        user=LinkTokenCreateRequestUser(client_user_id=str(user_id)),
        access_token=decrypt_secret(encrypted_access_token),
        **optional,
    )
    return plaid_client().link_token_create(request).to_dict()["link_token"]


def plaid_error_details(exc: Exception) -> tuple[str, str]:
    body = getattr(exc, "body", None)
    if body:
        try:
            payload = json.loads(body)
            code = payload.get("error_code") or "PLAID_ERROR"
            message = (
                payload.get("display_message")
                or payload.get("error_message")
                or "Plaid could not complete the request"
            )
            return str(code), str(message)
        except (TypeError, ValueError):
            pass
    return "PLAID_ERROR", "Plaid could not complete the request"


def verify_webhook(payload: bytes, verification_token: str | None) -> bool:
    if not verification_token:
        return False
    try:
        header = jwt.get_unverified_header(verification_token)
        if header.get("alg") != "ES256" or not header.get("kid"):
            return False
        key_id = str(header["kid"])
        cached = _webhook_keys.get(key_id)
        if cached and cached[1] > time.time():
            key = cached[0]
        else:
            response = plaid_client().webhook_verification_key_get(
                WebhookVerificationKeyGetRequest(key_id=key_id)
            ).to_dict()
            key = response["key"]
            expired_at = key.get("expired_at")
            if expired_at is not None and float(expired_at) <= time.time():
                return False
            _webhook_keys[key_id] = (key, time.time() + 24 * 60 * 60)

        public_key = jwt.algorithms.ECAlgorithm.from_jwk(json.dumps(key))
        claims = jwt.decode(
            verification_token,
            public_key,
            algorithms=["ES256"],
            options={
                "require": ["iat", "request_body_sha256"],
                "verify_exp": False,
            },
        )
        issued_at = float(claims["iat"])
        now = time.time()
        if issued_at > now + 30 or now - issued_at > 5 * 60:
            return False
        expected_hash = str(claims["request_body_sha256"])
        actual_hash = hashlib.sha256(payload).hexdigest()
        return hmac.compare_digest(actual_hash, expected_hash)
    except (KeyError, TypeError, ValueError, jwt.PyJWTError, plaid.ApiException):
        return False


async def exchange_public_token(
    db: AsyncSession,
    household_id: uuid.UUID,
    public_token: str,
    institution_name: str | None,
    linked_by_user_id: uuid.UUID | None = None,
) -> InstitutionConnection:
    response = plaid_client().item_public_token_exchange(
        ItemPublicTokenExchangeRequest(public_token=public_token)
    ).to_dict()
    connection = InstitutionConnection(
        household_id=household_id,
        provider_item_id=response["item_id"],
        institution_name=institution_name,
        encrypted_access_token=encrypt_secret(response["access_token"]),
        linked_by_user_id=linked_by_user_id,
    )
    db.add(connection)
    await db.commit()
    await db.refresh(connection)
    return connection


async def remove_connection(
    db: AsyncSession,
    connection: InstitutionConnection,
    remove_remote: bool = True,
) -> None:
    if remove_remote:
        # Historical sandbox copies must never revoke the real bank's item.
        # Local-only removal remains available to clean up those old copies.
        await require_bank_sync_enabled(db, connection.household_id)
        plaid_client().item_remove(
            ItemRemoveRequest(
                access_token=decrypt_secret(connection.encrypted_access_token)
            )
        )
    accounts = (
        await db.scalars(
            select(Account).where(Account.connection_id == connection.id)
        )
    ).all()
    for account in accounts:
        account.connection_id = None
        account.provider_account_id = None
        account.is_manual = True
        account.last_synced_at = None
    await db.delete(connection)
    await db.commit()


def _account_kind(account_type: str) -> AccountKind:
    return (
        AccountKind.liability
        if account_type in {"credit", "loan"}
        else AccountKind.asset
    )


def _account_type(account_type: str, subtype: str | None) -> AccountType:
    if account_type == "depository":
        return (
            AccountType.savings
            if subtype in {"savings", "money market"}
            else AccountType.checking
        )
    if account_type == "credit":
        return AccountType.credit
    if account_type == "investment":
        return AccountType.investment
    if subtype == "mortgage":
        return AccountType.mortgage
    if account_type == "loan":
        return AccountType.debt
    return AccountType.other


def _provider_category(item: dict) -> str | None:
    """
    Plaid's own categorization, kept verbatim.

    The SDK returns `personal_finance_category` as an object on live responses
    and a plain dict on replayed ones, so both are read. The detailed code is
    preferred: `FOOD_AND_DRINK_GROCERIES` distinguishes a supermarket from a
    restaurant, while its primary does not.
    """
    raw = item.get("personal_finance_category")
    if raw is None:
        return None
    if isinstance(raw, dict):
        value = raw.get("detailed") or raw.get("primary")
    else:
        value = getattr(raw, "detailed", None) or getattr(raw, "primary", None)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:120]


def _transactions_sync_request(
    access_token: str, cursor: str | None
) -> TransactionsSyncRequest:
    """
    Build a `/transactions/sync` request.

    A newly linked institution has no cursor yet. The Plaid SDK types `cursor`
    as `str` and rejects `None` outright, so the very first sync has to omit the
    field rather than pass an empty value.
    """
    if cursor:
        return TransactionsSyncRequest(
            access_token=access_token, cursor=cursor, count=500
        )
    return TransactionsSyncRequest(access_token=access_token, count=500)


class TransactionSyncConflict(RuntimeError):
    """Provider identities cannot be reconciled without discarding a decision."""

    code = "SYNC_IDENTITY_CONFLICT"


class SplitAmountChanged(TransactionSyncConflict):
    """A household must explicitly reconsider its existing split allocation."""

    code = "SYNC_SPLIT_AMOUNT_CHANGED"


class ReauthenticationRequired(TransactionSyncConflict):
    def __init__(self, code: str):
        super().__init__("Reconnect this existing connection before syncing again")
        self.code = code


class SandboxBankSyncDisabled(TransactionSyncConflict):
    code = "SANDBOX_BANK_SYNC_DISABLED"


async def require_bank_sync_enabled(db: AsyncSession, household_id: uuid.UUID) -> None:
    if await db.scalar(select(Household.is_sandbox).where(Household.id == household_id)):
        raise SandboxBankSyncDisabled("Bank synchronization is disabled for sandbox households")


def _transaction_updates(items: list[dict]) -> list[dict]:
    """Keep the latest payload and explicit lineage from the complete update.

    Plaid can put a pending removal and its posted addition on separate pages.
    Validate the whole set before changing rows, including repeated IDs in
    added/modified. An absent later linkage does not erase an explicit one.
    """
    updates: dict[tuple[str, str], dict] = {}
    predecessors: dict[tuple[str, str], str] = {}
    successors: dict[tuple[str, str], str] = {}
    identity_accounts: dict[str, str] = {}
    for item in items:
        account_id, identifier = item["account_id"], item["transaction_id"]
        if identity_accounts.setdefault(identifier, account_id) != account_id:
            raise TransactionSyncConflict("Sync conflict: a transaction identity belongs to different accounts")
        key = (account_id, identifier)
        updates[key] = item
        pending_id = item.get("pending_transaction_id")
        if item.get("pending", False) or not pending_id:
            continue
        if identity_accounts.setdefault(pending_id, account_id) != account_id:
            raise TransactionSyncConflict("Sync conflict: pending linkage crosses bank accounts")
        if (
            pending_id == identifier
            or predecessors.get(key, pending_id) != pending_id
            or successors.get((account_id, pending_id), identifier) != identifier
        ):
            raise TransactionSyncConflict("Sync conflict: inconsistent pending transaction linkage")
        predecessors[key] = pending_id
        successors[(account_id, pending_id)] = identifier
    return [
        {**item, "pending_transaction_id": predecessors.get(key, item.get("pending_transaction_id"))}
        for key, item in updates.items()
    ]


async def _apply_transaction_update(
    db: AsyncSession,
    household_id: uuid.UUID,
    connection_id: uuid.UUID,
    account_id: uuid.UUID,
    item: dict,
) -> None:
    """Promote a linked pending row in place; update only provider-owned fields."""
    identifier = item["transaction_id"]
    pending_id = item.get("pending_transaction_id") if not item.get("pending", False) else None
    identifiers = [identifier] + ([pending_id] if pending_id else [])
    rows = (
        await db.scalars(
            select(Transaction)
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Transaction.household_id == household_id,
                Account.connection_id == connection_id,
                Transaction.provider_transaction_id.in_(identifiers),
            )
            .order_by(Transaction.id)
            .with_for_update(of=Transaction)
            .execution_options(populate_existing=True)
            .options(selectinload(Transaction.splits))
        )
    ).all()
    if any(row.account_id != account_id for row in rows):
        # Never donate a different account's decision or let the subsequent
        # pending-removal pass erase it after an inconsistent provider link.
        raise TransactionSyncConflict("Sync conflict: pending or posted identity belongs to another account")
    by_provider = {row.provider_transaction_id: row for row in rows}
    transaction = by_provider.get(identifier)
    predecessor = by_provider.get(pending_id) if pending_id else None
    if predecessor is not None:
        if transaction is not None or not predecessor.pending:
            raise TransactionSyncConflict(
                "Sync conflict: both pending and posted identities already exist, "
                "or the linked transaction is no longer pending"
            )
        transaction = predecessor
    if transaction is None:
        transaction = Transaction(household_id=household_id, account_id=account_id)
        db.add(transaction)
    elif (
        pending_id
        and transaction.pending_provider_transaction_id not in (None, pending_id)
    ):
        raise TransactionSyncConflict("Sync conflict: the posted transaction has different pending lineage")

    # Plaid uses positive outflow; Raven uses negative outflow. An amount a
    # person corrected remains theirs, including when the provider ID changes.
    amount = -Decimal(str(item["amount"]))
    if transaction.amount_overridden:
        amount = transaction.amount
    if transaction.is_split and amount != transaction.amount:
        # Inventing a new allocation or dropping the split would both silently
        # change the budget. Leave the existing decision intact and fail the
        # sync, so the household can explicitly resolve the changed total.
        raise SplitAmountChanged("Sync conflict: a split transaction's bank amount changed")

    transaction.provider_transaction_id = identifier
    if pending_id:
        transaction.pending_provider_transaction_id = pending_id
    transaction.amount = amount
    transaction.original_description = item.get("original_description") or item["name"]
    if not transaction.merchant_overridden:
        transaction.merchant_name = item.get("merchant_name") or item.get("name")
        transaction.normalized_merchant = normalize_merchant(
            transaction.merchant_name or transaction.original_description
        )
    transaction.currency = item.get("iso_currency_code") or "USD"
    transaction.posted_date = item["date"]
    transaction.authorized_date = item.get("authorized_date")
    transaction.pending = item.get("pending", False)
    transaction.provider_category = _provider_category(item)
    if transaction.is_split:
        # Lines retain their IDs, amounts, categories, notes, tags, and review.
        # Their date/pending state belongs to the same bank charge as the parent.
        for line in transaction.splits:
            line.merchant_name = transaction.merchant_name
            line.original_description = transaction.original_description
            line.normalized_merchant = transaction.normalized_merchant
            line.posted_date = transaction.posted_date
            line.authorized_date = transaction.authorized_date
            line.pending = transaction.pending
            line.provider_category = transaction.provider_category


async def _reconnect_account(db: AsyncSession, connection: InstitutionConnection, item: dict, client) -> Account | None:
    """Only a new feed may claim an unambiguous account from a previous feed."""
    if connection.cursor is not None or not item.get("mask") or not connection.linked_by_user_id:
        return None
    candidates = (await db.scalars(select(Account).where(
        Account.household_id == connection.household_id,
        Account.mask == item["mask"],
        Account.type == _account_type(item["type"], item.get("subtype")),
        Account.currency == (item["balances"].get("iso_currency_code") or "USD"),
    ).order_by(Account.id).with_for_update())).all()
    matches = []
    for account in candidates:
        if account.owner_user_id not in (None, connection.linked_by_user_id):
            continue
        previous = await db.get(InstitutionConnection, account.connection_id) if account.connection_id else None
        if previous is None:
            if normalize_merchant(account.institution_name or "") == normalize_merchant(connection.institution_name or ""):
                raise TransactionSyncConflict("Reconnect conflict: a matching manual account needs operator review")
            continue
        if account.owner_user_id is None and previous.linked_by_user_id != connection.linked_by_user_id:
            continue
        for candidate in (connection, previous):
            if candidate.institution_id is None:
                # Fetch only for a possible reconnect, after exchange has
                # persisted the token so a failed lookup remains retryable.
                payload = client.item_get(ItemGetRequest(access_token=decrypt_secret(candidate.encrypted_access_token))).to_dict()
                candidate.institution_id = payload["item"].get("institution_id")
        if connection.institution_id and connection.institution_id == previous.institution_id:
            matches.append(account)
    if len(matches) > 1 or (matches and matches[0].connection_id == connection.id):
        raise TransactionSyncConflict("Reconnect conflict: bank account identity is ambiguous")
    return matches[0] if matches else None


async def _reconnect_transactions(db: AsyncSession, household_id: uuid.UUID, account_id: uuid.UUID,
                                  connection_id: uuid.UUID, items: list[dict]) -> None:
    """Rebind unique matches or equal groups with identical stored decisions."""
    rows = (await db.scalars(select(Transaction).where(
        Transaction.household_id == household_id, Transaction.account_id == account_id,
        Transaction.parent_transaction_id.is_(None),
        Transaction.provider_transaction_id.is_not(None),
        Transaction.reconnect_connection_id == connection_id,
    ).order_by(Transaction.posted_date, Transaction.id).with_for_update().options(
        selectinload(Transaction.tags),
        selectinload(Transaction.splits).selectinload(Transaction.tags),
    ))).all()
    referenced_ids = {item["transaction_id"] for item in items} | {
        item["pending_transaction_id"] for item in items
        if not item.get("pending", False) and item.get("pending_transaction_id")
    }
    # A previously reconciled pending row still owns its bank ID and explicit lineage.
    known_rows = (await db.scalars(select(Transaction).where(
        Transaction.household_id == household_id, Transaction.account_id == account_id,
        Transaction.parent_transaction_id.is_(None),
        Transaction.provider_transaction_id.in_(referenced_ids),
    ).with_for_update())).all()
    known = {row.provider_transaction_id: row for row in known_rows}
    claimed = {row.id for row in known_rows}
    matches = []
    recognized = []
    groups: dict[tuple, list[dict]] = {}
    by_id = {row.id: row for row in rows}
    for item in items:
        identifiers = [item["transaction_id"]]
        if not item.get("pending", False) and item.get("pending_transaction_id"):
            identifiers.append(item["pending_transaction_id"])
        existing = [known[identifier] for identifier in identifiers if identifier in known]
        if existing:
            if any(row.currency != (item.get("iso_currency_code") or "USD") for row in existing):
                raise TransactionSyncConflict("Reconnect conflict: a transaction currency changed")
            recognized.extend(existing)
            continue
        posted = item["date"] if isinstance(item["date"], date) else date.fromisoformat(item["date"])
        merchants = merchant_identities(item.get("merchant_name"), item.get("original_description") or item["name"])
        amount = -Decimal(str(item["amount"]))
        candidates = []
        for row in rows:
            if not (merchant_identities(row.merchant_name, row.original_description) & merchants):
                continue
            exact_date = row.posted_date == posted and row.pending == item.get("pending", False)
            # Without an authorization date, only a three-day promotion is
            # inferred; older plausible pending rows require operator review.
            pending_predecessor = row.pending and not item.get("pending", False) and posted >= row.posted_date
            promotion = pending_predecessor and (posted - row.posted_date).days <= 3
            if pending_predecessor and item.get("authorized_date"):
                authorized = item["authorized_date"]
                if isinstance(authorized, str):
                    authorized = date.fromisoformat(authorized)
                promotion = authorized in (row.authorized_date, row.posted_date)
            elif pending_predecessor and not promotion:
                # shortcut: stale pending rows pause similar purchases; require bank lineage before relaxing.
                raise TransactionSyncConflict("Reconnect conflict: an older pending transaction needs operator review")
            if not (exact_date or promotion):
                continue
            if row.currency != (item.get("iso_currency_code") or "USD"):
                raise TransactionSyncConflict("Reconnect conflict: a transaction currency changed")
            if row.amount_overridden and row.amount != amount:
                raise TransactionSyncConflict("Reconnect conflict: a corrected bank amount needs operator review")
            if row.amount != amount and (promotion or row.is_split):
                if row.is_split:
                    raise SplitAmountChanged("Reconnect conflict: a split transaction's bank amount changed")
                raise TransactionSyncConflict("Reconnect conflict: a pending bank amount changed; operator review is required")
            if row.amount == amount:
                candidates.append(row)
        if any(row.id in claimed for row in candidates):
            raise TransactionSyncConflict("Reconnect conflict: historical transaction match is ambiguous")
        if candidates:
            groups.setdefault(tuple(row.id for row in candidates), []).append(item)
    for identifiers, incoming in groups.items():
        candidates = [by_id[identifier] for identifier in identifiers]
        if (len(incoming) != len(candidates)
                or any(row.id in claimed for row in candidates)
                or (len(candidates) > 1 and (
                    len({normalize_merchant(row.merchant_name or row.original_description) for row in candidates}) != 1
                    or len({normalize_merchant(item.get("merchant_name") or item["name"]) for item in incoming}) != 1
                    or any(transaction_decisions(row) != transaction_decisions(candidates[0])
                           for row in candidates[1:])
                ))):
            raise TransactionSyncConflict("Reconnect conflict: purchase counts or stored decisions differ")
        incoming.sort(key=lambda item: (str(item["date"]), item["transaction_id"]))
        for row, item in zip(candidates, incoming, strict=True):
            claimed.add(row.id)
            matches.append((row, item))
    for row in recognized:
        row.reconnect_connection_id = None
    for row, item in matches:
        row.provider_transaction_id = item["transaction_id"]
        row.reconnect_connection_id = None
        # The old pending ID belonged to another item, so it cannot describe
        # the new feed's lineage. All household-owned fields stay in place.
        row.pending_provider_transaction_id = None
    await db.flush()


async def sync_connection(
    db: AsyncSession, connection: InstitutionConnection
) -> int:
    # Lock the household before any item: a reconnect can also touch the old
    # item, so the opposite order would deadlock two concurrent sync jobs.
    await db.scalar(select(Household.id).where(Household.id == connection.household_id).with_for_update())
    # Webhooks, a manual sync, and the scheduled safety net can overlap. Lock
    # before reading the cursor/provider so an older job cannot replay an old
    # snapshot over a newer one. Refresh even if the caller already loaded it.
    connection = await db.scalar(
        select(InstitutionConnection)
        .where(
            InstitutionConnection.id == connection.id,
            InstitutionConnection.household_id == connection.household_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if connection is None:
        raise TransactionSyncConflict("Sync conflict: the bank connection no longer exists")
    # Historical data may still contain a connection in a sandbox. Never let
    # a queued job use it to contact the provider, regardless of API/UI guards.
    await require_bank_sync_enabled(db, connection.household_id)
    if connection.error_code in REAUTHENTICATION_CODES:
        raise ReauthenticationRequired(connection.error_code)
    client = plaid_client()
    access_token = decrypt_secret(connection.encrypted_access_token)
    cursor = connection.cursor
    added: list[dict] = []
    modified: list[dict] = []
    removed: list[dict] = []
    account_payload: dict[str, dict] = {}

    account_response = client.accounts_get(
        AccountsGetRequest(access_token=access_token)
    ).to_dict()
    for account in account_response.get("accounts", []):
        account_payload[account["account_id"]] = account

    while True:
        response = client.transactions_sync(
            _transactions_sync_request(access_token, cursor)
        ).to_dict()
        for account in response.get("accounts", []):
            account_payload[account["account_id"]] = account
        added.extend(response.get("added", []))
        modified.extend(response.get("modified", []))
        removed.extend(response.get("removed", []))
        cursor = response["next_cursor"]
        if not response.get("has_more"):
            break

    updates = _transaction_updates(added + modified)
    promoted = {(item["account_id"], item["pending_transaction_id"]) for item in updates
                if not item.get("pending", False) and item.get("pending_transaction_id")}
    updates = [item for item in updates if not (
        item.get("pending", False) and (item["account_id"], item["transaction_id"]) in promoted
    )]
    account_ids: dict[str, uuid.UUID] = {}
    retired = set((await db.scalars(select(RetiredBankAccount.provider_account_id).where(
        RetiredBankAccount.household_id == connection.household_id,
        RetiredBankAccount.connection_id == connection.id,
    ))).all())
    for provider_id, item in account_payload.items():
        if provider_id in retired:
            continue
        existing = await db.scalar(select(Account).where(
            Account.household_id == connection.household_id,
            Account.provider_account_id == provider_id,
        ))
        if existing is None:
            existing = await _reconnect_account(db, connection, item, client)
            if existing is not None:
                db.add(RetiredBankAccount(household_id=connection.household_id,
                    connection_id=existing.connection_id, provider_account_id=existing.provider_account_id,
                    account_id=existing.id))
                existing.connection_id = connection.id
                existing.provider_account_id = provider_id
                existing.is_manual = False
                await db.execute(update(Transaction).where(
                    Transaction.household_id == connection.household_id,
                    Transaction.account_id == existing.id,
                    Transaction.parent_transaction_id.is_(None),
                    Transaction.provider_transaction_id.is_not(None),
                ).values(reconnect_connection_id=connection.id))
                await db.flush()
        kind = _account_kind(item["type"])
        raw_balance = Decimal(str(item["balances"].get("current") or 0))
        balance = -raw_balance if kind == AccountKind.liability else raw_balance
        statement = insert(Account).values(
            household_id=connection.household_id,
            connection_id=connection.id,
            provider_account_id=provider_id,
            name=item["name"],
            official_name=item.get("official_name"),
            institution_name=connection.institution_name,
            mask=item.get("mask"),
            type=_account_type(item["type"], item.get("subtype")),
            subtype=item.get("subtype"),
            kind=kind,
            is_on_budget=item["type"] in {"depository", "credit"},
            current_balance=balance,
            available_balance=item["balances"].get("available"),
            credit_limit=item["balances"].get("limit"),
            currency=item["balances"].get("iso_currency_code") or "USD",
            last_synced_at=datetime.now(timezone.utc),
            # Only on insert. Deliberately absent from the update below: once
            # an account exists, whose it is becomes the household's decision,
            # and re-syncing must not overwrite "shared" back to whoever
            # happened to link the institution.
            owner_user_id=connection.linked_by_user_id,
        )
        statement = statement.on_conflict_do_update(
            constraint="uq_accounts_household_provider",
            set_={
                "current_balance": statement.excluded.current_balance,
                "available_balance": statement.excluded.available_balance,
                "credit_limit": statement.excluded.credit_limit,
                "last_synced_at": statement.excluded.last_synced_at,
            },
            where=Account.connection_id == connection.id,
        ).returning(Account.id)
        account_id = (await db.execute(statement)).scalar_one_or_none()
        if account_id is None:
            raise TransactionSyncConflict("Sync conflict: the bank account belongs to another connection")
        account_ids[provider_id] = account_id

    reconnected = set((await db.scalars(select(Transaction.account_id).where(
        Transaction.household_id == connection.household_id,
        Transaction.reconnect_connection_id == connection.id,
    ).distinct())).all())
    for account_id in reconnected.intersection(account_ids.values()):
        await _reconnect_transactions(db, connection.household_id, account_id, connection.id,
            [item for item in updates if account_ids.get(item["account_id"]) == account_id])

    for item in updates:
        provider_account_id = item["account_id"]
        if provider_account_id in retired:
            continue
        account_id = account_ids.get(provider_account_id)
        if not account_id:
            account_id = await db.scalar(
                select(Account.id).where(
                    Account.household_id == connection.household_id,
                    Account.connection_id == connection.id,
                    Account.provider_account_id == provider_account_id,
                )
            )
        if not account_id:
            raise TransactionSyncConflict("Sync conflict: a transaction references an unknown bank account")
        await _apply_transaction_update(
            db, connection.household_id, connection.id, account_id, item
        )

    removed_ids = [item["transaction_id"] for item in removed]
    if removed_ids:
        existing = (
            await db.scalars(
                select(Transaction)
                .join(Account, Account.id == Transaction.account_id)
                .where(
                    Transaction.household_id == connection.household_id,
                    Account.connection_id == connection.id,
                    Transaction.provider_transaction_id.in_(removed_ids),
                )
                .order_by(Transaction.id)
                .with_for_update(of=Transaction)
            )
        ).all()
        if len({row.provider_transaction_id for row in existing}) != len(existing):
            raise TransactionSyncConflict("Sync conflict: a removed identity belongs to multiple bank accounts")
        for transaction in existing:
            await db.delete(transaction)

    connection.cursor = cursor
    connection.last_synced_at = datetime.now(timezone.utc)
    connection.status = "healthy"
    connection.error_code = None
    await db.flush()
    await record_net_worth_snapshot(db, connection.household_id)
    await db.commit()
    return len(added) + len(modified)
