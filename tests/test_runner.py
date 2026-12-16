"""Tests for running one claimed import job and recording its outcome."""

import hashlib
import logging
from functools import partial
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DataError, IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import INTERNAL_MESSAGE
from app.importer import ImportRejected, import_csv
from app.ingest import UnsupportedProfile
from app.jobs import enqueue_import
from app.models import BankName, ImportBatch, ImportJob, ImportJobStatus, Transaction
from app.runner import RunOutcome, run_next
from app.void import void_batch
from tests.factories import make_account
from tests.test_continuity import NEXT_LINE, RESTATED_TRTP_LINE
from tests.test_ingest import BEA_LINE, HEADER, TRTP_LINE, TWO_ROWS

QUEUED = ImportJobStatus.QUEUED
FAILED = ImportJobStatus.FAILED
SUCCEEDED = ImportJobStatus.SUCCEEDED


def csv_bytes(lines: list[str]) -> bytes:
    """The bytes of a CSV export made of these lines."""
    return "\r\n".join(lines).encode("utf-8")


async def run_upload(
    session: AsyncSession,
    account_id: int,
    raw: bytes,
    *,
    importer: Any = import_csv,
    filename: str = "export.csv",
) -> tuple[RunOutcome | None, ImportJob]:
    """Queues a file, runs that job once, and returns the outcome with the job read back."""
    job = await enqueue_import(session, account_id, filename, raw)
    assert job is not None
    outcome = await run_next(session, job.id, importer=importer)
    await session.refresh(job)
    return outcome, job


async def make_due(session: AsyncSession, job: ImportJob) -> None:
    """Backdates the job's due time, so a retry can run now."""
    await session.execute(
        text("UPDATE import_jobs SET run_after = clock_timestamp() - interval '1 second'")
    )
    await session.refresh(job)


async def stored(session: AsyncSession, account_id: int) -> tuple[int, int]:
    """How many transactions and batches the account holds."""
    transactions = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.account_id == account_id)
    )
    batches = await session.scalar(
        select(func.count()).select_from(ImportBatch).where(ImportBatch.account_id == account_id)
    )
    assert transactions is not None
    assert batches is not None
    return transactions, batches


class FakeDriverError(Exception):
    """Stands in for a driver error that carries a SQLSTATE."""

    def __init__(self, sqlstate: str) -> None:
        """Keeps the SQLSTATE the way psycopg errors expose it."""
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def raising(exc: Exception) -> Any:
    """A rows importer that fails with the given exception."""

    async def importer(*args: object, **kwargs: object) -> None:
        raise exc

    return importer


