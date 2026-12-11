"""Support for tests that need committed rows and separate connections.

One connection never contends with itself, so anything that depends on locks, on a second
connection or on a notification has to really commit. `RealDb` hands out sessions on
their own connections, remembers the accounts it created, and cleans up after the test."""

import asyncio
import contextlib
import subprocess
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.models import (
    Account,
    BankName,
    Category,
    ImportBatch,
    ImportJob,
    Transaction,
    TransactionSplit,
    TransferMatch,
)


class RealDb:
    """Sessions on their own connections, plus what the test must have cleaned up after it."""

    def __init__(self) -> None:
        """Starts with nothing to clean up."""
        self._sessions: list[AsyncSession] = []
        self._account_ids: list[int] = []
        self._category_ids: list[int] = []
        self._tasks: list[asyncio.Task[Any]] = []
        self._processes: list[subprocess.Popen[bytes]] = []

    def session(self) -> AsyncSession:
        """A new session on its own pooled connection, closed (and rolled back) at cleanup."""
        session = SessionLocal()
        self._sessions.append(session)
        return session

    async def account(self, **kwargs: Any) -> int:
        """Commits an account and returns its id; its rows are deleted at cleanup."""
        async with SessionLocal() as session:
            account = Account(
                **{
                    "name": f"Real account {len(self._account_ids)}",
                    "bank_name": BankName.ABN_AMRO,
                    **kwargs,
                }
            )
            session.add(account)
            await session.commit()
            self._account_ids.append(account.id)
            return account.id

    async def category(self, **kwargs: Any) -> int:
        """Commits a category and returns its id; it is deleted at cleanup."""
        async with SessionLocal() as session:
            category = Category(**{"name": f"Real category {len(self._category_ids)}", **kwargs})
            session.add(category)
            await session.commit()
            self._category_ids.append(category.id)
            return category.id

    def track_task(self, task: asyncio.Task[Any]) -> None:
        """Cancels the task at cleanup, even if the test failed."""
        self._tasks.append(task)

    def track_process(self, process: subprocess.Popen[bytes]) -> None:
        """Kills the process at cleanup, even if the test failed."""
        self._processes.append(process)

    async def cleanup(self) -> None:
        """Stops tasks and processes, closes sessions, then deletes every committed row.

        Jobs go first, then matches, splits, transactions, batches, accounts and categories."""
        for process in self._processes:
            if process.poll() is None:
                process.kill()
            process.wait()
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for session in self._sessions:
            # A session whose backend the test killed cannot roll back; drop its connection.
            try:
                await session.close()
            except Exception:
                await session.invalidate()
        async with SessionLocal() as session:
            ids = self._account_ids
            await session.execute(delete(ImportJob).where(ImportJob.account_id.in_(ids)))
            # Transactions are append-only, except for the one batch a void names.
            batch_ids = await session.scalars(
                select(ImportBatch.id).where(ImportBatch.account_id.in_(ids))
            )
            for batch_id in batch_ids.all():
                await session.execute(
                    select(func.set_config("app.void_batch_id", str(batch_id), True))
                )
                rows = select(Transaction.id).where(Transaction.import_batch_id == batch_id)
                await session.execute(
                    delete(TransferMatch).where(
                        TransferMatch.source_id.in_(rows) | TransferMatch.destination_id.in_(rows)
                    )
                )
                await session.execute(
                    delete(TransactionSplit).where(TransactionSplit.transaction_id.in_(rows))
                )
                await session.execute(
                    delete(Transaction).where(Transaction.import_batch_id == batch_id)
                )
            await session.execute(delete(ImportBatch).where(ImportBatch.account_id.in_(ids)))
            await session.execute(delete(Account).where(Account.id.in_(ids)))
            await session.execute(delete(Category).where(Category.id.in_(self._category_ids)))
            await session.commit()
