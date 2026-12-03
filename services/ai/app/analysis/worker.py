"""Runs analyses next to ingestion, in the same worker process but in its own loop, so a long
summary never holds up an upload.

A feature adds its handler to HANDLERS. With no handlers the loop is not started and nothing polls.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
from openai import AsyncOpenAI
from psycopg_pool import AsyncConnectionPool

from app.analysis import jobs
from app.ingest.errors import ATTEMPTS_EXHAUSTED

log = logging.getLogger("analysis")

POLL_INTERVAL_S = 2.0
RETRY_BASE_SECONDS = 30
ANALYSIS_FAILED = "ANALYSIS_FAILED"


@dataclass(frozen=True)
class AnalysisDeps:
    pool: AsyncConnectionPool
    http: httpx.AsyncClient
    openai: AsyncOpenAI
    api_url: str
    internal_token: str


class AnalysisError(Exception):
    """A failure with a code the UI understands; retrying cannot help."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# Returns the result to store. Ledger rows must carry the analysis id as their request id.
Handler = Callable[[AnalysisDeps, jobs.AnalysisJob], Awaitable[dict[str, Any]]]

HANDLERS: dict[str, Handler] = {}


async def release_reservation(deps: AnalysisDeps, analysis_id: UUID) -> None:
    """Never fails the job: the API's sweeper frees a reservation nobody released."""
    try:
        res = await deps.http.post(
            f"{deps.api_url}/internal/reservations/{analysis_id}/release",
            headers={"X-Internal-Token": deps.internal_token},
            timeout=10,
        )
        res.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("analysis %s: reservation not released (%s)", analysis_id, type(exc).__name__)


async def _run(deps: AnalysisDeps, job: jobs.AnalysisJob, handler: Handler) -> bool:
    """True when the job has ended (succeeded or failed), False when it will run again."""
    if job.attempts > job.max_attempts:
        # Earlier attempts died without recording a result (OOM kill, crash): a poison pill.
        await jobs.fail(
            deps.pool, job, ATTEMPTS_EXHAUSTED, f"Gave up after {job.max_attempts} attempts"
        )
        return True
    reason = await jobs.blocked(deps.pool, job)
    if reason is not None:
        await jobs.fail(deps.pool, job, reason, "The analysis can no longer run")
        return True
    try:
        cost = await jobs.finalize(deps.pool, job, await handler(deps, job))
        log.info("analysis %s (%s) done, $%s", job.analysis_id, job.kind, cost)
        return True
    except jobs.AnalysisLost:
        raise
    except jobs.DocumentsUnavailable as exc:
        await jobs.fail(deps.pool, job, jobs.DOCUMENT_UNAVAILABLE, str(exc))
        return True
    except AnalysisError as exc:
        await jobs.fail(deps.pool, job, exc.code, exc.message)
        return True
    except Exception as exc:
        log.exception("analysis %s: unexpected error", job.analysis_id)
        message = f"{type(exc).__name__}: {exc}"
        if job.attempts >= job.max_attempts:
            await jobs.fail(deps.pool, job, ANALYSIS_FAILED, message)
            return True
        delay = RETRY_BASE_SECONDS * 2**job.attempts
        await jobs.retry_later(deps.pool, job, ANALYSIS_FAILED, message, delay)
        return False


async def handle(deps: AnalysisDeps, job: jobs.AnalysisJob, handler: Handler) -> None:
    log.info("analysis %s (%s) claimed, attempt %s", job.analysis_id, job.kind, job.attempts)
    try:
        ended = await _run(deps, job, handler)
    except jobs.AnalysisLost as exc:
        log.warning("dropping results: %s", exc)
        # Reclaimed by another worker: it still needs the reservation. Deleted: nobody does.
        ended = not await jobs.exists(deps.pool, job)
    if ended:
        await release_reservation(deps, job.analysis_id)


async def run_loop(
    deps: AnalysisDeps,
    worker_id: str,
    lease_seconds: int,
    stop: asyncio.Event,
    handlers: Mapping[str, Handler] = HANDLERS,
) -> None:
    """One job at a time until `stop`; a failing job or database never ends the loop."""
    while not stop.is_set():
        try:
            job = await jobs.claim(deps.pool, worker_id, lease_seconds, list(handlers))
            if job is not None:
                await handle(deps, job, handlers[job.kind])
                continue
        except Exception:
            # The database is away: a claimed job is reclaimed when its lease expires.
            log.warning("analysis loop error", exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL_S)
