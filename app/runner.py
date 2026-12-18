"""Runs one claimed import job: lock and fence it, import, and record the outcome."""

import enum
import logging
from collections.abc import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.exc import DataError, DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import LOCK_CONFLICT_DETAIL, RETRYABLE_LOCK_ERRORS
from app.errors import INTERNAL_MESSAGE, ErrorCode, log_unexpected
from app.importer import AccountBusy, ImportRejected
from app.jobs import (
    ClaimedJob,
    claim_job,
    fail_counted,
    fail_job,
    requeue_busy,
    succeed_job,
)
from app.models import Account, BankName, ImportJob, ImportJobStatus
from app.schemas import ImportResult
from app.statement_import import import_upload

STATEMENT_TIMEOUT = "57014"
STATEMENT_TIMEOUT_DETAIL = "The database cancelled a statement that ran too long."

logger = logging.getLogger(__name__)

Importer = Callable[[AsyncSession, int, bytes, str], Awaitable[ImportResult]]


class RunOutcome(enum.StrEnum):
    """What a run did to its job."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RETRIED = "retried"
    BUSY = "busy"
    LOST = "lost"


UNSTORABLE_VALUE_DETAIL = "The file holds a value the database cannot store"


def describe(exc: Exception) -> tuple[int, ErrorCode, str]:
    """The status, code and message stored for an unexpected exception.

    A lock error is a 409 `locked` and a statement timeout says so; anything else is
    `internal` with fixed text, as the synchronous 500 is. The exception is logged, never
    stored: its text, and a database error's bound parameters, can hold rows of the file."""
    if isinstance(exc, DBAPIError):
        sqlstate = getattr(exc.orig, "sqlstate", None)
        if sqlstate in RETRYABLE_LOCK_ERRORS:
            return 409, ErrorCode.LOCKED, LOCK_CONFLICT_DETAIL
        if sqlstate == STATEMENT_TIMEOUT:
            return 500, ErrorCode.INTERNAL, STATEMENT_TIMEOUT_DETAIL
    log_unexpected(logger, "import job failed unexpectedly", exc)
    return 500, ErrorCode.INTERNAL, INTERNAL_MESSAGE


async def run_claimed(
    session: AsyncSession, claimed: ClaimedJob, *, importer: Importer = import_upload
) -> RunOutcome:
    """Imports a claimed job's file and records the outcome; the session is left idle.

    The import transaction starts by locking the job row and checking it is still running
    at the claimed attempt, and holds that lock to the end. On success the import and the
    job's `succeeded` mark commit together. A failure is written in a fresh transaction
    after the import has been rolled back, fenced the same way."""
    row = (
        await session.execute(
            select(ImportJob.account_id, ImportJob.filename, ImportJob.raw_bytes)
            .where(
                ImportJob.id == claimed.id,
                ImportJob.status == ImportJobStatus.RUNNING,
                ImportJob.attempts == claimed.attempt,
            )
            .with_for_update()
        )
    ).first()
    if row is None or row.raw_bytes is None:
        await session.rollback()
        return RunOutcome.LOST

    bank: BankName | None = None
    try:
        # Read before the import, inside this `try`, so the failure path below needs no query.
        bank = await session.scalar(select(Account.bank_name).where(Account.id == row.account_id))
        result = await importer(session, row.account_id, row.raw_bytes, row.filename)
        if not await succeed_job(session, claimed, result):
            await session.rollback()
            return RunOutcome.LOST
        await session.commit()
        return RunOutcome.SUCCEEDED
    except AccountBusy:
        await session.rollback()
        outcome = RunOutcome.BUSY if await requeue_busy(session, claimed) else RunOutcome.LOST
    except ImportRejected as exc:
        await session.rollback()
        status = int(exc.status)
        if exc.transient:
            retried = await fail_counted(
                session, claimed, status, exc.code, exc.detail, exc.details
            )
            outcome = _after_counted(retried)
        else:
            failed = await fail_job(session, claimed, status, exc.code, exc.detail, exc.details)
            outcome = RunOutcome.FAILED if failed else RunOutcome.LOST
    except DataError as exc:
        # The database refused a value in the file itself; another attempt cannot help.
        await session.rollback()
        log_unexpected(logger, "import job hit a value the database refused", exc)
        code = ErrorCode.STATEMENT_FORMAT if bank == BankName.ICS else ErrorCode.CSV_FORMAT
        failed = await fail_job(session, claimed, 422, code, UNSTORABLE_VALUE_DETAIL)
        outcome = RunOutcome.FAILED if failed else RunOutcome.LOST
    except Exception as exc:
        await session.rollback()
        status, code, message = describe(exc)
        outcome = _after_counted(await fail_counted(session, claimed, status, code, message))
    await session.commit()
    return outcome


def _after_counted(status: ImportJobStatus | None) -> RunOutcome:
    """What a counted failure did: requeued the job, failed it for good, or found it lost."""
    if status is None:
        return RunOutcome.LOST
    return RunOutcome.FAILED if status is ImportJobStatus.FAILED else RunOutcome.RETRIED


async def run_next(
    session: AsyncSession, only: int | None = None, *, importer: Importer = import_upload
) -> RunOutcome | None:
    """Claims the next claimable job (or only job `only`), commits the claim and runs it.

    Returns None when nothing was claimable. The claim is committed before the import
    starts, so a poller sees `running`."""
    claimed = await claim_job(session, only)
    await session.commit()
    if claimed is None:
        return None
    return await run_claimed(session, claimed, importer=importer)
