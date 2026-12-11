"""Factories for building model rows inside a test's transaction."""

import hashlib
from datetime import date
from itertools import count
from typing import Any

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import NORMALIZER_VERSION
from app.models import (
    Account,
    BankName,
    BudgetAllocation,
    BudgetPeriod,
    Card,
    Category,
    CategoryRule,
    HouseholdMember,
    ImportBatch,
    ImportJob,
    ImportJobStatus,
    MatchType,
    PeriodState,
    Statement,
    Transaction,
    TransactionSplit,
    TransferMatch,
    TransferMatchRow,
)

_counter = count(1)
# The split `make_transaction` gave each row, by transaction id. The first `make_split` on a
# row deletes it, so a test that builds its own splits starts from none.
_default_splits: dict[int, int] = {}


async def make_account(session: AsyncSession, **kwargs: Any) -> Account:
    """Builds an account. `iban` is nullable and left unset."""
    account = Account(
        **{"name": f"Account {next(_counter)}", "bank_name": BankName.ABN_AMRO, **kwargs}
    )
    session.add(account)
    await session.flush()
    return account


async def make_category(session: AsyncSession, **kwargs: Any) -> Category:
    """Builds a category. `name` is unique, so it is numbered per call."""
    category = Category(**{"name": f"Category {next(_counter)}", **kwargs})
    session.add(category)
    await session.flush()
    return category


async def make_budget_period(session: AsyncSession, **kwargs: Any) -> BudgetPeriod:
    """Builds a budget period. `period` is unique, so it is numbered per call."""
    period = BudgetPeriod(
        **{
            "period": f"2026-{next(_counter) % 12 + 1:02d}",
            "expected_income_cents": 250_000,
            "state": PeriodState.PLANNED,
            **kwargs,
        }
    )
    session.add(period)
    await session.flush()
    return period


async def make_budget_allocation(
    session: AsyncSession,
    period: BudgetPeriod | None = None,
    category: Category | None = None,
    **kwargs: Any,
) -> BudgetAllocation:
    """Builds an allocation, creating its period and an expense category if absent."""
    if period is None:
        period = await make_budget_period(session)
    if category is None:
        category = await make_category(session)
    allocation = BudgetAllocation(
        **{
            "budget_period_id": period.id,
            "category_id": category.id,
            "allocated_cents": 10_000,
            **kwargs,
        }
    )
    session.add(allocation)
    await session.flush()
    return allocation


async def make_transaction(
    session: AsyncSession, account: Account | None = None, **kwargs: Any
) -> Transaction:
    """Builds a transaction, creating an account if none is given.

    `category_id` and `categorized_by` are both unset. An uncategorized
    transaction should not claim to have been categorized. The row gets its one
    full-amount split, in the row's category; `make_split` replaces it."""
    if account is None:
        account = await make_account(session)
    n = next(_counter)
    transaction = Transaction(
        **{
            "account_id": account.id,
            "booked_on": date(2026, 1, 15),
            "amount_cents": -1_250,
            "description": f"Transaction {n}",
            "raw_description": f"Transaction {n}",
            "normalizer_version": NORMALIZER_VERSION,
            **kwargs,
        }
    )
    session.add(transaction)
    await session.flush()
    default = TransactionSplit(
        transaction_id=transaction.id,
        category_id=transaction.category_id,
        amount_cents=transaction.amount_cents,
    )
    session.add(default)
    await session.flush()
    _default_splits[transaction.id] = default.id
    return transaction


async def make_import_batch(
    session: AsyncSession, account: Account | None = None, **kwargs: Any
) -> ImportBatch:
    """Builds an import batch."""
    if account is None:
        account = await make_account(session)
    n = next(_counter)
    batch = ImportBatch(
        **{
            "account_id": account.id,
            "filename": f"export={n}.csv",
            "size": 0,
            "file_sha256": hashlib.sha256(str(n).encode()).hexdigest(),
            "raw_bytes": b"",
            "bank_profile": account.bank_name,
            "normalizer_version": NORMALIZER_VERSION,
            "rows_read": 0,
            "inserted": 0,
            "skipped": 0,
            **kwargs,
        }
    )
    session.add(batch)
    await session.flush()
    return batch


