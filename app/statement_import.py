"""The ICS statement import, and the one entry the job runner calls for any upload.

`import_statement` has the contract of `import_csv`: one function, one transaction, never a
commit, and an `ImportRejected` for anything it will not store."""

import asyncio
import hashlib
import threading
from http import HTTPStatus

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.card_payments import match_card_payments, unmatched_card_payments
from app.errors import ErrorCode, StatementChainDetails
from app.ics import Statement, StatementFormatError, extract_lines, parse_statement
from app.importer import (
    AccountBusy,
    ImportRejected,
    already_imported,
    collision,
    import_csv,
    stored_batch_result,
)
from app.ingest import NORMALIZER_VERSION, import_parsed
from app.models import Account, BankName, ImportBatch, Transaction, month_index
from app.models import Statement as StoredStatement
from app.rules import apply_rules
from app.schemas import ImportResult

# pdfium is not thread-safe: one statement is read at a time in this process.
_PDFIUM_LOCK = threading.Lock()


def read_statement(raw: bytes) -> Statement:
    """The parsed statement of a PDF, or a `StatementFormatError`. Runs in a worker thread."""
    with _PDFIUM_LOCK:
        return parse_statement(extract_lines(raw))


def _totals(statement: Statement) -> tuple[int, int, int, int]:
    return (
        statement.previous_balance_cents,
        statement.payments_cents,
        statement.spending_cents,
        statement.new_balance_cents,
    )


def _stored_totals(stored: StoredStatement) -> tuple[int, int, int, int]:
    return (
        stored.previous_balance_cents,
        stored.payments_total_cents,
        stored.spending_total_cents,
        stored.new_balance_cents,
    )


async def _live_neighbour(
    session: AsyncSession, account_id: int, index: int
) -> StoredStatement | None:
    """The stored statement at this month index whose batch is not voided, if any."""
    found: StoredStatement | None = await session.scalar(
        select(StoredStatement)
        .join(ImportBatch, ImportBatch.id == StoredStatement.import_batch_id)
        .where(
            StoredStatement.account_id == account_id,
            StoredStatement.month_index == index,
            ImportBatch.voided_at.is_(None),
        )
    )
    return found


def _chain_break(
    neighbour: StoredStatement, expected_cents: int, actual_cents: int
) -> ImportRejected:
    return ImportRejected(
        HTTPStatus.CONFLICT,
        ErrorCode.STATEMENT_CHAIN,
        "The statement's balance does not continue the stored statement next to it. "
        "Nothing was imported.",
        details=StatementChainDetails(
            neighbour_volgnummer=neighbour.volgnummer,
            neighbour_statement_date=neighbour.statement_date,
            expected_balance_cents=expected_cents,
            actual_balance_cents=actual_cents,
        ),
    )


async def _check_chain(session: AsyncSession, account_id: int, statement: Statement) -> None:
    """Rejects a statement whose balances disagree with its stored neighbours.

    Only the statements one place before and after are compared, by month index, so December
    and the next January are neighbours; a missing one skips its check: statements may arrive
    in any order and with gaps."""
    index = month_index(statement.statement_date, statement.volgnummer)
    before = await _live_neighbour(session, account_id, index - 1)
    if before is not None and before.new_balance_cents != statement.previous_balance_cents:
        raise _chain_break(before, before.new_balance_cents, statement.previous_balance_cents)
    after = await _live_neighbour(session, account_id, index + 1)
    if after is not None and after.previous_balance_cents != statement.new_balance_cents:
        raise _chain_break(after, after.previous_balance_cents, statement.new_balance_cents)


