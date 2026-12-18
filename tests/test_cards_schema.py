"""Tests for the card, statement and transaction-date schema."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import BankName
from tests.error_helpers import error_of
from tests.factories import (
    make_account,
    make_card,
    make_household_member,
    make_statement,
    make_transaction,
)

AUTH = {"Authorization": f"Bearer {settings.api_token}"}


async def test_transaction_date_defaults_to_the_booking_date(session: AsyncSession) -> None:
    row = await make_transaction(session, booked_on=date(2026, 3, 2))

    assert row.transacted_on == date(2026, 3, 2)


async def test_transaction_date_can_differ_from_the_booking_date(session: AsyncSession) -> None:
    """A card purchase on the last day of February can be booked in March."""
    row = await make_transaction(
        session, booked_on=date(2026, 3, 2), transacted_on=date(2026, 2, 28)
    )
    await session.refresh(row)

    assert (row.booked_on, row.transacted_on) == (date(2026, 3, 2), date(2026, 2, 28))


async def test_transaction_date_cannot_change(session: AsyncSession) -> None:
    row = await make_transaction(session)
    row.transacted_on = date(2025, 12, 31)

    with pytest.raises(IntegrityError, match="append-only"):
        await session.flush()


async def test_a_row_can_be_linked_to_its_card_later(session: AsyncSession) -> None:
    """Linking a card is not a money fact, so the append-only trigger allows it."""
    account = await make_account(session)
    row = await make_transaction(session, account, card_identifier="410")
    card = await make_card(session, account, identifier="410")

    row.card_id = card.id
    await session.flush()
    await session.refresh(row)

    assert (row.card_id, row.card_identifier) == (card.id, "410")


async def test_card_identifier_is_unique_per_account(session: AsyncSession) -> None:
    account = await make_account(session)
    await make_card(session, account, identifier="410")

    with pytest.raises(IntegrityError, match="uq_cards_account_id"):
        await make_card(session, account, identifier="410")


async def test_two_accounts_can_share_a_card_identifier(session: AsyncSession) -> None:
    member = await make_household_member(session)
    first = await make_card(session, member=member, identifier="1234")
    second = await make_card(session, member=member, identifier="1234")

    assert first.account_id != second.account_id


async def test_member_name_is_unique(session: AsyncSession) -> None:
    await make_household_member(session, name="Robin")

    with pytest.raises(IntegrityError, match="uq_household_members_name"):
        await make_household_member(session, name="Robin")


async def test_statement_sequence_number_is_unique_per_account(session: AsyncSession) -> None:
    account = await make_account(session, bank_name=BankName.ICS)
    await make_statement(session, account, volgnummer=7)

    with pytest.raises(IntegrityError, match="uq_statements_account_id"):
        await make_statement(session, account, volgnummer=7)


async def test_two_accounts_can_share_a_statement_sequence_number(session: AsyncSession) -> None:
    first = await make_statement(session, volgnummer=7)
    second = await make_statement(session, volgnummer=7)

    assert first.account_id != second.account_id


async def test_an_ics_account_can_be_created(client: AsyncClient) -> None:
    created = await client.post(
        "/accounts", json={"name": "Credit card", "bank_name": "ics"}, headers=AUTH
    )

    assert created.status_code == 201
    assert created.json()["bank_name"] == "ics"


async def test_a_file_that_is_not_a_pdf_sent_to_an_ics_account_is_422(
    client: AsyncClient, session: AsyncSession
) -> None:
    """An ICS account imports statement PDFs, so a CSV is refused before a job is made."""
    account = await make_account(session, bank_name=BankName.ICS)

    response = await client.post(
        f"/accounts/{account.id}/imports",
        files={"file": ("export.csv", b"anything", "text/csv")},
        headers=AUTH,
    )

    assert (response.status_code, error_of(response).code) == (422, "statement_format")
    assert "PDF" in error_of(response).message
