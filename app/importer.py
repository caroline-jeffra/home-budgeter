"""The CSV import itself, free of HTTP: one function, one transaction, the caller commits it."""

import hashlib
import logging
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import TextIO

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.card_payments import match_card_payments, unmatched_card_payments
from app.continuity import chain_breaks, classify, overlap_window
from app.db import UNIQUE_VIOLATION, sqlstate
from app.errors import (
    INTERNAL_MESSAGE,
    BalanceConflict,
    BalanceConflictItem,
    ErrorCode,
    ErrorDetails,
    log_unexpected,
)
from app.ingest import (
    NORMALIZER_VERSION,
    PROFILES,
    CsvFormatError,
    ImportSummary,
    UnsupportedProfile,
    import_rows,
    open_text,
)
from app.models import Account, BankName, ImportBatch, Transaction
from app.models import Statement as StoredStatement
from app.rules import apply_rules
from app.schemas import ImportResult

logger = logging.getLogger(__name__)


class ImportRejected(Exception):
    """An import that cannot succeed as asked: an HTTP-shaped status, a detail, and a retry hint.

    `detail` is text, or the balance conflict list. `details` is the typed `details` of the
    error body for a text detail that needs one, such as a statement's chain; a balance
    conflict carries its own. `transient` marks a failure another attempt may get past (a
    collision with a concurrent write), as opposed to a verdict on the file itself."""

    def __init__(
        self,
        status: HTTPStatus,
        code: ErrorCode,
        detail: str | BalanceConflict,
        *,
        details: ErrorDetails = None,
        transient: bool = False,
    ) -> None:
        """Keeps the status, the code, the detail and whether a retry may help."""
        super().__init__(detail if isinstance(detail, str) else detail.message)
        self.status = status
        self.code = code
        self.detail = detail
        self.details = details
        self.transient = transient


class AccountBusy(ImportRejected):
    """Another transaction holds the account's import lock; it ends with its holder."""

    def __init__(self) -> None:
        """Always the same 409 and always transient."""
        super().__init__(
            HTTPStatus.CONFLICT,
            ErrorCode.IMPORT_BUSY,
            "Another import for this account is in progress; retry when it finishes.",
            transient=True,
        )


async def stored_batch_result(
    session: AsyncSession, account: Account, file_sha256: str
) -> ImportResult | None:
    """The `already_imported` result for a file stored as a live batch, None if it is not stored.

    A file stored as a voided batch is a 409 rejection: upload a fresh export."""
    existing = await session.scalar(
        select(ImportBatch).where(
            ImportBatch.account_id == account.id, ImportBatch.file_sha256 == file_sha256
        )
    )
    if existing is None:
        return None
    if existing.voided_at is not None:
        raise ImportRejected(
            HTTPStatus.CONFLICT,
            ErrorCode.FILE_VOIDED,
            f"this file was imported as batch {existing.id} and voided: "
            f"{existing.void_reason}; upload a fresh export",
        )
    return await already_imported(session, account, existing)


async def already_imported(
    session: AsyncSession, account: Account, batch: ImportBatch
) -> ImportResult:
    """The `already_imported` result for a stored batch, with its statement's `volgnummer`.

    Nothing is matched again, so `transfers_matched` is 0, but the unmatched card payments are
    counted now: a re-upload still shows a missing statement."""
    volgnummer = await session.scalar(
        select(StoredStatement.volgnummer).where(StoredStatement.import_batch_id == batch.id)
    )
    return ImportResult(
        account_id=account.id,
        rows_read=batch.rows_read,
        inserted=batch.inserted,
        skipped=batch.skipped,
        batch_id=batch.id,
        already_imported=True,
        gaps_opened=None,
        gaps_closed=None,
        cosmetic_matches=batch.cosmetic_matches,
        real_disagreements=batch.real_disagreements,
        disagreements=None,
        categorized=0,
        volgnummer=volgnummer,
        unmatched_card_payment_count=len(await unmatched_card_payments(session)),
    )


def decode_upload(raw: bytes, bank: BankName) -> TextIO:
    """The file as text lines, or a 400 rejection when it decodes in neither encoding."""
    profile = PROFILES[bank]
    try:
        return open_text(raw, profile)
    except UnicodeDecodeError as exc:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            ErrorCode.CSV_ENCODING,
            f"File is neither UTF-8 nor {profile.fallback_encoding or 'a known fallback'}",
        ) from exc


def collision(exc: IntegrityError, code: ErrorCode, detail: str) -> ImportRejected:
    """The rejection for an integrity error during an import.

    A unique violation is a concurrent write the next attempt can get past, so it is the
    transient `code`. Any other violation is the same on every attempt, so it fails for good
    as an internal error, logged without any value of the file."""
    if sqlstate(exc) == UNIQUE_VIOLATION:
        return ImportRejected(HTTPStatus.CONFLICT, code, detail, transient=True)
    log_unexpected(logger, "import hit an integrity violation", exc)
    return ImportRejected(HTTPStatus.INTERNAL_SERVER_ERROR, ErrorCode.INTERNAL, INTERNAL_MESSAGE)


