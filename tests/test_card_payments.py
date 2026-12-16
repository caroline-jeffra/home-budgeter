"""Tests for matching the ABN AMRO payment to ICS with the statement's payment row."""

import asyncio
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
from psycopg.errors import DeadlockDetected, UndefinedColumn, UniqueViolation
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app import card_payments
from app.card_payments import (
    ABN_PAYMENT_PATTERNS,
    ICS_PAYMENT_PATTERNS,
    MATCH_WINDOW_DAYS,
    match_card_payments,
    unmatched_card_payments,
)
from app.importer import import_csv
from app.models import Account, BankName, Transaction, TransferMatch, TransferMatchRow
from tests.factories import (
    make_account,
    make_category,
    make_import_batch,
    make_split,
    make_transaction,
    make_transfer_match,
)
from tests.real_commits import RealDb
from tests.test_ingest import HEADER

DAY = date(2026, 1, 15)
PAYMENT_WORDING = "SEPA Incasso International Card Services BV"
ICS_WORDING = "IDEAL BETALING, DANK U"
WAIT = 10


async def _abn(session: AsyncSession) -> Account:
    return await make_account(session, bank_name=BankName.ABN_AMRO)


async def _ics(session: AsyncSession) -> Account:
    return await make_account(session, bank_name=BankName.ICS)


async def _payment(
    session: AsyncSession,
    account: Account,
    cents: int = 12_345,
    on: date = DAY,
    text: str = "",
    **kwargs: Any,
) -> Transaction:
    wording = text or PAYMENT_WORDING
    return await make_transaction(
        session,
        account,
        amount_cents=-cents,
        booked_on=on,
        transacted_on=on,
        description=wording,
        raw_description=wording,
        **kwargs,
    )


async def _received(
    session: AsyncSession,
    account: Account,
    cents: int = 12_345,
    on: date = DAY,
    text: str = ICS_WORDING,
    **kwargs: Any,
) -> Transaction:
    return await make_transaction(
        session,
        account,
        amount_cents=cents,
        booked_on=on,
        transacted_on=on,
        description=text,
        raw_description=text,
        **kwargs,
    )


async def _matches(session: AsyncSession) -> int:
    count = await session.scalar(select(func.count()).select_from(TransferMatch))
    assert count is not None
    return count


