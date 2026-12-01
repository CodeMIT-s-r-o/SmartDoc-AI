"""The analysis queue (summaries, comparisons): the ingestion queue's leases and fencing.

A row of `analyses` is the job and its result. A worker owns it only while its lease token matches,
and every later write checks the token. Lock order: documents before analyses, as a document delete
takes them (it cascades).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

DOCUMENT_UNAVAILABLE = "DOCUMENT_UNAVAILABLE"
RESERVATION_EXPIRED = "RESERVATION_EXPIRED"


class AnalysisLost(Exception):
    """The lease expired and another worker owns the job, or the row is gone; drop all results."""


class DocumentsUnavailable(Exception):
    """A document left 'ready' (it is being deleted) while it was being analyzed."""


@dataclass(frozen=True)
class AnalysisJob:
    """`analysis_id` is also the ledger's request id and the budget reservation's id."""

    analysis_id: UUID
    tenant_id: UUID
    kind: str
    # One document for a summary; old and new for a comparison.
    document_ids: tuple[UUID, ...]
    input_hash: str
    attempts: int
    max_attempts: int
    lease_token: UUID


CLAIM = """
WITH next AS (
    SELECT id FROM analyses
     WHERE kind = ANY(%(kinds)s)
       AND ((status = 'queued' AND run_after <= now())
        OR (status = 'running' AND locked_at < now() - make_interval(secs => %(lease_seconds)s)))
     ORDER BY run_after
     FOR UPDATE SKIP LOCKED
     LIMIT 1
)
UPDATE analyses AS a
   SET status = 'running', attempts = a.attempts + 1, locked_at = now(),
       locked_by = %(worker)s, lease_token = gen_random_uuid()
  FROM next
 WHERE a.id = next.id
RETURNING a.id, a.tenant_id, a.kind, a.document_id, a.other_document_id, a.input_hash,
          a.attempts, a.max_attempts, a.lease_token
"""

# Every document must be the analysis's own tenant's and ready.
READY = """
SELECT count(*) FROM documents
 WHERE id = ANY(%(docs)s) AND tenant_id = %(tenant)s AND status = 'ready'
"""

RESERVED = """
SELECT 1 FROM budget_reservations
 WHERE request_id = %s AND tenant_id = %s AND released_at IS NULL AND expires_at > now()
"""


async def claim(
    pool: AsyncConnectionPool, worker: str, lease_seconds: int, kinds: Sequence[str]
) -> AnalysisJob | None:
    async with pool.connection() as conn, conn.transaction():
        cur = await conn.execute(
            CLAIM, {"worker": worker, "lease_seconds": lease_seconds, "kinds": list(kinds)}
        )
        row = await cur.fetchone()
    if row is None:
        return None
    analysis_id, tenant, kind, document, other, input_hash, attempts, max_attempts, lease = row
    docs = (document,) if other is None else (document, other)
    return AnalysisJob(analysis_id, tenant, kind, docs, input_hash, attempts, max_attempts, lease)


async def blocked(pool: AsyncConnectionPool, job: AnalysisJob) -> str | None:
    """Why a claimed job must not spend anything, or None.

    The reservation bounds what the job may cost, so a job that outlived it is not started.
    """
    async with pool.connection() as conn:
        cur = await conn.execute(READY, {"docs": list(job.document_ids), "tenant": job.tenant_id})
        ready = await cur.fetchone()
        if ready is None or ready[0] != len(job.document_ids):
            return DOCUMENT_UNAVAILABLE
        cur = await conn.execute(RESERVED, (job.analysis_id, job.tenant_id))
        return None if await cur.fetchone() else RESERVATION_EXPIRED


async def _fenced(
    conn: AsyncConnection, job: AnalysisJob, sql: str, params: dict[str, object]
) -> None:
    cur = await conn.execute(sql, {**params, "id": job.analysis_id, "lease": job.lease_token})
    if cur.rowcount == 0:
        raise AnalysisLost(f"lease lost for analysis {job.analysis_id}")


async def renew(pool: AsyncConnectionPool, job: AnalysisJob) -> None:
    """Handlers call this between model calls; a lost lease stops them before the next one."""
    async with pool.connection() as conn:
        await _fenced(
            conn,
            job,
            "UPDATE analyses SET locked_at = now() WHERE id = %(id)s AND lease_token = %(lease)s",
            {},
        )


async def retry_later(
    pool: AsyncConnectionPool, job: AnalysisJob, code: str, message: str, delay_seconds: int
) -> None:
    async with pool.connection() as conn:
        await _fenced(
            conn,
            job,
            """UPDATE analyses
                  SET status = 'queued', run_after = now() + make_interval(secs => %(delay)s),
                      locked_at = NULL, locked_by = NULL, lease_token = NULL,
                      error_code = %(code)s, last_error = %(message)s
                WHERE id = %(id)s AND lease_token = %(lease)s""",
            {"delay": delay_seconds, "code": code, "message": message[:1000]},
        )


# What every attempt cost, from the ledger.
_COST = "(SELECT coalesce(sum(cost_usd), 0) FROM llm_calls WHERE request_id = %(id)s)"


async def fail(pool: AsyncConnectionPool, job: AnalysisJob, code: str, message: str) -> None:
    async with pool.connection() as conn:
        await _fenced(
            conn,
            job,
            f"""UPDATE analyses
                  SET status = 'failed', locked_at = NULL, lease_token = NULL,
                      error_code = %(code)s, last_error = %(message)s, finished_at = now(),
                      cost_usd = {_COST}
                WHERE id = %(id)s AND lease_token = %(lease)s""",
            {"code": code, "message": message[:1000]},
        )


async def finalize(pool: AsyncConnectionPool, job: AnalysisJob, result: dict[str, Any]) -> Decimal:
    """Stores the result only while every document is still ready. Returns the total cost."""
    async with pool.connection() as conn, conn.transaction():
        # Row locks: a concurrent delete waits, then cascades to the stored result.
        cur = await conn.execute(
            "SELECT id FROM documents WHERE id = ANY(%s) AND tenant_id = %s AND status = 'ready'"
            " ORDER BY id FOR SHARE",
            (list(job.document_ids), job.tenant_id),
        )
        if len(await cur.fetchall()) != len(job.document_ids):
            raise DocumentsUnavailable(f"documents of analysis {job.analysis_id} are not ready")
        await _fenced(
            conn,
            job,
            f"""UPDATE analyses
                  SET status = 'succeeded', result = %(result)s, locked_at = NULL,
                      lease_token = NULL, error_code = NULL, last_error = NULL,
                      finished_at = now(), cost_usd = {_COST}
                WHERE id = %(id)s AND lease_token = %(lease)s""",
            {"result": Jsonb(result)},
        )
        cur = await conn.execute("SELECT cost_usd FROM analyses WHERE id = %s", (job.analysis_id,))
        row = await cur.fetchone()
    assert row is not None
    cost: Decimal = row[0]
    return cost


async def exists(pool: AsyncConnectionPool, job: AnalysisJob) -> bool:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT 1 FROM analyses WHERE id = %s", (job.analysis_id,))
        return await cur.fetchone() is not None
