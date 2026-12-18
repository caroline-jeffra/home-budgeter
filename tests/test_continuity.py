"""Tests for the balance chain and where it breaks."""

from datetime import date, timedelta
from unittest.mock import ANY

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.continuity import (
    ChainBreak,
    ContinuityReport,
    _merge_shared_days,
    chain_breaks,
    classify,
    overlap_window,
)
from app.ingest import import_rows
from app.models import Account, ImportBatch, Transaction
from tests.error_helpers import details_of
from tests.factories import make_account, make_import_batch, make_transaction
from tests.import_helpers import AUTH, csv_upload, upload_and_run
from tests.test_ingest import BEA_LINE, HEADER, TRTP_LINE

# Continues TRTP_LINE: opens at its closing balance, 236.04.
NEXT_LINE = (
    "12345678,EUR,20260809,20260809,236.04,226.04,-10.00,"
    '"BEA, Google Pay  ALBERT HEIJN 1234,PAS410"'
)

# TRTP_LINE continues this one: closes at its opening balance, 86.04
OPENING_LINE = (
    '12345678,EUR,20260807,20260807,96.04,86.04,-10.00,"BEA, Google Pay  ALBERT HEIJN 1234,PAS410"'
)

# The bank restates 08-08's +150.00 as +140.00: same day, same opening balance.
RESTATED_TRTP_LINE = TRTP_LINE.replace("236.04,150.00", "226.04,140.00")


async def _import(session: AsyncSession, account: Account, lines: list[str]) -> ImportBatch:
    """Imports CSV lines into a fresh batch for the account."""
    batch = await make_import_batch(session, account)
    await import_rows(session, account, lines, import_batch_id=batch.id)
    return batch