@pytest.mark.parametrize(
    ("pattern", "side"),
    [(p, "abn") for p in ABN_PAYMENT_PATTERNS] + [(p, "ics") for p in ICS_PAYMENT_PATTERNS],
)
@pytest.mark.parametrize(
    "dress",
    [
        lambda text: text,
        lambda text: text.upper(),
        lambda text: text.title(),
        lambda text: f"  {text.replace(' ', '   ')}  ",
        lambda text: f"SEPA {text.replace(' ', chr(0xA0))} 123",
    ],
)
async def test_each_pattern_matches_after_case_and_whitespace_folding(
    session: AsyncSession,
    pattern: str,
    side: str,
    dress: Callable[[str], str],
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    text = dress(pattern)
    payment = await _payment(session, abn, text=text if side == "abn" else "")
    received = await _received(session, ics, text=text if side == "ics" else ICS_WORDING)

    matched = await match_card_payments(session, [payment.id, received.id])

    assert matched == 1


async def test_a_clean_pair_is_matched_as_a_transfer_with_no_gap(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    received = await _received(session, ics, on=DAY + timedelta(days=2))

    assert await match_card_payments(session, [received.id]) == 1

    match = await session.scalar(select(TransferMatch))
    assert match is not None
    assert (match.source_id, match.destination_id, match.gap_split_id) == (
        payment.id,
        received.id,
        None,
    )
    assert await unmatched_card_payments(session) == []


async def test_amounts_that_differ_are_not_matched(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn, 12_345)
    received = await _received(session, ics, 12_344)

    assert await match_card_payments(session, [payment.id, received.id]) == 0
    assert await _matches(session) == 0


@pytest.mark.parametrize("text", ["GEINCASSEERD VORIG SALDO", "IDEAL BETALING, DANK U"])
async def test_the_real_collection_and_top_up_wording_match(
    session: AsyncSession, text: str
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    received = await _received(session, ics, text=text)

    assert await match_card_payments(session, [payment.id, received.id]) == 1


@pytest.mark.parametrize("text", ["Refund Albert Heijn 1234", "CREDITRENTE"])
async def test_a_same_amount_refund_or_interest_is_not_the_payment(
    session: AsyncSession, text: str
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    refund = await _received(session, ics, text=text)

    assert await match_card_payments(session, [payment.id, refund.id]) == 0
    assert [row.id for row in await unmatched_card_payments(session)] == [payment.id]


async def test_an_abn_amro_row_that_does_not_pay_ics_is_not_a_payment(
    session: AsyncSession,
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    other = await _payment(session, abn, text="Albert Heijn 1234")
    received = await _received(session, ics)

    assert await match_card_payments(session, [other.id, received.id]) == 0


@pytest.mark.parametrize(("days", "matched"), [(MATCH_WINDOW_DAYS, 1), (MATCH_WINDOW_DAYS + 1, 0)])
@pytest.mark.parametrize("sign", [1, -1])
async def test_the_window_is_five_days_either_way(
    session: AsyncSession, days: int, matched: int, sign: int
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    received = await _received(session, ics, on=DAY + timedelta(days=sign * days))

    assert await match_card_payments(session, [payment.id, received.id]) == matched


async def test_two_candidates_for_one_row_are_left_for_a_person(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    first = await _received(session, ics)
    second = await _received(session, ics, on=DAY + timedelta(days=1))

    assert await match_card_payments(session, [payment.id, first.id, second.id]) == 0
    assert await _matches(session) == 0


async def test_two_payments_for_one_received_row_are_left_for_a_person(
    session: AsyncSession,
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    first = await _payment(session, abn)
    second = await _payment(session, abn, on=DAY + timedelta(days=1))
    received = await _received(session, ics)

    assert await match_card_payments(session, [first.id, second.id, received.id]) == 0


async def test_candidates_count_across_the_table_not_only_the_new_rows(
    session: AsyncSession,
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    await _received(session, ics, on=DAY + timedelta(days=1))
    payment = await _payment(session, abn)
    new_received = await _received(session, ics)

    assert await match_card_payments(session, [payment.id, new_received.id]) == 0


async def test_rows_that_were_not_just_imported_are_not_matched(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    await _payment(session, abn)
    await _received(session, ics)
    unrelated = await make_transaction(session, abn)

    assert await match_card_payments(session, [unrelated.id]) == 0
    assert await match_card_payments(session, []) == 0


async def test_rows_already_on_a_match_are_not_candidates(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    taken = await _payment(session, abn)
    elsewhere = await make_transaction(session, await _abn(session), amount_cents=12_345)
    await make_transfer_match(session, taken, elsewhere)
    received = await _received(session, ics)

    assert await match_card_payments(session, [taken.id, received.id]) == 0
    assert await unmatched_card_payments(session) == []


async def test_a_pair_that_cannot_be_matched_is_skipped_uncounted(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    received = await _received(session, ics)
    await make_split(
        session, received, amount_cents=10_000, category_id=(await make_category(session)).id
    )
    await make_split(
        session, received, amount_cents=2_345, category_id=(await make_category(session)).id
    )

    assert await match_card_payments(session, [payment.id, received.id]) == 0
    assert await _matches(session) == 0


@pytest.mark.parametrize(
    "error",
    [
        IntegrityError("INSERT", {}, UniqueViolation()),
        OperationalError("SELECT", {}, DeadlockDetected()),
    ],
)
async def test_a_concurrent_collision_or_deadlock_skips_the_pair(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    await _received(session, ics)

    async def collide(*args: object) -> None:
        raise error

    monkeypatch.setattr(card_payments, "create_match", collide)

    assert await match_card_payments(session, [payment.id]) == 0
    assert [row.id for row in await unmatched_card_payments(session)] == [payment.id]


async def test_any_other_database_error_from_matching_is_raised(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    payment = await _payment(session, abn)
    await _received(session, ics)

    async def broken(*args: object) -> None:
        raise ProgrammingError("INSERT", {}, UndefinedColumn())

    monkeypatch.setattr(card_payments, "create_match", broken)

    with pytest.raises(ProgrammingError):
        await match_card_payments(session, [payment.id])


async def test_unmatched_payments_can_be_limited_to_a_range_of_dates(
    session: AsyncSession,
) -> None:
    abn = await _abn(session)
    january = await _payment(session, abn, on=date(2026, 1, 31))
    await _payment(session, abn, on=date(2026, 2, 1))

    rows = await unmatched_card_payments(
        session, transacted_between=(date(2026, 1, 1), january.transacted_on)
    )

    assert [row.id for row in rows] == [january.id]


def _abn_csv(day: str, cents: int, description: str) -> bytes:
    amount = f"{-cents / 100:.2f}"
    lines = [
        HEADER,
        f"12345678,EUR,{day},{day},500.00,{500 - cents / 100:.2f},{amount},{description}",
    ]
    return "\r\n".join(lines).encode()


async def test_an_abn_amro_import_matches_a_stored_ics_payment(session: AsyncSession) -> None:
    abn, ics = await _abn(session), await _ics(session)
    received = await _received(session, ics, 15_000, on=date(2026, 8, 9))
    received_id = received.id

    result = await import_csv(
        session, abn.id, _abn_csv("20260808", 15_000, PAYMENT_WORDING), "export.csv"
    )

    assert (result.inserted, result.transfers_matched, result.unmatched_card_payment_count) == (
        1,
        1,
        0,
    )
    taken = await session.scalar(
        select(func.count())
        .select_from(TransferMatchRow)
        .where(TransferMatchRow.transaction_id == received_id)
    )
    assert taken == 1


async def test_an_abn_amro_import_with_no_stored_statement_reports_the_unmatched_payment(
    session: AsyncSession,
) -> None:
    abn = await _abn(session)

    result = await import_csv(
        session, abn.id, _abn_csv("20260808", 15_000, PAYMENT_WORDING), "export.csv"
    )

    assert (result.inserted, result.transfers_matched, result.unmatched_card_payment_count) == (
        1,
        0,
        1,
    )


async def test_an_import_succeeds_when_the_stored_payment_is_already_matched(
    session: AsyncSession,
) -> None:
    abn, ics = await _abn(session), await _ics(session)
    received = await _received(session, ics, 15_000, on=date(2026, 8, 9))
    earlier = await make_transaction(session, await _abn(session), amount_cents=-15_000)
    await make_transfer_match(session, earlier, received)

    result = await import_csv(
        session, abn.id, _abn_csv("20260808", 15_000, PAYMENT_WORDING), "export.csv"
    )

    assert (result.inserted, result.transfers_matched, result.unmatched_card_payment_count) == (
        1,
        0,
        1,
    )


async def test_two_sessions_each_inserting_one_side_match_exactly_once(
    real: RealDb,
) -> None:
    for first_is_abn in (True, False):
        abn_id = await real.account(bank_name=BankName.ABN_AMRO)
        ics_id = await real.account(bank_name=BankName.ICS)
        first, second = real.session(), real.session()
        sides = [(first, abn_id, True), (second, ics_id, False)]
        if not first_is_abn:
            sides.reverse()
            first, second = second, first
        ids: dict[int, int] = {}
        for session, account_id, is_payment in sides:
            account = await session.get_one(Account, account_id)
            batch = await make_import_batch(session, account)
            make = _payment if is_payment else _received
            row = await make(session, account, 9_999, on=DAY, import_batch_id=batch.id)
            ids[id(session)] = row.id

        assert await match_card_payments(first, [ids[id(first)]]) == 0
        waiting = asyncio.create_task(match_card_payments(second, [ids[id(second)]]))
        real.track_task(waiting)
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await first.commit()
        assert await asyncio.wait_for(waiting, WAIT) == 1
        await second.commit()

        async with real.session() as check:
            matched = await check.scalar(
                select(func.count())
                .select_from(TransferMatch)
                .where(TransferMatch.source_id.in_(ids.values()))
            )
        assert matched == 1
