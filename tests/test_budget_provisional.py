"""Tests for a month being provisional until an ICS statement covers it, and for the card
payments that are on no transfer match."""

from datetime import date, datetime

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import Account, BankName
from tests.factories import (
    make_account,
    make_budget_period,
    make_import_batch,
    make_statement,
    make_transaction,
    make_transfer_match,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}
PAYMENT_WORDING = "SEPA Incasso International Card Services BV"
VOIDED = datetime(2026, 8, 1, 12, 0)


async def _status(client: AsyncClient, key: str = "2026-05") -> dict[str, object]:
    response = await client.get(f"/budget-periods/{key}/status", headers=AUTH)
    assert response.status_code == 200
    body: dict[str, object] = response.json()
    return body


async def _provisional(client: AsyncClient, session: AsyncSession) -> bool:
    await make_budget_period(session, period="2026-05")
    return (await _status(client))["provisional"] is True


async def _card(session: AsyncSession) -> Account:
    return await make_account(session, bank_name=BankName.ICS)


async def _stored(
    session: AsyncSession,
    account: Account,
    volgnummer: int,
    on: date,
    previous: int = -1_000,
    *,
    voided: bool = False,
) -> None:
    batch = await make_import_batch(
        session,
        account,
        **({"voided_at": VOIDED, "void_reason": "test"} if voided else {}),
    )
    await make_statement(
        session,
        account,
        import_batch_id=batch.id,
        volgnummer=volgnummer,
        statement_date=on,
        previous_balance_cents=previous,
    )


async def test_a_month_with_no_ics_account_is_not_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_account(session, bank_name=BankName.ABN_AMRO)

    assert not await _provisional(client, session)


async def test_an_ics_account_with_no_statement_is_ignored(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _card(session)

    assert not await _provisional(client, session)


async def test_a_covering_statement_whose_predecessor_is_missing_is_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 3, date(2026, 5, 20))
    await _stored(session, account, 5, date(2026, 7, 20))

    assert await _provisional(client, session)


async def test_a_statement_3_days_after_the_month_is_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _stored(session, await _card(session), 4, date(2026, 6, 3), 0)

    assert await _provisional(client, session)


async def test_a_statement_6_days_after_the_month_is_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _stored(session, await _card(session), 4, date(2026, 6, 6), 0)

    assert await _provisional(client, session)


async def test_a_first_statement_7_days_after_the_month_is_final(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _stored(session, await _card(session), 4, date(2026, 6, 7), 0)

    assert not await _provisional(client, session)


async def test_two_statements_after_the_month_are_final(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 4, date(2026, 6, 3), 0)
    await _stored(session, account, 5, date(2026, 7, 3))

    assert not await _provisional(client, session)


async def test_no_statement_after_the_month_is_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 3, date(2026, 5, 20), 0)

    assert await _provisional(client, session)


async def test_a_late_statement_that_follows_nothing_stored_is_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _stored(session, await _card(session), 4, date(2026, 6, 20), -500)

    assert await _provisional(client, session)


async def test_a_late_statement_that_follows_a_stored_one_is_final(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 3, date(2026, 5, 20))
    await _stored(session, account, 4, date(2026, 6, 20), -500)

    assert not await _provisional(client, session)


async def test_a_voided_predecessor_does_not_count(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 3, date(2026, 5, 20), voided=True)
    await _stored(session, account, 4, date(2026, 6, 20), -500)

    assert await _provisional(client, session)


async def test_a_voided_successor_does_not_count(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 4, date(2026, 6, 3), 0)
    await _stored(session, account, 5, date(2026, 7, 3), voided=True)

    assert await _provisional(client, session)


async def test_a_voided_covering_statement_is_ignored(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 4, date(2026, 6, 20), 0, voided=True)
    await _stored(session, account, 3, date(2026, 5, 20), 0)

    assert await _provisional(client, session)


async def test_one_account_that_is_not_final_makes_the_month_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _stored(session, await _card(session), 4, date(2026, 6, 20), 0)
    await _stored(session, await _card(session), 9, date(2026, 6, 3), 0)

    assert await _provisional(client, session)


async def test_two_final_accounts_leave_the_month_final(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _stored(session, await _card(session), 4, date(2026, 6, 20), 0)
    await _stored(session, await _card(session), 9, date(2026, 6, 25), 0)

    assert not await _provisional(client, session)


async def test_the_month_before_is_judged_by_its_own_end(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 4, date(2026, 5, 3), 0)
    await _stored(session, account, 5, date(2026, 5, 20))
    await make_budget_period(session, period="2026-04")

    assert (await _status(client, "2026-04"))["provisional"] is False


async def test_a_month_lists_its_unmatched_payments_to_ics_and_not_the_matched_ones(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")
    abn = await make_account(session, bank_name=BankName.ABN_AMRO)
    unmatched = await make_transaction(
        session,
        abn,
        amount_cents=-4_321,
        booked_on=date(2026, 5, 4),
        transacted_on=date(2026, 5, 4),
        raw_description=PAYMENT_WORDING,
    )
    matched = await make_transaction(
        session,
        abn,
        amount_cents=-9_000,
        booked_on=date(2026, 5, 5),
        transacted_on=date(2026, 5, 5),
        raw_description=PAYMENT_WORDING,
    )
    received = await make_transaction(session, await _card(session), amount_cents=9_000)
    await make_transfer_match(session, matched, received)
    await make_transaction(
        session,
        abn,
        amount_cents=-1_000,
        booked_on=date(2026, 6, 1),
        transacted_on=date(2026, 6, 1),
        raw_description=PAYMENT_WORDING,
    )
    await make_transaction(
        session,
        abn,
        amount_cents=-2_000,
        booked_on=date(2026, 5, 6),
        transacted_on=date(2026, 5, 6),
        raw_description="Albert Heijn 1234",
    )

    body = await _status(client)

    assert body["unmatched_card_payments"] == [
        {
            "transaction_id": unmatched.id,
            "account_id": abn.id,
            "booked_on": "2026-05-04",
            "amount_cents": -4_321,
        }
    ]


async def test_a_month_with_no_unmatched_payments_lists_none(
    client: AsyncClient, session: AsyncSession
) -> None:
    await make_budget_period(session, period="2026-05")

    assert (await _status(client))["unmatched_card_payments"] == []


async def test_a_january_statement_continues_the_previous_december(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 12, date(2026, 12, 20))
    await _stored(session, account, 1, date(2027, 1, 3))
    await _stored(session, account, 2, date(2027, 2, 3))
    await make_budget_period(session, period="2026-12")

    assert (await _status(client, "2026-12"))["provisional"] is False


async def test_a_january_statement_without_its_december_is_provisional(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await _card(session)
    await _stored(session, account, 1, date(2027, 1, 3))
    await _stored(session, account, 2, date(2027, 2, 3))
    await make_budget_period(session, period="2026-12")

    assert (await _status(client, "2026-12"))["provisional"] is True
