"""Tests for uploading a statement PDF through the imports endpoint and the job runner."""

import io

from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.exc import DataError
from sqlalchemy.ext.asyncio import AsyncSession

from app.jobs import enqueue_import
from app.models import BankName, ImportBatch, ImportJob, ImportJobStatus, Statement
from app.runner import RunOutcome, run_next
from tests.error_helpers import error_of
from tests.factories import make_account
from tests.import_helpers import AUTH, csv_upload, upload_and_run
from tests.statement_helpers import model_of, pdf_for
from tests.test_ingest import TWO_ROWS
from tests.test_runner import raising, run_upload


def pdf_upload(pdf: bytes, name: str = "statement.pdf") -> dict[str, tuple[str, io.BytesIO, str]]:
    """A multipart payload holding the PDF."""
    return {"file": (name, io.BytesIO(pdf), "application/pdf")}


async def test_a_statement_pdf_is_queued_run_and_read_back_with_its_batch(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name=BankName.ICS)
    account_id = account.id
    model = model_of(5)
    files = pdf_upload(pdf_for(model))

    queued = await client.post(f"/accounts/{account_id}/imports", files=files, headers=AUTH)
    assert queued.status_code == 202
    job_id = queued.json()["id"]
    assert await run_next(session, job_id) is RunOutcome.SUCCEEDED
    read = await client.get(f"/import-jobs/{job_id}", headers=AUTH)

    body = read.json()
    assert body["status"] == "succeeded"
    assert body["result"]["volgnummer"] == 5
    assert body["result"]["batch_id"] == body["batch_id"]
    assert (body["result"]["already_imported"], body["result"]["gaps_opened"]) == (False, None)
    batch = await session.get_one(ImportBatch, body["batch_id"])
    assert (batch.account_id, batch.bank_profile) == (account_id, BankName.ICS)
    stored = await session.scalar(select(Statement).where(Statement.account_id == account_id))
    assert stored is not None and stored.import_batch_id == batch.id


async def test_the_same_statement_uploaded_again_is_answered_200_from_the_stored_batch(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name=BankName.ICS)
    pdf = pdf_for(model_of(5))
    first = await upload_and_run(client, session, account.id, pdf_upload(pdf))

    again = await client.post(
        f"/accounts/{account.id}/imports", files=pdf_upload(pdf), headers=AUTH
    )

    assert again.status_code == 200
    assert (again.json()["batch_id"], again.json()["already_imported"]) == (
        first.json()["batch_id"],
        True,
    )
    assert again.json()["volgnummer"] == 5


async def test_a_statement_that_fails_a_parser_check_is_a_422_in_the_jobs_error(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name=BankName.ICS)

    response = await upload_and_run(
        client, session, account.id, pdf_upload(b"%PDF-1.4 not really a pdf")
    )

    assert response.status_code == 422
    assert error_of(response).code == "statement_format"
    assert error_of(response).message == "The statement failed a check: unreadable"


async def test_a_chain_break_is_a_409_with_its_details_in_the_jobs_error(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name=BankName.ICS)
    before = model_of(4)
    first = await upload_and_run(client, session, account.id, pdf_upload(pdf_for(before)))
    assert first.status_code == 200
    await session.commit()

    response = await upload_and_run(
        client,
        session,
        account.id,
        pdf_upload(pdf_for(model_of(5, before.new_balance_cents + 1))),
    )

    assert (response.status_code, error_of(response).code) == (409, "statement_chain")
    assert response.json()["error"]["details"] == {
        "neighbour_volgnummer": 4,
        "neighbour_statement_date": "2026-04-15",
        "expected_balance_cents": before.new_balance_cents,
        "actual_balance_cents": before.new_balance_cents + 1,
    }


async def test_a_csv_still_imports_through_the_default_importer(
    client: AsyncClient, session: AsyncSession
) -> None:
    account = await make_account(session, bank_name=BankName.ABN_AMRO)

    response = await upload_and_run(client, session, account.id, csv_upload(TWO_ROWS))

    assert (response.status_code, response.json()["inserted"]) == (200, 2)
    assert response.json()["volgnummer"] is None


async def test_the_runner_defaults_to_the_upload_dispatcher(session: AsyncSession) -> None:
    abn = await make_account(session, bank_name=BankName.ABN_AMRO)
    ics = await make_account(session, bank_name=BankName.ICS)

    for account, raw, name in (
        (abn, "\r\n".join(TWO_ROWS).encode(), "export.csv"),
        (ics, pdf_for(model_of(5)), "statement.pdf"),
    ):
        job = await enqueue_import(session, account.id, name, raw)
        assert job is not None
        outcome = await run_next(session, job.id)
        await session.refresh(job)
        assert (outcome, job.status) == (RunOutcome.SUCCEEDED, ImportJobStatus.SUCCEEDED)
    count = await session.scalar(select(func.count()).select_from(ImportJob))
    assert count == 2


async def test_a_value_the_database_refuses_is_statement_format_for_an_ics_account_only(
    session: AsyncSession,
) -> None:
    refused = DataError("INSERT INTO transactions", {}, Exception("text fields cannot contain NUL"))
    codes = {}
    for bank in (BankName.ICS, BankName.ABN_AMRO):
        account = await make_account(session, bank_name=bank)
        outcome, job = await run_upload(
            session, account.id, b"%PDF-", importer=raising(refused), filename="f"
        )
        assert outcome is RunOutcome.FAILED
        assert job.error is not None
        codes[bank] = job.error["code"]

    assert codes == {BankName.ICS: "statement_format", BankName.ABN_AMRO: "csv_format"}
