"""Matching each ABN AMRO payment to ICS with the statement's matching payment row.

The two rows are one transfer: counting both would count the same money twice. A pair is
matched automatically only when it is unambiguous, and anything else is left for a person:
a payment with no match shows in `unmatched_card_payments`. A payment is either the monthly
collection of the balance owed or a top-up paid by iDEAL."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import RETRYABLE_LOCK_ERRORS, sqlstate
from app.errors import ApiError
from app.matches import create_match
from app.models import Account, BankName, Transaction, TransferMatchRow
from app.schemas import TransferMatchCreate

ABN_PAYMENT_PATTERNS = ("int card services", "international card services", "betaling aan ics")
"""What an ABN AMRO row's text holds when it pays the card, after whitespace and case folding.
In real exports the monthly collection names the payee "INT CARD SERVICES", and an iDEAL top-up
reads "Naam: ICS … Betaling aan ICS"."""
ICS_PAYMENT_PATTERNS = ("vorig saldo", "betaling, dank u")
"""What an ICS statement's payment rows say, after whitespace and case folding. On real
statements the monthly collection reads "GEINCASSEERD VORIG SALDO" and an iDEAL top-up "IDEAL
BETALING, DANK U". Credit interest ("CREDITRENTE") and merchant refunds are inflows too, and
must not match."""
MATCH_WINDOW_DAYS = 5
MATCHER_LOCK_CLASS = 7_301
"""The first key of the matcher's advisory lock. The account locks take a single key, and the
two-key form is a separate key space, so the two cannot collide."""


def normalized(text: str) -> str:
    """The text in lower case with every whitespace run, non-breaking ones included, one space."""
    return " ".join(text.casefold().split())


def _like(pattern: str) -> str:
    """A loose database prefilter for a pattern: its words in order, anything between them."""
    return "%" + "%".join(pattern.split()) + "%"


def _any_like(patterns: tuple[str, ...]) -> ColumnElement[bool]:
    return or_(*(Transaction.raw_description.ilike(_like(pattern)) for pattern in patterns))


def _paid_to_ics(bank: BankName) -> ColumnElement[bool]:
    """The rows of the accounts of `bank` that can be a card payment, before the text check."""
    if bank is BankName.ABN_AMRO:
        return and_(
            Account.bank_name == BankName.ABN_AMRO,
            Transaction.amount_cents < 0,
            _any_like(ABN_PAYMENT_PATTERNS),
        )
    return and_(
        Account.bank_name == BankName.ICS,
        Transaction.amount_cents > 0,
        _any_like(ICS_PAYMENT_PATTERNS),
    )


async def _unmatched(
    session: AsyncSession, bank: BankName, patterns: tuple[str, ...], *where: ColumnElement[bool]
) -> list[Transaction]:
    """The unmatched rows that pay the card (ABN AMRO) or receive the payment (ICS)."""
    rows = await session.scalars(
        select(Transaction)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            _paid_to_ics(bank),
            *where,
            ~select(TransferMatchRow.transaction_id)
            .where(TransferMatchRow.transaction_id == Transaction.id)
            .exists(),
        )
        .order_by(Transaction.id)
        .execution_options(populate_existing=True)
    )
    return [row for row in rows if any(p in normalized(row.raw_description) for p in patterns)]


async def unmatched_card_payments(
    session: AsyncSession, *, transacted_between: tuple[date, date] | None = None
) -> list[Transaction]:
    """The ABN AMRO payments to ICS that are on no transfer match, oldest id first.

    `transacted_between` keeps those transacted on or between two dates."""
    where = []
    if transacted_between is not None:
        where.append(Transaction.transacted_on.between(*transacted_between))
    return await _unmatched(session, BankName.ABN_AMRO, ABN_PAYMENT_PATTERNS, *where)


@dataclass(frozen=True)
class _Pair:
    """Ids only: a savepoint rollback can expire the ORM rows of an earlier pair."""

    payment_id: int
    received_id: int


def _candidates(row: Transaction, others: Iterable[Transaction]) -> list[Transaction]:
    """The rows of `others` that could be the other half of `row`'s transfer."""
    window = timedelta(days=MATCH_WINDOW_DAYS)
    return [
        other
        for other in others
        if other.amount_cents == -row.amount_cents
        and abs(other.booked_on - row.booked_on) <= window
    ]


async def match_card_payments(session: AsyncSession, transaction_ids: Iterable[int]) -> int:
    """Matches the card payments among the rows just imported as transfers; returns how many.

    The counterpart of a new row is on the other side: an ABN AMRO row that pays ICS has an ICS
    row for the payment, and the other way round. Two unmatched rows pair when their amounts are
    exactly opposite, their booking dates are at most five days apart, and neither has another
    candidate in the whole table; a row with two candidates is left for a person. A pair that
    cannot be matched (a row taken in the meantime, a split row) is skipped, never an error.
    Takes a lock that lasts to the end of the transaction, so a concurrent import's rows are
    seen by whichever runs second. Does not commit."""
    ids = set(transaction_ids)
    if not ids:
        return 0
    await session.execute(select(func.pg_advisory_xact_lock(MATCHER_LOCK_CLASS, 0)))
    payments = await _unmatched(session, BankName.ABN_AMRO, ABN_PAYMENT_PATTERNS)
    received = await _unmatched(session, BankName.ICS, ICS_PAYMENT_PATTERNS)
    pairs: list[_Pair] = []
    for payment in payments:
        found = _candidates(payment, received)
        if len(found) != 1:
            continue
        (only,) = found
        if len(_candidates(only, payments)) != 1:
            continue
        if payment.id in ids or only.id in ids:
            pairs.append(_Pair(payment.id, only.id))

    matched = 0
    for pair in pairs:
        try:
            async with session.begin_nested():
                await create_match(
                    session,
                    TransferMatchCreate(source_id=pair.payment_id, destination_id=pair.received_id),
                )
        except ApiError:
            continue
        except DBAPIError as exc:
            # A concurrent manual match can collide on a row or deadlock with this one; the
            # savepoint is rolled back, so skip the pair rather than fail the import.
            if not isinstance(exc, IntegrityError) and sqlstate(exc) not in RETRYABLE_LOCK_ERRORS:
                raise
            continue
        matched += 1
    return matched
