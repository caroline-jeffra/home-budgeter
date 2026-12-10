"""The background worker: `python -m app.worker` runs queued import jobs, one at a time.

It holds one dedicated connection that LISTENs for new jobs, separate from the engine's
pool and without its timeouts. Notifications are not stored, so the drain at start-up,
the drain after every reconnect and the timed wake-up are what guarantee delivery."""

import asyncio
import contextlib
import logging
import signal
from collections.abc import Awaitable, Callable

import psycopg
from psycopg.conninfo import make_conninfo
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import SessionLocal, engine
from app.jobs import CHANNEL, seconds_until_claimable
from app.runner import RunOutcome, run_next

logger = logging.getLogger("app.worker")

MAX_WAIT_SECONDS = 30.0
MIN_WAIT_SECONDS = 1.0
RETRY_INITIAL_SECONDS = 1.0
RETRY_CAP_SECONDS = 30.0
KEEPALIVES = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
}

RunNext = Callable[[AsyncSession], Awaitable[RunOutcome | None]]


def backoff(failures: int, initial: float, cap: float) -> float:
    """Seconds to wait after that many errors in a row: doubling from `initial`, up to `cap`.

    The exponent is bounded, so a long outage cannot overflow the arithmetic."""
    doublings = min(max(failures, 1) - 1, 32)
    return min(initial * float(2**doublings), cap)


def listen_dsn() -> str:
    """The configured database URL as a plain psycopg connection string, password included."""
    url = make_url(settings.database_url).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


class Worker:
    """Drains the queue, then waits for a notification, a due job or the timed wake-up."""

    def __init__(
        self,
        *,
        dsn: str | None = None,
        run_next_job: RunNext = run_next,
        max_wait: float = MAX_WAIT_SECONDS,
        retry_initial: float = RETRY_INITIAL_SECONDS,
        retry_cap: float = RETRY_CAP_SECONDS,
    ) -> None:
        """Keeps the settings; nothing is opened until `run`."""
        self._dsn = dsn or listen_dsn()
        self._run_next_job = run_next_job
        self._max_wait = max_wait
        self._retry_initial = retry_initial
        self._retry_cap = retry_cap
        self._listen: psycopg.AsyncConnection[tuple[object, ...]] | None = None
        self._stopped = asyncio.Event()
        self.idle = asyncio.Event()
        """Set while the worker waits for a wake-up, cleared while it works."""

    def stop(self) -> None:
        """Asks the loop to end once the job in hand is done; never cancels a job."""
        self._stopped.set()

    @property
    def stopping(self) -> bool:
        """Whether a stop was requested."""
        return self._stopped.is_set()

    async def run(self) -> None:
        """Loops until stopped. An error outside a job is logged and waited out, never fatal."""
        failures = 0
        try:
            while not self.stopping:
                try:
                    await self._ensure_listening()
                    await self.drain()
                    if self.stopping:
                        break
                    await self._wait(await self.wait_seconds())
                    if not self.stopping:
                        await self._ping()
                    failures = 0
                except Exception:
                    failures += 1
                    delay = backoff(failures, self._retry_initial, self._retry_cap)
                    logger.exception("worker error; trying again in %.1f s", delay)
                    await self._close_listen()
                    await self._sleep(delay)
        finally:
            await self._close_listen()

    async def drain(self) -> int:
        """Runs every claimable job, one per session; returns how many ran."""
        ran = 0
        while not self.stopping:
            async with SessionLocal() as session:
                outcome = await self._run_next_job(session)
            if outcome is None:
                break
            ran += 1
            logger.info("job ran: %s", outcome.value)
        return ran

    async def wait_seconds(self) -> float:
        """How long to wait: until a job is next claimable, within the cap and a minimum beat."""
        async with SessionLocal() as session:
            until = await seconds_until_claimable(session)
        if until is None:
            return self._max_wait
        return min(max(until, MIN_WAIT_SECONDS), self._max_wait)

    async def _ensure_listening(self) -> None:
        """Opens the listen connection and issues LISTEN, if it is not open."""
        if self._listen is not None and not self._listen.closed:
            return
        conninfo = make_conninfo(self._dsn, **KEEPALIVES)
        connection = await psycopg.AsyncConnection.connect(conninfo, autocommit=True)
        await connection.execute(f"LISTEN {CHANNEL}")
        self._listen = connection

    async def _wait(self, timeout: float) -> None:
        """Waits for a notification, the timeout or a stop, whichever comes first."""
        listen = self._listen
        assert listen is not None

        async def notified() -> None:
            async for _ in listen.notifies(timeout=timeout, stop_after=1):
                return

        waiter = asyncio.ensure_future(notified())
        stopper = asyncio.ensure_future(self._stopped.wait())
        self.idle.set()
        try:
            await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
            failure = waiter.exception() if waiter.done() and not waiter.cancelled() else None
        finally:
            self.idle.clear()
            for task in (waiter, stopper):
                task.cancel()
            await asyncio.gather(waiter, stopper, return_exceptions=True)
        if failure is not None:
            raise failure

    async def _ping(self) -> None:
        """Checks the listen connection is alive; a dead one raises."""
        assert self._listen is not None
        await self._listen.execute("SELECT 1")

    async def _close_listen(self) -> None:
        """Closes the listen connection, ignoring errors from one already dead."""
        connection, self._listen = self._listen, None
        if connection is not None:
            with contextlib.suppress(Exception):
                await connection.close()

    async def _sleep(self, seconds: float) -> None:
        """Sleeps, cut short by a stop."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopped.wait(), seconds)


async def main() -> None:
    """Runs one worker until SIGTERM or SIGINT, then closes the engine."""
    worker = Worker()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, worker.stop)
    logger.info("worker started")
    try:
        await worker.run()
    finally:
        await engine.dispose()
    logger.info("worker stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main())