async def test_a_continuous_chain_has_no_breaks(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    await _import(session, account, [HEADER, TRTP_LINE, NEXT_LINE])

    assert await chain_breaks(session, account.id) == []


async def test_a_break_is_reported_at_the_row_that_does_not_continue(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    # BEA closes at 190.60; TRTP opens at 86.04.
    batch = await _import(session, account, [HEADER, BEA_LINE, TRTP_LINE])

    assert await chain_breaks(session, account.id) == [
        ChainBreak(ANY, date(2026, 8, 8), batch.id, 19060, 8604)
    ]


async def test_chain_follows_booking_date_not_import_order(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    # The later row is imported first.
    await _import(session, account, [HEADER, NEXT_LINE])
    await _import(session, account, [HEADER, TRTP_LINE])

    assert await chain_breaks(session, account.id) == []


async def test_manual_transactions_do_not_hide_a_break(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    batch = await _import(session, account, [HEADER, BEA_LINE, TRTP_LINE])
    # No balance and no batch: without the filter it sorts between BEA and TRTP.
    await make_transaction(session, account, booked_on=date(2026, 8, 7))

    assert await chain_breaks(session, account.id) == [
        ChainBreak(ANY, date(2026, 8, 8), batch.id, 19060, 8604)
    ]


async def test_breaks_are_scoped_to_one_account(session: AsyncSession) -> None:
    a = await make_account(session, bank_name="abn_amro")
    b = await make_account(session, bank_name="abn_amro")
    await _import(session, a, [HEADER, TRTP_LINE, NEXT_LINE])
    # On its own this row is fine; mixed into A's chain it breaks before TRTP.
    await _import(session, b, [HEADER, BEA_LINE])

    assert await chain_breaks(session, a.id) == []


def _brk(transaction_id: int, day: date) -> ChainBreak:
    """A break with throwaway balances; classify() only reads the id and date."""
    return ChainBreak(transaction_id, day, 1, 0, 1)


def test_a_new_break_on_the_overlap_edge_is_a_conflict() -> None:
    day = date(2026, 8, 8)
    brk = _brk(1, day)

    assert classify([], [brk], (day, day)) == ContinuityReport([], [], [brk])


def test_a_break_that_persists_is_neither_opened_nor_closed() -> None:
    brk = _brk(1, date(2026, 8, 8))

    assert classify([brk], [brk], None) == ContinuityReport([], [], [])


async def test_filling_a_hole_has_no_overlap(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    # Stored rows on 08-07 and 08-09; the batch brings the missing 08-08.
    await _import(session, account, [HEADER, BEA_LINE, NEXT_LINE])
    second = await _import(session, account, [HEADER, TRTP_LINE])

    assert await overlap_window(session, account.id, second.id) is None


async def test_overlap_is_the_span_of_stored_rows_inside_the_batch(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    await _import(session, account, [HEADER, TRTP_LINE])
    # The batch spans 08-07 to 08-09, but only 08-08 was already stored.
    second = await _import(session, account, [HEADER, BEA_LINE, TRTP_LINE, NEXT_LINE])

    assert await overlap_window(session, account.id, second.id) == (
        date(2026, 8, 8),
        date(2026, 8, 8),
    )


async def _upload(
    client: AsyncClient, session: AsyncSession, account_id: int, lines: list[str]
) -> Response:
    """Uploads CSV lines, runs the queued import and answers what the import gave."""
    return await upload_and_run(client, session, account_id, csv_upload(lines))


async def test_import_reports_a_gap_it_opens(client: AsyncClient, session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    await _upload(client, session, account.id, [HEADER, BEA_LINE])
    # Nothing links 08-07 (closes 190.60) to 08-09 (opens 236.04).
    second = await _upload(client, session, account.id, [HEADER, NEXT_LINE])

    assert second.status_code == 200
    assert second.json()["gaps_opened"] == [
        {
            "transaction_id": ANY,
            "booked_on": "2026-08-09",
            "import_batch_id": second.json()["batch_id"],
            "expected_before_cents": 19060,
            "actual_before_cents": 23604,
        }
    ]
    assert second.json()["gaps_closed"] == []


async def test_import_reports_a_gap_it_closes(client: AsyncClient, session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    # TRTP is missing between OPENING (closes 86.04) and NEXT (opens 236.04).
    first = await _upload(client, session, account.id, [HEADER, OPENING_LINE, NEXT_LINE])
    second = await _upload(client, session, account.id, [HEADER, TRTP_LINE])

    assert len(first.json()["gaps_opened"]) == 1
    assert second.json()["gaps_closed"] == first.json()["gaps_opened"]
    assert second.json()["gaps_opened"] == []


async def test_a_restated_row_is_a_conflict_and_writes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name="abn_amro")

    account_id = account.id
    first = await _upload(client, session, account_id, [HEADER, TRTP_LINE, NEXT_LINE])
    assert first.status_code == 200
    second = await _upload(client, session, account_id, [HEADER, RESTATED_TRTP_LINE])

    assert second.status_code == 409
    assert details_of(second)["conflicts"] == [
        {"booked_on": "2026-08-08", "expected_before_cents": 23604, "actual_before_cents": 8604}
    ]
    transactions = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.account_id == account_id)
    )
    batches = await session.scalar(
        select(func.count()).select_from(ImportBatch).where(ImportBatch.account_id == account_id)
    )
    assert (transactions, batches) == (2, 1)


async def test_reconciliation_unknown_account_is_404(client: AsyncClient) -> None:
    response = await client.get("/accounts/999999/reconciliation", headers=AUTH)

    assert response.status_code == 404


async def test_reconciliation_lists_the_accounts_gaps(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    await _upload(client, session, account.id, [HEADER, BEA_LINE])
    second = await _upload(client, session, account.id, [HEADER, NEXT_LINE])

    response = await client.get(f"/accounts/{account.id}/reconciliation", headers=AUTH)

    assert response.json() == {
        "account_id": account.id,
        "continuous": False,
        "gaps": second.json()["gaps_opened"],
    }


async def test_reconciliation_of_a_continuous_account(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    await _upload(client, session, account.id, [HEADER, TRTP_LINE, NEXT_LINE])

    response = await client.get(f"/accounts/{account.id}/reconciliation", headers=AUTH)

    assert response.json() == {"account_id": account.id, "continuous": True, "gaps": []}


# --- shared days: the chain follows the balances ---------------------------------------------

DAY = date(2026, 3, 10)


async def _row(
    session: AsyncSession,
    account: Account,
    batch: ImportBatch,
    line_no: int | None,
    before: int,
    after: int,
    day: date = DAY,
) -> int:
    transaction = await make_transaction(
        session,
        account,
        booked_on=day,
        amount_cents=after - before,
        balance_before_cents=before,
        balance_after_cents=after,
        import_batch_id=batch.id,
        line_no=line_no,
    )
    return transaction.id


async def _two_batches(session: AsyncSession) -> tuple[Account, ImportBatch, ImportBatch]:
    account = await make_account(session, bank_name="abn_amro")
    return (
        account,
        await make_import_batch(session, account),
        await make_import_batch(session, account),
    )


async def test_fill_rows_before_the_stored_rows_of_a_day_give_no_break(
    session: AsyncSession,
) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 300, 400)
    await _row(session, account, stored, 3, 400, 500)
    await _row(session, account, fill, 2, 100, 200)
    await _row(session, account, fill, 3, 200, 300)

    assert await chain_breaks(session, account.id) == []


async def test_fill_rows_between_and_after_the_stored_rows_give_no_break(
    session: AsyncSession,
) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 100, 200)
    await _row(session, account, stored, 3, 400, 500)
    await _row(session, account, fill, 2, 200, 300)
    await _row(session, account, fill, 3, 300, 400)
    await _row(session, account, fill, 4, 500, 600)

    assert await chain_breaks(session, account.id) == []


async def test_a_missing_row_is_one_break_on_the_true_row(session: AsyncSession) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 100, 200)
    stored_late = await _row(session, account, stored, 3, 400, 500)
    # The fill holds rows 200->300 and 300->350; the 350->400 row is still missing.
    await _row(session, account, fill, 2, 200, 300)
    await _row(session, account, fill, 3, 300, 350)

    assert await chain_breaks(session, account.id) == [
        ChainBreak(stored_late, DAY, stored.id, 350, 400)
    ]


async def test_a_balance_repeated_within_the_day_is_no_false_break(session: AsyncSession) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 100, 50)
    await _row(session, account, stored, 3, 50, 100)  # a refund back to the earlier balance
    await _row(session, account, stored, 4, 100, 60)
    await _row(session, account, fill, 2, 60, 70)

    assert await chain_breaks(session, account.id) == []


async def test_equal_cost_orders_take_the_lowest_batch_first(session: AsyncSession) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 100, 200)
    incoming = await _row(session, account, fill, 2, 100, 250)

    # Either order costs one break; the stored batch goes first, so the incoming row is blamed.
    assert await chain_breaks(session, account.id) == [ChainBreak(incoming, DAY, fill.id, 200, 100)]


async def test_a_third_batch_keeps_a_stored_gap_on_the_same_row(session: AsyncSession) -> None:
    account, first, second = await _two_batches(session)
    third = await make_import_batch(session, account)
    await _row(session, account, first, 2, 100, 200)
    gapped = await _row(session, account, first, 3, 300, 400)
    await _row(session, account, second, 2, 400, 450)
    before = await chain_breaks(session, account.id)
    await _row(session, account, third, 2, 450, 500)

    after = await chain_breaks(session, account.id)
    assert [b.transaction_id for b in before] == [gapped]
    assert [b.transaction_id for b in after] == [gapped]


async def test_the_cap_falls_back_to_the_batch_order(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("app.continuity.MAX_MERGE_STATES", 1)
    # The migration tests' fileConfig leaves existing loggers disabled.
    monkeypatch.setattr("app.continuity.logger.disabled", False)
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 300, 400)
    fill_row = await _row(session, account, fill, 2, 100, 200)

    with caplog.at_level("WARNING"):
        breaks = await chain_breaks(session, account.id)

    # The (batch, line_no) order puts the fill row after the stored one: one break, as today.
    assert breaks == [ChainBreak(fill_row, DAY, fill.id, 400, 100)]
    [record] = [r for r in caplog.records if r.name == "app.continuity"]
    assert "past the merge budget" in record.getMessage()
    # The account, the count of days and the first day: never a row's balance.
    assert record.args == (account.id, 1, DAY)


async def test_the_merge_budget_covers_the_whole_call_not_each_day(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # One row from each of two batches: (1 + 1) * (1 + 1) positions times 2 lanes = 8 states.
    monkeypatch.setattr("app.continuity.MAX_MERGE_STATES", 8)
    monkeypatch.setattr("app.continuity.logger.disabled", False)
    account, stored, fill = await _two_batches(session)
    later = DAY + timedelta(days=1)
    await _row(session, account, stored, 2, 300, 400)
    await _row(session, account, fill, 2, 100, 200)
    await _row(session, account, stored, 3, 300, 400, day=later)
    await _row(session, account, fill, 3, 100, 300, day=later)

    with caplog.at_level("WARNING"):
        await chain_breaks(session, account.id)

    [record] = [r for r in caplog.records if r.name == "app.continuity"]
    assert record.args == (account.id, 1, later)


async def test_a_shared_day_with_a_null_line_no_does_not_raise(session: AsyncSession) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, None, 100, 200)
    await _row(session, account, fill, 2, 200, 300)

    assert await chain_breaks(session, account.id) == []


async def test_the_day_after_a_shared_day_is_checked_against_the_merged_close(
    session: AsyncSession,
) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 300, 400)
    await _row(session, account, fill, 2, 100, 300)
    await _row(session, account, stored, 3, 400, 450, day=date(2026, 3, 11))

    assert await chain_breaks(session, account.id) == []


async def test_a_real_break_after_a_shared_day_is_reported_on_the_next_row(
    session: AsyncSession,
) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, 2, 300, 400)
    await _row(session, account, fill, 2, 100, 300)
    after = await _row(session, account, stored, 3, 999, 1000, day=date(2026, 3, 11))

    assert await chain_breaks(session, account.id) == [
        ChainBreak(after, date(2026, 3, 11), stored.id, 400, 999)
    ]