async def make_import_job(
    session: AsyncSession, account: Account | None = None, **kwargs: Any
) -> ImportJob:
    """Builds a queued import job holding a few raw bytes. The file hash is numbered per call."""
    if account is None:
        account = await make_account(session)
    n = next(_counter)
    job = ImportJob(
        **{
            "account_id": account.id,
            "filename": f"export={n}.csv",
            "size": 1,
            "file_sha256": hashlib.sha256(str(n).encode()).hexdigest(),
            "raw_bytes": b"x",
            "status": ImportJobStatus.QUEUED,
            **kwargs,
        }
    )
    session.add(job)
    await session.flush()
    return job


async def make_household_member(session: AsyncSession, **kwargs: Any) -> HouseholdMember:
    """Builds a household member. `name` is unique, so it is numbered per call."""
    member = HouseholdMember(**{"name": f"Member {next(_counter)}", **kwargs})
    session.add(member)
    await session.flush()
    return member


async def make_card(
    session: AsyncSession,
    account: Account | None = None,
    member: HouseholdMember | None = None,
    **kwargs: Any,
) -> Card:
    """Builds a card, creating its account and member if absent."""
    if account is None:
        account = await make_account(session)
    if member is None:
        member = await make_household_member(session)
    card = Card(
        **{
            "account_id": account.id,
            "household_member_id": member.id,
            "identifier": f"{next(_counter) % 1000:03d}",
            **kwargs,
        }
    )
    session.add(card)
    await session.flush()
    return card


async def make_statement(
    session: AsyncSession, account: Account | None = None, **kwargs: Any
) -> Statement:
    """Builds a card statement with its import batch, on an ICS account by default."""
    if account is None:
        account = await make_account(session, bank_name=BankName.ICS)
    if "import_batch_id" not in kwargs:
        kwargs["import_batch_id"] = (await make_import_batch(session, account)).id
    statement = Statement(
        **{
            "account_id": account.id,
            "volgnummer": next(_counter),
            "statement_date": date(2026, 1, 15),
            "previous_balance_cents": -10_000,
            "payments_total_cents": 10_000,
            "spending_total_cents": 2_500,
            "new_balance_cents": -2_500,
            **kwargs,
        }
    )
    session.add(statement)
    await session.flush()
    return statement


async def make_rule(
    session: AsyncSession, category: Category | None = None, **kwargs: Any
) -> CategoryRule:
    """Builds a contains rule, creating its category if absent."""
    if category is None:
        category = await make_category(session)
    rule = CategoryRule(
        **{
            "category_id": category.id,
            "match_token": f"merchant {next(_counter)}",
            "match_type": MatchType.CONTAINS,
            "normalizer_version": NORMALIZER_VERSION,
            **kwargs,
        }
    )
    session.add(rule)
    await session.flush()
    return rule


async def make_split(
    session: AsyncSession,
    transaction: Transaction | None = None,
    **kwargs: Any,
) -> TransactionSplit:
    """Builds a split, by default the full amount.

    The first split built on a row replaces the one `make_transaction` gave it."""
    if transaction is None:
        transaction = await make_transaction(session)
    default_id = _default_splits.pop(transaction.id, None)
    if default_id is not None:
        await session.execute(delete(TransactionSplit).where(TransactionSplit.id == default_id))
    split = TransactionSplit(
        **{
            "transaction_id": transaction.id,
            "amount_cents": transaction.amount_cents,
            **kwargs,
        }
    )
    session.add(split)
    await session.flush()
    return split


async def make_transfer_match(
    session: AsyncSession,
    source: Transaction | None = None,
    destination: Transaction | None = None,
    **kwargs: Any,
) -> TransferMatch:
    """Builds a transfer match between two transactions, creating both if absent."""
    if source is None:
        source = await make_transaction(session)
    if destination is None:
        destination = await make_transaction(session)
    match = TransferMatch(
        **{
            "source_id": source.id,
            "destination_id": destination.id,
            **kwargs,
        }
    )
    session.add(match)
    await session.flush()
    session.add_all(
        [
            TransferMatchRow(transaction_id=source.id, match_id=match.id, side="source"),
            TransferMatchRow(transaction_id=destination.id, match_id=match.id, side="destination"),
        ]
    )
    await session.flush()
    return match
