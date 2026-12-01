"""The analysis queue and its loop against a real, migrated Postgres (make test-db)."""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import httpx
import psycopg
import pytest
from openai import AsyncOpenAI
from psycopg_pool import AsyncConnectionPool

from app.analysis import jobs, worker
from app.config import Settings
from app.cost.ledger import record_llm_call
from app.db import create_pool

DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = [
    pytest.mark.skipif(not DATABASE_URL, reason="TEST_DATABASE_URL is not set"),
    pytest.mark.anyio,
]
LEASE_S = 900
KINDS = ["summary", "compare"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def pool() -> AsyncIterator[AsyncConnectionPool]:
    assert DATABASE_URL is not None
    p = create_pool(Settings(database_url=DATABASE_URL), max_size=5)
    await p.open(wait=True)
    async with p.connection() as conn:
        await conn.execute("DELETE FROM users WHERE email LIKE '%@analysis.test'")
    yield p
    async with p.connection() as conn:
        await conn.execute("DELETE FROM users WHERE email LIKE '%@analysis.test'")
    await p.close()


async def add_document(pool: AsyncConnectionPool, tenant: uuid.UUID) -> uuid.UUID:
    doc = uuid.uuid4()
    async with pool.connection() as conn:
        await conn.execute(
            """INSERT INTO documents (id, tenant_id, title, original_filename, s3_key,
                                      size_bytes, status, ready_at)
               VALUES (%s, %s, 'Handbook', 'Handbook.pdf', 'k', 1000, 'ready', now())""",
            (doc, tenant),
        )
    return doc


async def add_tenant(pool: AsyncConnectionPool) -> uuid.UUID:
    tenant = uuid.uuid4()
    async with pool.connection() as conn:
        await conn.execute(
            "INSERT INTO users (id, email) VALUES (%s, %s)", (tenant, f"{tenant}@analysis.test")
        )
    return tenant


async def enqueue(
    pool: AsyncConnectionPool,
    *,
    kind: str = "summary",
    reserved_s: int | None = 600,
    tenant: uuid.UUID | None = None,
    docs: list[uuid.UUID] | None = None,
    input_hash: str = "h",
) -> tuple[uuid.UUID, uuid.UUID]:
    """A queued analysis with an open reservation. Returns (analysis_id, first document)."""
    tenant = tenant or await add_tenant(pool)
    if docs is None:
        docs = [await add_document(pool, tenant) for _ in range(2 if kind == "compare" else 1)]
    analysis = uuid.uuid4()
    async with pool.connection() as conn, conn.transaction():
        await conn.execute(
            """INSERT INTO analyses (id, tenant_id, kind, document_id, other_document_id,
                                     input_hash)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (analysis, tenant, kind, docs[0], docs[1] if len(docs) > 1 else None, input_hash),
        )
        if reserved_s is not None:
            await conn.execute(
                """INSERT INTO budget_reservations (request_id, tenant_id, day, est_usd, expires_at)
                   VALUES (%s, %s, current_date, 0.01, now() + make_interval(secs => %s))""",
                (analysis, tenant, reserved_s),
            )
    return analysis, docs[0]


async def one(pool: AsyncConnectionPool, sql: str, *params: object) -> tuple[Any, ...]:
    async with pool.connection() as conn:
        row = await (await conn.execute(sql, params)).fetchone()
    assert row is not None
    return tuple(row)


async def state(pool: AsyncConnectionPool, analysis: uuid.UUID) -> tuple[Any, ...]:
    return await one(
        pool, "SELECT status, error_code, result FROM analyses WHERE id = %s", analysis
    )


async def claim(pool: AsyncConnectionPool, who: str = "w1") -> jobs.AnalysisJob:
    job = await jobs.claim(pool, who, LEASE_S, KINDS)
    assert job is not None
    return job


async def expire_lease(pool: AsyncConnectionPool, analysis: uuid.UUID) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE analyses SET locked_at = now() - interval '20 minutes' WHERE id = %s",
            (analysis,),
        )


class Api:
    """The internal release route, recorded; `status` makes it fail."""

    def __init__(self, status: int = 204) -> None:
        self.status = status
        self.released: list[str] = []

    def deps(self, pool: AsyncConnectionPool) -> worker.AnalysisDeps:
        def respond(request: httpx.Request) -> httpx.Response:
            assert request.headers["X-Internal-Token"] == "secret"
            self.released.append(request.url.path)
            return httpx.Response(self.status)

        return worker.AnalysisDeps(
            pool=pool,
            http=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
            openai=AsyncOpenAI(api_key="unused"),
            api_url="http://api",
            internal_token="secret",
        )


async def ok(_: worker.AnalysisDeps, __: jobs.AnalysisJob) -> dict[str, Any]:
    return {"overview": "25 days"}


async def must_not_run(_: worker.AnalysisDeps, __: jobs.AnalysisJob) -> dict[str, Any]:
    raise AssertionError("the handler ran")


# --- queue ---------------------------------------------------------------------------------------


async def test_claim_returns_the_documents_in_order(pool: AsyncConnectionPool) -> None:
    tenant = await add_tenant(pool)
    old, new = await add_document(pool, tenant), await add_document(pool, tenant)
    analysis, _ = await enqueue(pool, kind="compare", tenant=tenant, docs=[old, new])

    job = await claim(pool)

    assert (job.analysis_id, job.tenant_id, job.kind) == (analysis, tenant, "compare")
    assert (job.document_ids, job.attempts) == ((old, new), 1)
    assert await jobs.claim(pool, "w2", LEASE_S, KINDS) is None


async def test_only_kinds_with_a_handler_are_claimed(pool: AsyncConnectionPool) -> None:
    await enqueue(pool, kind="compare")
    assert await jobs.claim(pool, "w1", LEASE_S, ["summary"]) is None
    assert await jobs.claim(pool, "w1", LEASE_S, []) is None


async def test_concurrent_claims_never_share_a_job(pool: AsyncConnectionPool) -> None:
    await enqueue(pool)
    results = await asyncio.gather(*(jobs.claim(pool, f"w{i}", LEASE_S, KINDS) for i in range(4)))
    assert sum(r is not None for r in results) == 1


async def test_a_claim_in_progress_is_skipped_not_waited_for(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SELECT 1 FROM analyses WHERE id = %s FOR UPDATE", (analysis,))
        assert await asyncio.wait_for(jobs.claim(pool, "w2", LEASE_S, KINDS), timeout=2) is None


async def test_a_reclaimed_job_fences_out_the_old_worker(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    stale = await claim(pool, "crashed")
    await expire_lease(pool, analysis)
    fresh = await claim(pool, "w2")

    assert (fresh.analysis_id, fresh.attempts) == (analysis, 2)
    for late in (
        jobs.renew(pool, stale),
        jobs.finalize(pool, stale, {"late": True}),
        jobs.fail(pool, stale, "X", "late"),
        jobs.retry_later(pool, stale, "X", "late", 1),
    ):
        with pytest.raises(jobs.AnalysisLost):
            await late
    await jobs.renew(pool, fresh)
    assert (await state(pool, analysis))[0] == "running"


async def test_a_renewed_lease_is_not_reclaimed(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    job = await claim(pool)
    await expire_lease(pool, analysis)
    await jobs.renew(pool, job)
    assert await jobs.claim(pool, "w2", LEASE_S, KINDS) is None


async def test_finalize_stores_the_result_and_the_cost_of_every_attempt(
    pool: AsyncConnectionPool,
) -> None:
    analysis, _ = await enqueue(pool)
    job = await claim(pool)
    for _i in range(2):
        await record_llm_call(
            pool,
            tenant_id=job.tenant_id,
            purpose="summary",
            model="gpt-6-luna",
            input_tokens=1000,
            output_tokens=100,
            request_id=analysis,
        )

    # 2 x (1,000 x $0.10 + 100 x $0.50) / 1M
    assert await jobs.finalize(pool, job, {"overview": "x"}) == Decimal("0.0003000000")
    assert await state(pool, analysis) == ("succeeded", None, {"overview": "x"})


async def test_finalize_refuses_when_a_document_is_being_deleted(
    pool: AsyncConnectionPool,
) -> None:
    analysis, doc = await enqueue(pool)
    job = await claim(pool)
    async with pool.connection() as conn:
        await conn.execute("UPDATE documents SET status = 'deleting' WHERE id = %s", (doc,))
    with pytest.raises(jobs.DocumentsUnavailable):
        await jobs.finalize(pool, job, {"overview": "x"})
    assert await state(pool, analysis) == ("running", None, None)


async def test_deleting_either_document_deletes_the_result(pool: AsyncConnectionPool) -> None:
    tenant = await add_tenant(pool)
    docs = [await add_document(pool, tenant), await add_document(pool, tenant)]
    for i, deleted in enumerate(docs):
        other = await add_document(pool, tenant)
        pair = [deleted, other] if i == 0 else [other, deleted]
        await enqueue(pool, kind="compare", tenant=tenant, docs=pair, input_hash=f"h{i}")
        job = await claim(pool)
        await jobs.finalize(pool, job, {"changes": []})
        async with pool.connection() as conn:
            await conn.execute("DELETE FROM documents WHERE id = %s", (deleted,))
        assert not await jobs.exists(pool, job)


async def test_the_same_input_is_queued_once_until_it_fails(pool: AsyncConnectionPool) -> None:
    tenant = await add_tenant(pool)
    doc = await add_document(pool, tenant)
    analysis, _ = await enqueue(pool, tenant=tenant, docs=[doc])
    with pytest.raises(psycopg.errors.UniqueViolation):
        await enqueue(pool, tenant=tenant, docs=[doc])

    await jobs.fail(pool, await claim(pool), "ANALYSIS_FAILED", "boom")
    again, _ = await enqueue(pool, tenant=tenant, docs=[doc])
    assert again != analysis


@pytest.mark.parametrize(("kind", "n_docs"), [("summary", 2), ("compare", 1)])
async def test_the_kind_decides_how_many_documents(
    pool: AsyncConnectionPool, kind: str, n_docs: int
) -> None:
    tenant = await add_tenant(pool)
    docs = [await add_document(pool, tenant) for _ in range(n_docs)]
    with pytest.raises(psycopg.errors.CheckViolation):
        await enqueue(pool, kind=kind, tenant=tenant, docs=docs)


async def test_a_document_cannot_be_compared_with_itself(pool: AsyncConnectionPool) -> None:
    tenant = await add_tenant(pool)
    doc = await add_document(pool, tenant)
    with pytest.raises(psycopg.errors.CheckViolation):
        await enqueue(pool, kind="compare", tenant=tenant, docs=[doc, doc])


# --- loop ----------------------------------------------------------------------------------------


async def test_a_finished_job_releases_its_reservation(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    api = Api()
    await worker.handle(api.deps(pool), await claim(pool), ok)
    assert await state(pool, analysis) == ("succeeded", None, {"overview": "25 days"})
    assert api.released == [f"/internal/reservations/{analysis}/release"]


async def test_a_failed_release_does_not_fail_the_job(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    await worker.handle(Api(status=503).deps(pool), await claim(pool), ok)
    assert (await state(pool, analysis))[0] == "succeeded"


@pytest.mark.parametrize("reserved_s", [None, -1])
async def test_a_job_without_an_open_reservation_never_runs(
    pool: AsyncConnectionPool, reserved_s: int | None
) -> None:
    analysis, _ = await enqueue(pool, reserved_s=reserved_s)

    await worker.handle(Api().deps(pool), await claim(pool), must_not_run)
    assert await state(pool, analysis) == ("failed", "RESERVATION_EXPIRED", None)


async def test_another_tenants_document_is_refused(pool: AsyncConnectionPool) -> None:
    foreign = await add_document(pool, await add_tenant(pool))
    analysis, _ = await enqueue(pool, docs=[foreign])
    await worker.handle(Api().deps(pool), await claim(pool), must_not_run)
    assert await state(pool, analysis) == ("failed", "DOCUMENT_UNAVAILABLE", None)


async def test_an_unexpected_error_retries_and_keeps_the_reservation(
    pool: AsyncConnectionPool,
) -> None:
    analysis, _ = await enqueue(pool)
    api = Api()

    async def boom(_: worker.AnalysisDeps, __: jobs.AnalysisJob) -> dict[str, Any]:
        raise TimeoutError("OpenAI timeout")

    await worker.handle(api.deps(pool), await claim(pool), boom)

    assert await state(pool, analysis) == ("queued", "ANALYSIS_FAILED", None)
    assert api.released == []
    assert await jobs.claim(pool, "w1", LEASE_S, KINDS) is None  # backing off


async def test_the_last_attempt_fails_and_releases(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    async with pool.connection() as conn:
        await conn.execute("UPDATE analyses SET attempts = 2 WHERE id = %s", (analysis,))
    api = Api()

    async def boom(_: worker.AnalysisDeps, __: jobs.AnalysisJob) -> dict[str, Any]:
        raise TimeoutError("OpenAI timeout")

    await worker.handle(api.deps(pool), await claim(pool), boom)

    assert await state(pool, analysis) == ("failed", "ANALYSIS_FAILED", None)
    assert len(api.released) == 1


async def test_a_permanent_error_fails_with_its_code(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)

    async def refuse(_: worker.AnalysisDeps, __: jobs.AnalysisJob) -> dict[str, Any]:
        raise worker.AnalysisError("UNRELATED_DOCUMENTS", "The documents look unrelated")

    await worker.handle(Api().deps(pool), await claim(pool), refuse)
    assert await state(pool, analysis) == ("failed", "UNRELATED_DOCUMENTS", None)


async def test_a_job_that_keeps_killing_its_worker_is_given_up(pool: AsyncConnectionPool) -> None:
    analysis, _ = await enqueue(pool)
    async with pool.connection() as conn:
        await conn.execute("UPDATE analyses SET attempts = 3 WHERE id = %s", (analysis,))
    await worker.handle(Api().deps(pool), await claim(pool), ok)
    assert await state(pool, analysis) == ("failed", "ATTEMPTS_EXHAUSTED", None)


async def test_a_lost_lease_keeps_the_reservation_but_a_deleted_document_frees_it(
    pool: AsyncConnectionPool,
) -> None:
    analysis, doc = await enqueue(pool)
    api = Api()

    async def loses_lease(_: worker.AnalysisDeps, job: jobs.AnalysisJob) -> dict[str, Any]:
        await expire_lease(pool, analysis)
        await claim(pool, "w2")
        return {"late": True}

    await worker.handle(api.deps(pool), await claim(pool), loses_lease)
    assert api.released == []

    await expire_lease(pool, analysis)

    async def loses_document(_: worker.AnalysisDeps, job: jobs.AnalysisJob) -> dict[str, Any]:
        async with pool.connection() as conn:
            await conn.execute("DELETE FROM documents WHERE id = %s", (doc,))
        await jobs.renew(pool, job)
        raise AssertionError("renew must stop the handler")

    await worker.handle(api.deps(pool), await claim(pool, "w3"), loses_document)
    assert len(api.released) == 1


async def test_a_document_deleted_before_finalize_frees_the_reservation(
    pool: AsyncConnectionPool,
) -> None:
    _, doc = await enqueue(pool)
    api = Api()

    async def deleted_at_the_end(_: worker.AnalysisDeps, __: jobs.AnalysisJob) -> dict[str, Any]:
        async with pool.connection() as conn:
            await conn.execute("DELETE FROM documents WHERE id = %s", (doc,))
        return {"overview": "x"}

    await worker.handle(api.deps(pool), await claim(pool), deleted_at_the_end)
    assert len(api.released) == 1


async def test_the_loop_survives_a_failing_job_and_stops(pool: AsyncConnectionPool) -> None:
    bad, _ = await enqueue(pool, input_hash="bad")
    good, _ = await enqueue(pool, input_hash="good")
    stop = asyncio.Event()

    async def handler(_: worker.AnalysisDeps, job: jobs.AnalysisJob) -> dict[str, Any]:
        if job.analysis_id == bad:
            raise worker.AnalysisError("BAD", "bad")
        stop.set()
        return {"overview": "x"}

    await asyncio.wait_for(
        worker.run_loop(Api().deps(pool), "w1", LEASE_S, stop, {"summary": handler}), timeout=10
    )
    assert (await state(pool, bad))[:2] == ("failed", "BAD")
    assert (await state(pool, good))[0] == "succeeded"


def test_no_feature_is_registered_yet() -> None:
    assert worker.HANDLERS == {}