async def test_consecutive_shared_days_merge_in_order(session: AsyncSession) -> None:
    account, stored, fill = await _two_batches(session)
    next_day = date(2026, 3, 11)
    await _row(session, account, stored, 2, 300, 400)
    await _row(session, account, fill, 2, 100, 300)
    await _row(session, account, stored, 3, 500, 600, day=next_day)
    await _row(session, account, fill, 3, 400, 500, day=next_day)

    assert await chain_breaks(session, account.id) == []


async def test_a_single_batch_day_is_unchanged(session: AsyncSession) -> None:
    account, stored, _ = await _two_batches(session)
    row = await _row(session, account, stored, 2, 100, 200)
    later = await _row(session, account, stored, 3, 250, 300)

    assert await chain_breaks(session, account.id) == [ChainBreak(later, DAY, stored.id, 200, 250)]
    assert row


async def test_a_shared_day_voided_mid_call_is_skipped_not_a_500(session: AsyncSession) -> None:
    account, stored, _ = await _two_batches(session)
    kept = await _row(session, account, stored, 2, 100, 200)

    # The day was found shared, then a concurrent void removed its rows.
    breaks = await _merge_shared_days(session, account.id, [], [DAY - timedelta(days=1)])

    assert breaks == []
    assert kept


async def test_rows_tied_on_batch_and_line_no_order_by_id(session: AsyncSession) -> None:
    account, stored, fill = await _two_batches(session)
    await _row(session, account, stored, None, 100, 200)
    second = await _row(session, account, stored, None, 300, 400)
    await _row(session, account, fill, 2, 900, 950)

    breaks = await chain_breaks(session, account.id)

    assert [b.transaction_id for b in breaks][:1] == [second]
