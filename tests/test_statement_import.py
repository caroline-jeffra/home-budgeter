"""Tests for importing an ICS statement PDF: storing it, repeating it and refusing it."""

import hashlib
import threading
from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ics, statement_import
from app.errors import StatementChainDetails
from app.ics import Check, StatementFormatError, parse_statement
from app.ics_synth import (
    COLLECTION,
    SHOPS,
    Variant,
    drop_row,
    expected_statement,
    render_lines,
    unrecognized_line,
)
from app.importer import ImportRejected
from app.ingest import normalize_text
from app.models import BankName, ImportBatch, Transaction, TransferMatch
from app.models import Statement as StoredStatement
from app.schemas import ImportResult
from app.statement_import import import_statement
from app.void import void_batch
from tests.factories import make_account, make_card, make_category, make_rule, make_transaction
from tests.pdf_helpers import statement_pdf
from tests.statement_helpers import empty_model, model_of, pdf_for


async def _ics(session: AsyncSession) -> int:
    account = await make_account(session, bank_name=BankName.ICS)
    return account.id


async def _import(session: AsyncSession, account_id: int, pdf: bytes) -> ImportResult:
    return await import_statement(session, account_id, pdf, "statement.pdf")


async def _counts(session: AsyncSession, account_id: int) -> tuple[int, int, int]:
    """Batches, statements and transactions stored for the account."""
    counts = []
    for model, column in (
        (ImportBatch, ImportBatch.account_id),
        (StoredStatement, StoredStatement.account_id),
        (Transaction, Transaction.account_id),
    ):
        count = await session.scalar(
            select(func.count()).select_from(model).where(column == account_id)
        )
        assert count is not None
        counts.append(count)
    return counts[0], counts[1], counts[2]


async def _rejected(session: AsyncSession, account_id: int, pdf: bytes) -> ImportRejected:
    """Imports the PDF, expecting a rejection, and rolls back as the runner does."""
    with pytest.raises(ImportRejected) as raised:
        await _import(session, account_id, pdf)
    await session.rollback()
    return raised.value


async def test_a_statement_is_stored_with_its_rows_and_card_links(session: AsyncSession) -> None:
    account_id = await _ics(session)
    model = model_of(5)
    card = await make_card(session, identifier=model.cards[0])
    card.account_id = account_id
    await session.flush()
    card_id = card.id
    expected = expected_statement(model)
    pdf = pdf_for(model)

    result = await _import(session, account_id, pdf)

    assert (result.already_imported, result.volgnummer) == (False, 5)
    assert (result.rows_read, result.inserted, result.skipped) == (len(expected.rows),) * 2 + (0,)
    assert (result.gaps_opened, result.gaps_closed, result.disagreements) == (None, None, [])
    stored = await session.scalar(select(StoredStatement))
    assert stored is not None
    assert (
        stored.account_id,
        stored.import_batch_id,
        stored.volgnummer,
        stored.statement_date,
        stored.previous_balance_cents,
        stored.payments_total_cents,
        stored.spending_total_cents,
        stored.new_balance_cents,
    ) == (
        account_id,
        result.batch_id,
        5,
        expected.statement_date,
        expected.previous_balance_cents,
        expected.payments_cents,
        expected.spending_cents,
        expected.new_balance_cents,
    )
    rows = (
        await session.scalars(select(Transaction).where(Transaction.account_id == account_id))
    ).all()
    assert sorted(
        (r.booked_on, r.transacted_on, r.amount_cents, r.card_identifier, r.balance_after_cents)
        for r in rows
    ) == sorted(
        (r.booked_on, r.transacted_on or r.booked_on, r.amount_cents, r.card_identifier, None)
        for r in expected.rows
    )
    linked = {r.card_id for r in rows if r.card_identifier == model.cards[0]}
    assert linked == {card_id}
    batch = await session.get_one(ImportBatch, result.batch_id)
    assert (batch.bank_profile, batch.file_sha256, batch.rows_read) == (
        BankName.ICS,
        hashlib.sha256(pdf).hexdigest(),
        len(expected.rows),
    )