PDF_MAGIC = b"%PDF-"


async def check_upload(session: AsyncSession, account: Account, raw: bytes) -> ImportResult | None:
    """What an upload can be answered from stored data alone, before any job is made.

    Returns the `already_imported` result for a file stored as a live batch, raises a
    rejection for a voided file, for undecodable bytes (a CSV) or for a file that does not
    start like a PDF (a statement), and returns None when the file needs importing."""
    stored = await stored_batch_result(session, account, hashlib.sha256(raw).hexdigest())
    if stored is not None:
        return stored
    bank = BankName(account.bank_name)
    if bank is BankName.ICS:
        if not raw.startswith(PDF_MAGIC):
            raise ImportRejected(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                ErrorCode.STATEMENT_FORMAT,
                "An ICS account takes a statement PDF; this file is not a PDF",
            )
        return None
    decode_upload(raw, bank)
    return None


RowsImporter = Callable[..., Awaitable[ImportSummary]]


async def import_csv(
    session: AsyncSession,
    account_id: int,
    raw: bytes,
    filename: str,
    *,
    rows_importer: RowsImporter = import_rows,
) -> ImportResult:
    """Imports one bank CSV into an account and returns the outcome, or raises `ImportRejected`.

    Never commits or rolls back: the caller commits on a result, and rolls back on a
    rejection or any other exception. Re-importing a stored file returns its original batch."""
    account = await session.get(Account, account_id)
    if account is None:
        raise ImportRejected(
            HTTPStatus.NOT_FOUND, ErrorCode.NOT_FOUND, f"No account with id {account_id}"
        )

    bank = BankName(account.bank_name)
    if bank not in PROFILES:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            ErrorCode.CSV_UNSUPPORTED_ACCOUNT,
            f"{bank.value} accounts have no CSV import; they import from statements",
        )

    file_sha256 = hashlib.sha256(raw).hexdigest()
    stored = await stored_batch_result(session, account, file_sha256)
    if stored is not None:
        return stored
    lines = decode_upload(raw, bank)

    # Released at commit or rollback.
    locked = await session.scalar(select(func.pg_try_advisory_xact_lock(account.id)))
    if not locked:
        raise AccountBusy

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
    except IntegrityError as exc:
        raise collision(exc, ErrorCode.IMPORT_BUSY, "This file is already being imported.") from exc

    before = await chain_breaks(session, account.id)
    try:
        summary = await rows_importer(session, account, lines, import_batch_id=batch.id)
    except UnsupportedProfile as exc:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY, ErrorCode.CSV_UNSUPPORTED_ACCOUNT, str(exc)
        ) from exc
    except CsvFormatError as exc:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY, ErrorCode.CSV_FORMAT, str(exc)
        ) from exc
    except IntegrityError as exc:
        raise collision(
            exc,
            ErrorCode.IMPORT_CHANGED,
            "A row in this file collided with a transaction written during the "
            "import. Nothing was imported; retry the upload.",
        ) from exc
    if summary.rows_read == 0:
        raise ImportRejected(
            HTTPStatus.UNPROCESSABLE_ENTITY, ErrorCode.CSV_EMPTY, "File has no transactions"
        )

    report = classify(
        before,
        await chain_breaks(session, account.id),
        await overlap_window(session, account.id, batch.id),
    )
    if report.conflicts:
        raise ImportRejected(
            HTTPStatus.CONFLICT,
            ErrorCode.BALANCE_CONFLICT,
            BalanceConflict(
                message="The file disagrees with stored rows where they overlap. "
                "Nothing was imported; void the stored batch to replace it.",
                conflicts=[
                    BalanceConflictItem(
                        booked_on=b.booked_on,
                        expected_before_cents=b.expected_before_cents,
                        actual_before_cents=b.actual_before_cents,
                    )
                    for b in report.conflicts
                ],
            ),
        )

    batch.rows_read = summary.rows_read
    batch.inserted = summary.inserted
    batch.skipped = summary.rows_read - summary.inserted
    batch.cosmetic_matches = summary.cosmetic
    batch.real_disagreements = len(summary.disagreements)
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
        gaps_opened=report.gaps_opened,
        gaps_closed=report.gaps_closed,
        cosmetic_matches=batch.cosmetic_matches,
        real_disagreements=batch.real_disagreements,
        disagreements=list(summary.disagreements),
        categorized=categorized,
        transfers_matched=transfers_matched,
        unmatched_card_payment_count=len(await unmatched_card_payments(session)),
    )