async def import_statement(
    session: AsyncSession, account_id: int, raw: bytes, filename: str
) -> ImportResult:
    """Imports one ICS statement PDF into an account, or raises `ImportRejected`.

    Never commits or rolls back: the caller commits on a result, and rolls back on a rejection
    or any other exception. A statement already stored, as the same file or as the same
    year and `volgnummer` with the same totals, returns its original batch."""
    account = await session.get(Account, account_id)
    if account is None:
        raise ImportRejected(
            HTTPStatus.NOT_FOUND, ErrorCode.NOT_FOUND, f"No account with id {account_id}"
        )
    if BankName(account.bank_name) is not BankName.ICS:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            ErrorCode.INVALID_REQUEST,
            f"{BankName(account.bank_name).value} accounts import from CSV files, not statements",
        )

    file_sha256 = hashlib.sha256(raw).hexdigest()
    stored = await stored_batch_result(session, account, file_sha256)
    if stored is not None:
        return stored

    # Released at commit or rollback.
    locked = await session.scalar(select(func.pg_try_advisory_xact_lock(account.id)))
    if not locked:
        raise AccountBusy

    try:
        statement = await asyncio.to_thread(read_statement, raw)
    except StatementFormatError as exc:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            ErrorCode.STATEMENT_FORMAT,
            f"The statement failed a check: {exc}",
        ) from exc

    existing = await session.execute(
        select(StoredStatement, ImportBatch)
        .join(ImportBatch, ImportBatch.id == StoredStatement.import_batch_id)
        .where(
            StoredStatement.account_id == account.id,
            StoredStatement.month_index
            == month_index(statement.statement_date, statement.volgnummer),
        )
    )
    if (found := existing.first()) is not None:
        stored_statement, stored_batch = found
        if stored_batch.voided_at is not None:
            # Replaced below, in this transaction: a rejection rolls the delete back.
            await session.delete(stored_statement)
            await session.flush()
        elif _stored_totals(stored_statement) == _totals(statement):
            return await already_imported(session, account, stored_batch)
        else:
            raise ImportRejected(
                HTTPStatus.CONFLICT,
                ErrorCode.STATEMENT_CHANGED,
                "A statement with this year and number is already stored with different "
                "totals. "
                "Nothing was imported.",
            )

    await _check_chain(session, account.id, statement)

    batch = ImportBatch(
        account_id=account.id,
        filename=filename,
        size=len(raw),
        file_sha256=file_sha256,
        raw_bytes=raw,
        bank_profile=account.bank_name,
        normalizer_version=NORMALIZER_VERSION,
        rows_read=0,
        inserted=0,
        skipped=0,
        cosmetic_matches=0,
        real_disagreements=0,
    )
    session.add(batch)
    try:
        await session.flush()
        session.add(
            StoredStatement(
                account_id=account.id,
                import_batch_id=batch.id,
                volgnummer=statement.volgnummer,
                statement_date=statement.statement_date,
                previous_balance_cents=statement.previous_balance_cents,
                payments_total_cents=statement.payments_cents,
                spending_total_cents=statement.spending_cents,
                new_balance_cents=statement.new_balance_cents,
            )
        )
        await session.flush()
    except IntegrityError as exc:
        raise collision(
            exc, ErrorCode.IMPORT_BUSY, "This statement is already being imported."
        ) from exc

    try:
        summary = await import_parsed(session, account, iter(statement.rows), batch.id)
    except IntegrityError as exc:
        raise collision(
            exc,
            ErrorCode.IMPORT_CHANGED,
            "A row in this statement collided with a transaction written during the "
            "import. Nothing was imported; retry the upload.",
        ) from exc

    batch.rows_read = summary.rows_read
    batch.inserted = summary.inserted
    batch.skipped = summary.rows_read - summary.inserted
    categorized = await apply_rules(session, import_batch_id=batch.id)
    imported = await session.scalars(
        select(Transaction.id).where(Transaction.import_batch_id == batch.id)
    )
    transfers_matched = await match_card_payments(session, imported.all())
    return ImportResult(
        account_id=account.id,
        rows_read=batch.rows_read,
        inserted=batch.inserted,
        skipped=batch.skipped,
        batch_id=batch.id,
        already_imported=False,
        gaps_opened=None,
        gaps_closed=None,
        cosmetic_matches=0,
        real_disagreements=0,
        disagreements=[],
        categorized=categorized,
        volgnummer=statement.volgnummer,
        transfers_matched=transfers_matched,
        unmatched_card_payment_count=len(await unmatched_card_payments(session)),
    )


async def import_upload(
    session: AsyncSession, account_id: int, raw: bytes, filename: str
) -> ImportResult:
    """Imports an upload by its account's bank: a statement PDF for ICS, a CSV otherwise.

    An unknown account is left to the importer, which rejects it the same way for both."""
    account = await session.get(Account, account_id)
    if account is not None and BankName(account.bank_name) is BankName.ICS:
        return await import_statement(session, account_id, raw, filename)
    return await import_csv(session, account_id, raw, filename)
