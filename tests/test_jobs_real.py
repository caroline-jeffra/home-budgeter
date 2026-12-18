"""Queue tests that need real commits and a second connection."""

import pytest
from sqlalchemy import text

from app.db import engine
from app.jobs import claim_job, enqueue_import
from tests.real_commits import RealDb

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_a_second_connection_never_claims_a_job_the_first_has_claimed(
    real: RealDb,
) -> None:
    first_account = await real.account()
    second_account = await real.account()
    async with real.session() as setup:
        first_job = await enqueue_import(setup, first_account, "a.csv", b"first")
        second_job = await enqueue_import(setup, second_account, "b.csv", b"second")
        await setup.commit()
    assert first_job is not None
    assert second_job is not None

    holder = real.session()
    other = real.session()
    held = await claim_job(holder)  # claimed, not committed: the row stays locked
    assert held is not None
    assert held.id == first_job.id

    taken = await claim_job(other)  # the next eligible job, never the locked one
    assert taken is not None
    assert taken.id == second_job.id
    await other.commit()

    third = real.session()
    assert await claim_job(third) is None  # nothing else is eligible

    await holder.rollback()
    again = await claim_job(third)
    assert again is not None
    assert again.id == first_job.id


async def test_a_committed_enqueue_sends_a_notification(real: RealDb) -> None:
    account = await real.account()
    async with engine.connect() as listener:
        await listener.execution_options(isolation_level="AUTOCOMMIT")
        await listener.execute(text("LISTEN import_jobs"))
        try:
            async with real.session() as writer:
                job = await enqueue_import(writer, account, "a.csv", b"bytes")
                await writer.commit()
            assert job is not None

            driver = (await listener.get_raw_connection()).driver_connection
            assert driver is not None
            notices = [n async for n in driver.notifies(timeout=2, stop_after=1)]
        finally:
            await listener.execute(text("UNLISTEN *"))

    assert [n.payload for n in notices] == [str(job.id)]