async def test_the_category_rules_are_applied_to_the_statements_rows(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    category = await make_category(session)
    model = model_of(5)
    token = normalize_text(model.card_rows[0][0].description).split()[0]
    await make_rule(session, category, match_token=token)

    result = await _import(session, account_id, pdf_for(model))

    wanted = sum(1 for row in model.rows if token in normalize_text(row.description))
    assert result.categorized == wanted > 0


async def test_the_same_file_again_returns_the_stored_batch(session: AsyncSession) -> None:
    account_id = await _ics(session)
    pdf = pdf_for(model_of(5))
    first = await _import(session, account_id, pdf)

    second = await _import(session, account_id, pdf)

    assert second.already_imported is True
    assert (second.batch_id, second.volgnummer) == (first.batch_id, 5)
    assert await _counts(session, account_id) == (1, 1, first.inserted)


async def test_another_file_with_the_same_number_and_totals_returns_the_stored_batch(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    model = model_of(5)
    pdf = pdf_for(model)
    first = await _import(session, account_id, pdf)
    again = pdf_for(model, Variant.SPACED)
    assert hashlib.sha256(again).digest() != hashlib.sha256(pdf).digest()

    second = await _import(session, account_id, again)

    assert (second.already_imported, second.batch_id) == (True, first.batch_id)
    assert await _counts(session, account_id) == (1, 1, first.inserted)


async def test_the_same_number_with_different_totals_is_statement_changed(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    model = model_of(5)
    first = await _import(session, account_id, pdf_for(model))
    await session.commit()
    changed = replace(model, previous_balance_cents=model.previous_balance_cents - 100)

    error = await _rejected(session, account_id, pdf_for(changed))

    assert (error.status, error.code) == (409, "statement_changed")
    assert await _counts(session, account_id) == (1, 1, first.inserted)


async def test_a_previous_balance_that_differs_from_the_stored_one_before_is_rejected(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    before = model_of(4)
    await _import(session, account_id, pdf_for(before))
    await session.commit()
    stored = await _counts(session, account_id)
    wrong = model_of(5, before.new_balance_cents + 1)

    error = await _rejected(session, account_id, pdf_for(wrong))

    assert (error.status, error.code) == (409, "statement_chain")
    assert isinstance(error.details, StatementChainDetails)
    assert error.details.model_dump() == {
        "neighbour_volgnummer": 4,
        "neighbour_statement_date": date(2026, 4, 15),
        "expected_balance_cents": before.new_balance_cents,
        "actual_balance_cents": before.new_balance_cents + 1,
    }
    assert await _counts(session, account_id) == stored


async def test_a_new_balance_that_differs_from_the_stored_one_after_is_rejected(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    after = model_of(6, -50_000, seed=2)
    await _import(session, account_id, pdf_for(after))
    await session.commit()
    stored = await _counts(session, account_id)
    wrong = model_of(5, -1_000, seed=3)
    assert wrong.new_balance_cents != after.previous_balance_cents

    error = await _rejected(session, account_id, pdf_for(wrong))

    assert (error.status, error.code) == (409, "statement_chain")
    assert isinstance(error.details, StatementChainDetails)
    assert error.details.model_dump() == {
        "neighbour_volgnummer": 6,
        "neighbour_statement_date": date(2026, 6, 15),
        "expected_balance_cents": -50_000,
        "actual_balance_cents": wrong.new_balance_cents,
    }
    assert await _counts(session, account_id) == stored


async def test_a_chain_rejection_message_holds_no_statement_text(session: AsyncSession) -> None:
    account_id = await _ics(session)
    before = model_of(4)
    await _import(session, account_id, pdf_for(before))
    await session.commit()

    error = await _rejected(session, account_id, pdf_for(model_of(5, before.new_balance_cents + 1)))

    assert not any(shop.split()[0].casefold() in str(error).casefold() for shop in SHOPS)


async def test_statements_with_a_gap_between_them_are_accepted(session: AsyncSession) -> None:
    account_id = await _ics(session)
    await _import(session, account_id, pdf_for(model_of(4, seed=2)))

    result = await _import(session, account_id, pdf_for(model_of(7, -77_700, seed=3)))

    assert result.already_imported is False
    assert (await _counts(session, account_id))[1] == 2


async def test_statements_arriving_out_of_order_are_accepted_when_they_chain(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    five = model_of(5, -2_000, seed=2)
    six = model_of(6, five.new_balance_cents, seed=3)
    await _import(session, account_id, pdf_for(six))

    result = await _import(session, account_id, pdf_for(five))

    assert result.already_imported is False


async def test_the_same_volgnummer_in_a_new_year_is_a_new_statement(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    await _import(session, account_id, pdf_for(model_of(3, seed=2, year=2026)))

    result = await _import(session, account_id, pdf_for(model_of(3, seed=3, year=2027)))

    assert result.already_imported is False
    assert (await _counts(session, account_id))[1] == 2


async def test_december_and_the_next_january_chain(session: AsyncSession) -> None:
    account_id = await _ics(session)
    december = model_of(12, -2_000, seed=2, year=2026)
    await _import(session, account_id, pdf_for(december))

    result = await _import(
        session, account_id, pdf_for(model_of(1, december.new_balance_cents, seed=3, year=2027))
    )

    assert result.already_imported is False


async def test_a_january_that_does_not_continue_december_is_rejected(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    december = model_of(12, -2_000, seed=2, year=2026)
    await _import(session, account_id, pdf_for(december))
    await session.commit()
    january = model_of(1, december.new_balance_cents + 1, seed=3, year=2027)

    error = await _rejected(session, account_id, pdf_for(january))

    assert (error.status, error.code) == (409, "statement_chain")
    assert isinstance(error.details, StatementChainDetails)
    assert error.details.neighbour_volgnummer == 12
    assert error.details.neighbour_statement_date == date(2026, 12, 15)


async def test_a_january_is_not_chained_to_the_same_years_february(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    await _import(session, account_id, pdf_for(model_of(2, -50_000, seed=2, year=2026)))

    result = await _import(session, account_id, pdf_for(model_of(1, -1_000, seed=3, year=2027)))

    assert result.already_imported is False


async def test_a_parser_failure_is_statement_format_naming_the_check_and_line(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    lines = unrecognized_line(render_lines(model_of(5)))
    with pytest.raises(StatementFormatError) as expected:
        parse_statement(lines)
    assert expected.value.line_no is not None

    error = await _rejected(session, account_id, statement_pdf(lines))

    assert (error.status, error.code) == (422, "statement_format")
    assert str(expected.value) in str(error)
    assert str(error) == f"The statement failed a check: {expected.value}"
    assert await _counts(session, account_id) == (0, 0, 0)


async def test_a_dropped_row_fails_a_check_without_quoting_the_statement(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    lines = drop_row(render_lines(model_of(5)))

    error = await _rejected(session, account_id, statement_pdf(lines))

    assert error.code == "statement_format"
    assert not any(line.strip() in str(error) for line in lines[:40] if len(line.strip()) > 12)


async def test_bytes_that_are_not_a_pdf_are_statement_format_unreadable(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)

    error = await _rejected(session, account_id, b"Datum,Bedrag\n")

    assert (error.status, error.code) == (422, "statement_format")
    assert str(error).endswith(Check.UNREADABLE.value)


async def test_an_empty_statement_still_stores_its_statement_row(session: AsyncSession) -> None:
    account_id = await _ics(session)

    result = await _import(session, account_id, pdf_for(empty_model(5)))

    assert (result.rows_read, result.inserted, result.volgnummer) == (0, 0, 5)
    assert await _counts(session, account_id) == (1, 1, 0)


async def test_a_voided_statements_number_imports_again_replacing_the_row(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    model = model_of(5)
    first = await _import(session, account_id, pdf_for(model))
    await void_batch(session, first.batch_id, "wrong card")
    replacement = replace(model, previous_balance_cents=model.previous_balance_cents - 500)

    second = await _import(session, account_id, pdf_for(replacement))

    assert second.already_imported is False
    assert second.batch_id != first.batch_id
    stored = (await session.scalars(select(StoredStatement))).all()
    assert [(s.volgnummer, s.import_batch_id) for s in stored] == [(5, second.batch_id)]


async def test_a_replacement_for_a_voided_statement_is_checked_against_its_neighbours(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    before = model_of(4, seed=2)
    await _import(session, account_id, pdf_for(before))
    five = model_of(5, before.new_balance_cents, seed=3)
    first = await _import(session, account_id, pdf_for(five))
    await void_batch(session, first.batch_id, "wrong card")
    await session.commit()
    wrong = model_of(5, before.new_balance_cents + 1, seed=4)

    error = await _rejected(session, account_id, pdf_for(wrong))

    assert (error.status, error.code) == (409, "statement_chain")
    stored = (
        await session.scalars(select(StoredStatement).where(StoredStatement.volgnummer == 5))
    ).all()
    assert [s.import_batch_id for s in stored] == [first.batch_id]


async def test_a_voided_neighbour_is_ignored_by_the_chain_check(session: AsyncSession) -> None:
    account_id = await _ics(session)
    before = model_of(4, seed=2)
    first = await _import(session, account_id, pdf_for(before))
    await void_batch(session, first.batch_id, "wrong card")

    result = await _import(session, account_id, pdf_for(model_of(5, before.new_balance_cents + 1)))

    assert result.already_imported is False


async def test_an_unknown_account_is_not_found(session: AsyncSession) -> None:
    error = await _rejected(session, 999_999, pdf_for(model_of(5)))

    assert (error.status, error.code) == (404, "not_found")


async def test_the_statement_is_read_under_the_pdfium_lock_off_the_event_loop(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    account_id = await _ics(session)
    seen: list[tuple[bool, str]] = []
    original = ics.extract_lines

    def watching(pdf: bytes) -> list[str]:
        seen.append((statement_import._PDFIUM_LOCK.locked(), threading.current_thread().name))
        return original(pdf)

    monkeypatch.setattr("app.statement_import.extract_lines", watching)

    await _import(session, account_id, pdf_for(model_of(5)))

    assert seen == [(True, seen[0][1])]
    assert seen[0][1] != threading.main_thread().name


async def test_a_statements_payment_row_is_matched_with_the_stored_abn_amro_payment(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    model = model_of(5, -43_210)
    (payment,) = [row for row in model.account_rows if row.description == COLLECTION]
    abn = await make_account(session, bank_name=BankName.ABN_AMRO)
    paid = await make_transaction(
        session,
        abn,
        amount_cents=-payment.amount_cents,
        booked_on=payment.booked_on,
        description="SEPA Incasso International Card Services BV",
        raw_description="SEPA Incasso International Card Services BV",
    )
    paid_id = paid.id

    result = await _import(session, account_id, pdf_for(model))

    assert (result.transfers_matched, result.unmatched_card_payment_count) == (1, 0)
    match = await session.scalar(select(TransferMatch))
    assert match is not None and match.source_id == paid_id


async def test_a_statement_with_no_stored_payment_reports_nothing_matched(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)

    result = await _import(session, account_id, pdf_for(model_of(5, -43_210)))

    assert (result.transfers_matched, result.unmatched_card_payment_count) == (0, 0)


async def test_an_already_imported_result_counts_the_unmatched_payments_now(
    session: AsyncSession,
) -> None:
    account_id = await _ics(session)
    pdf = pdf_for(model_of(5, -43_210))
    await _import(session, account_id, pdf)
    abn = await make_account(session, bank_name=BankName.ABN_AMRO)
    await make_transaction(
        session,
        abn,
        amount_cents=-99_999,
        description="SEPA Incasso International Card Services BV",
        raw_description="SEPA Incasso International Card Services BV",
    )

    again = await _import(session, account_id, pdf)

    assert again.already_imported is True
    assert (again.transfers_matched, again.unmatched_card_payment_count) == (0, 1)
