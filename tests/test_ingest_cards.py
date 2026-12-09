"""Tests for the shared import tail: card attribution and transaction dates."""

from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingest import ABN_AMRO, ParsedRow, find_card, import_parsed, import_rows, parse
from app.models import Transaction
from tests.factories import make_account, make_card, make_import_batch
from tests.test_ingest import BEA_LINE, HEADER, TRTP_LINE, TWO_ROWS


@pytest.mark.parametrize(
    ("description", "identifier"),
    [
        ("BEA, Google Pay  ALBERT HEIJN 1234,PAS410", "410"),
        ("BEA NR:AB12   05.01.26/12.00 Kiosk,PAS012 NS", "012"),
        ("SEPA Overboeking IBAN: NL00ABNA0123456789 Naam: COMPAS1234", None),
        ("BEA, Betaalpas  Bakker,PAS4101", None),
        ("/TRTP/SEPA OVERBOEKING/IBAN/NL12ABNA1234567890", None),
    ],
)
def test_find_card_reads_the_pass_number(description: str, identifier: str | None) -> None:
    assert find_card(description, ABN_AMRO) == identifier


def test_parse_records_the_card_on_card_payments_only() -> None:
    card_payment, transfer = parse([HEADER, BEA_LINE, TRTP_LINE], ABN_AMRO)

    assert (card_payment.card_identifier, transfer.card_identifier) == ("410", None)


async def test_import_links_rows_to_a_known_card(session: AsyncSession) -> None:
    account = await make_account(session)
    card = await make_card(session, account, identifier="410")
    batch = await make_import_batch(session, account)

    await import_rows(session, account, TWO_ROWS, import_batch_id=batch.id)

    rows = (await session.scalars(select(Transaction).order_by(Transaction.line_no))).all()
    assert [(row.card_identifier, row.card_id) for row in rows] == [("410", card.id), (None, None)]


async def test_import_keeps_an_unknown_card_unassigned(session: AsyncSession) -> None:
    """The identifier is stored so adding the card later can link the row."""
    account = await make_account(session)
    await make_card(session, identifier="410")  # the same identifier on another account
    batch = await make_import_batch(session, account)

    await import_rows(session, account, [HEADER, BEA_LINE], import_batch_id=batch.id)

    row = (await session.scalars(select(Transaction))).one()
    assert (row.card_identifier, row.card_id) == ("410", None)


async def test_import_parsed_stores_a_separate_transaction_date(session: AsyncSession) -> None:
    """A card source gives both dates; a source with one date budgets on its booking date."""
    account = await make_account(session)
    batch = await make_import_batch(session, account)
    rows = [
        ParsedRow(date(2026, 3, 2), -500, 9500, "", "Late post", 10000, 1, 0, date(2026, 2, 28)),
        ParsedRow(date(2026, 3, 3), -500, 9000, "", "Same day", 9500, 2),
    ]

    await import_parsed(session, account, iter(rows), import_batch_id=batch.id)

    stored = (await session.scalars(select(Transaction).order_by(Transaction.line_no))).all()
    assert [row.transacted_on for row in stored] == [date(2026, 2, 28), date(2026, 3, 3)]


async def test_import_parsed_accepts_no_rows(session: AsyncSession) -> None:
    """A sync that returns nothing new is a valid, empty import."""
    account = await make_account(session)
    batch = await make_import_batch(session, account)

    summary = await import_parsed(session, account, iter(()), import_batch_id=batch.id)

    assert (summary.rows_read, summary.inserted) == (0, 0)