async def test_a_valid_file_succeeds_with_the_endpoints_body(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    raw = csv_bytes(TWO_ROWS)

    outcome, job = await run_upload(session, account_id, raw)

    assert outcome is RunOutcome.SUCCEEDED
    assert job.status is SUCCEEDED
    assert job.result == {
        "account_id": account_id,
        "rows_read": 2,
        "inserted": 2,
        "skipped": 0,
        "batch_id": ANY,
        "already_imported": False,
        "gaps_opened": [
            {
                "transaction_id": ANY,
                "booked_on": "2026-08-08",
                "import_batch_id": ANY,
                "expected_before_cents": 19060,
                "actual_before_cents": 8604,
            }
        ],
        "gaps_closed": [],
        "cosmetic_matches": 0,
        "real_disagreements": 0,
        "disagreements": [],
        "categorized": 0,
        "volgnummer": None,
        "transfers_matched": 0,
        "unmatched_card_payment_count": 0,
    }
    assert job.import_batch_id == job.result["batch_id"]
    assert job.error is None
    assert (job.attempts, job.failures) == (1, 0)
    assert job.finished_at is not None
    assert await stored(session, account_id) == (2, 1)
    # The bytes live on the batch only.
    job_bytes = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    batch_bytes = await session.scalar(
        select(ImportBatch.raw_bytes).where(ImportBatch.id == job.import_batch_id)
    )
    assert (job_bytes, batch_bytes) == (None, raw)


async def test_a_missing_account_is_a_404_rejection(session: AsyncSession) -> None:
    with pytest.raises(ImportRejected) as caught:
        await import_csv(session, 999_999, csv_bytes(TWO_ROWS), "export.csv")

    assert (caught.value.status, caught.value.detail) == (404, "No account with id 999999")
    assert not caught.value.transient


async def test_a_bank_without_a_csv_profile_fails_with_422(session: AsyncSession) -> None:
    account = await make_account(session, bank_name=BankName.ICS)
    account_id = account.id

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS))

    assert outcome is RunOutcome.FAILED
    assert job.status is FAILED
    assert job.error == {
        "status": 422,
        "code": "csv_unsupported_account",
        "message": "ics accounts have no CSV import; they import from statements",
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_bytes_that_decode_in_neither_encoding_fail_with_422(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id

    outcome, job = await run_upload(session, account_id, csv_bytes([HEADER, BEA_LINE]) + b"\x81")

    assert outcome is RunOutcome.FAILED
    assert job.error == {
        "status": 422,
        "code": "csv_encoding",
        "message": "File is neither UTF-8 nor cp1252",
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_a_file_already_stored_succeeds_with_the_already_imported_result(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    raw = csv_bytes(TWO_ROWS)
    _, first = await run_upload(session, account_id, raw)

    outcome, second = await run_upload(session, account_id, raw)

    assert outcome is RunOutcome.SUCCEEDED
    assert second.id != first.id
    assert second.import_batch_id == first.import_batch_id
    assert second.result is not None
    assert second.result["already_imported"] is True
    assert second.result["batch_id"] == first.import_batch_id
    assert (second.result["inserted"], second.result["gaps_opened"]) == (2, None)
    assert await stored(session, account_id) == (2, 1)


async def test_a_file_stored_as_a_voided_batch_fails_with_409(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    raw = csv_bytes(TWO_ROWS)
    _, first = await run_upload(session, account_id, raw)
    batch_id = first.import_batch_id
    assert batch_id is not None
    await void_batch(session, batch_id, "bank restated 08-08")

    outcome, second = await run_upload(session, account_id, raw)

    assert outcome is RunOutcome.FAILED
    assert second.error == {
        "status": 409,
        "code": "file_voided",
        "details": None,
        "message": (
            f"this file was imported as batch {batch_id} and voided: "
            "bank restated 08-08; upload a fresh export"
        ),
    }
    assert await stored(session, account_id) == (0, 1)


async def test_a_bank_that_exports_no_running_balance_fails_with_422(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    importer = partial(
        import_csv,
        rows_importer=raising(UnsupportedProfile("X exports no running balance; not built.")),
    )

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.FAILED
    assert job.error == {
        "status": 422,
        "code": "csv_unsupported_account",
        "message": "X exports no running balance; not built.",
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_a_shifted_row_stores_a_job_error_without_its_iban_or_description(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    shifted = (
        "12345678,EUR,20260807,20260807,197.15,190.60,"
        "SEPA Overboeking IBAN NL12ABNA1234567890 NAME Jansen,-6.55,PAS410"
    )

    outcome, job = await run_upload(session, account.id, csv_bytes([HEADER, shifted]))

    assert outcome is RunOutcome.FAILED
    assert job.error is not None
    assert job.error["status"] == 422
    assert job.error["message"].startswith("line 2, amount: ")
    for secret in ("NL12ABNA", "Jansen", "Overboeking"):
        assert secret not in job.error["message"]


async def test_a_row_that_does_not_parse_fails_with_422(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    broken = BEA_LINE.replace("190.60", "190.61")

    outcome, job = await run_upload(session, account_id, csv_bytes([HEADER, broken]))

    assert outcome is RunOutcome.FAILED
    assert job.error is not None
    assert job.error["status"] == 422
    assert job.error["code"] == "csv_format"
    assert "line 2" in job.error["message"]
    assert await stored(session, account_id) == (0, 0)


async def test_a_file_without_transactions_fails_with_422(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id

    outcome, job = await run_upload(session, account_id, csv_bytes([HEADER]))

    assert outcome is RunOutcome.FAILED
    assert job.error == {
        "status": 422,
        "code": "csv_empty",
        "message": "File has no transactions",
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_a_balance_conflict_fails_with_409_and_the_conflict_list(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    await run_upload(session, account_id, csv_bytes([HEADER, TRTP_LINE, NEXT_LINE]), filename="a")

    outcome, job = await run_upload(
        session, account_id, csv_bytes([HEADER, RESTATED_TRTP_LINE]), filename="b"
    )

    assert outcome is RunOutcome.FAILED
    assert job.status is FAILED
    assert job.error == {
        "status": 409,
        "code": "balance_conflict",
        "message": (
            "The file disagrees with stored rows where they overlap. "
            "Nothing was imported; void the stored batch to replace it."
        ),
        "details": {
            "conflicts": [
                {
                    "booked_on": "2026-08-08",
                    "expected_before_cents": 23604,
                    "actual_before_cents": 8604,
                }
            ],
        },
    }
    assert await stored(session, account_id) == (2, 1)


@pytest.mark.parametrize("sqlstate", ["55P03", "40P01"])
async def test_a_lock_timeout_or_deadlock_is_retried_with_a_409(
    session: AsyncSession, sqlstate: str
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    error = OperationalError("SELECT", {}, FakeDriverError(sqlstate))
    importer = partial(import_csv, rows_importer=raising(error))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.RETRIED
    assert (job.status, job.failures) == (QUEUED, 1)
    assert job.error == {
        "status": 409,
        "code": "locked",
        "message": "Another request is changing this data; retry in a moment.",
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_a_statement_timeout_is_retried_with_a_500(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    error = OperationalError("SELECT", {}, FakeDriverError("57014"))
    importer = partial(import_csv, rows_importer=raising(error))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.RETRIED
    assert (job.status, job.failures) == (QUEUED, 1)
    assert job.error is not None
    assert job.error["status"] == 500


async def test_a_row_collision_is_retried_with_a_409(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    collision = IntegrityError("INSERT", {}, FakeDriverError("23505"))
    importer = partial(import_csv, rows_importer=raising(collision))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.RETRIED
    assert (job.status, job.failures) == (QUEUED, 1)
    assert job.error == {
        "status": 409,
        "code": "import_changed",
        "details": None,
        "message": (
            "A row in this file collided with a transaction written during the "
            "import. Nothing was imported; retry the upload."
        ),
    }
    assert await stored(session, account_id) == (0, 0)


async def test_an_unexpected_exception_is_retried_and_fails_with_500_on_the_third(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    importer = partial(import_csv, rows_importer=raising(RuntimeError("boom")))
    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)
    assert outcome is RunOutcome.RETRIED
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }

    await make_due(session, job)
    assert await run_next(session, job.id, importer=importer) is RunOutcome.RETRIED
    await make_due(session, job)
    assert await run_next(session, job.id, importer=importer) is RunOutcome.FAILED

    await session.refresh(job)
    assert (job.status, job.failures, job.attempts) == (FAILED, 3, 3)
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)
    raw = await session.scalar(select(ImportJob.raw_bytes).where(ImportJob.id == job.id))
    assert raw is None


ROW_VALUES = {"description": "ALBERT HEIJN 1234 AMSTERDAM", "amount_cents": -4599}


async def test_a_value_the_database_cannot_store_fails_with_422_and_is_not_retried(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    refused = DataError(
        "INSERT INTO transactions", ROW_VALUES, Exception("text fields cannot contain NUL")
    )
    importer = partial(import_csv, rows_importer=raising(refused))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.FAILED
    assert (job.status, job.failures) == (FAILED, 0)
    assert job.error == {
        "status": 422,
        "code": "csv_format",
        "message": "The file holds a value the database cannot store",
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_an_unexpected_database_error_stores_no_statement_or_row_values(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    broken = ProgrammingError(
        "INSERT INTO transactions", ROW_VALUES, Exception("column does not exist")
    )
    importer = partial(import_csv, rows_importer=raising(broken))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.RETRIED
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }


async def test_a_retried_job_then_imports_once_the_cause_is_gone(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    failing = partial(import_csv, rows_importer=raising(RuntimeError("boom")))
    _, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=failing)
    await make_due(session, job)

    outcome = await run_next(session, job.id)

    assert outcome is RunOutcome.SUCCEEDED
    await session.refresh(job)
    assert (job.status, job.failures, job.attempts) == (SUCCEEDED, 1, 2)
    assert job.error is None
    assert await stored(session, account_id) == (2, 1)


async def test_running_a_job_that_is_not_claimable_does_nothing(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    job = await enqueue_import(session, account_id, "a.csv", b"bytes")
    assert job is not None
    await session.execute(
        text("UPDATE import_jobs SET run_after = clock_timestamp() + interval '1 hour'")
    )

    assert await run_next(session, job.id) is None


async def test_the_stored_raw_bytes_hash_matches_the_batch(session: AsyncSession) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    raw = csv_bytes(TWO_ROWS)

    _, job = await run_upload(session, account_id, raw)

    batch = await session.get_one(ImportBatch, job.import_batch_id)
    assert batch.file_sha256 == hashlib.sha256(raw).hexdigest()


async def test_a_stray_value_error_takes_the_retry_path_and_is_stored_as_internal(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    importer = partial(import_csv, rows_importer=raising(ValueError("secret ALBERT HEIJN 1234")))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.RETRIED
    assert (job.status, job.failures) == (QUEUED, 1)
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


@pytest.mark.parametrize("sqlstate", ["23514", "23503", None])
async def test_an_integrity_error_other_than_a_collision_fails_for_good_with_a_500(
    session: AsyncSession, sqlstate: str | None
) -> None:
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    orig = Exception("check") if sqlstate is None else FakeDriverError(sqlstate)
    importer = partial(import_csv, rows_importer=raising(IntegrityError("INSERT", {}, orig)))

    outcome, job = await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert outcome is RunOutcome.FAILED
    assert (job.status, job.failures) == (FAILED, 0)
    assert job.error == {
        "status": 500,
        "code": "internal",
        "message": INTERNAL_MESSAGE,
        "details": None,
    }
    assert await stored(session, account_id) == (0, 0)


async def test_a_value_a_statement_cannot_store_fails_with_statement_format(
    session: AsyncSession,
) -> None:
    account = await make_account(session, bank_name="ics")
    account_id = account.id

    async def refuse(*args: object) -> None:
        raise DataError("INSERT INTO transactions", ROW_VALUES, Exception("NUL"))

    outcome, job = await run_upload(
        session, account_id, b"%PDF-1.7 statement", importer=refuse, filename="statement.pdf"
    )

    assert outcome is RunOutcome.FAILED
    assert job.error is not None
    assert (job.error["status"], job.error["code"]) == (422, "statement_format")


@pytest.mark.parametrize(
    ("error", "sqlstate"),
    [
        (DataError, "22021"),
        (ProgrammingError, "42703"),
    ],
)
async def test_a_database_error_is_logged_without_the_files_values(
    session: AsyncSession,
    caplog: pytest.LogCaptureFixture,
    error: type[Exception],
    sqlstate: str,
) -> None:
    logging.getLogger("app.runner").disabled = False
    account = await make_account(session, bank_name="abn_amro")
    account_id = account.id
    orig = SimpleNamespace(sqlstate=sqlstate, args=("ALBERT HEIJN 1234",))
    broken = error("INSERT INTO transactions", ROW_VALUES, cast(BaseException, orig))
    importer = partial(import_csv, rows_importer=raising(broken))

    with caplog.at_level(logging.DEBUG, logger="app.runner"):
        await run_upload(session, account_id, csv_bytes(TWO_ROWS), importer=importer)

    assert sqlstate in caplog.text
    assert error.__name__ in caplog.text
    assert "HEIJN" not in caplog.text
    assert "4599" not in caplog.text
    assert not any(record.exc_info for record in caplog.records)
