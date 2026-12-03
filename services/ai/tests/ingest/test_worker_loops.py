"""Which background loops the worker process starts, and that they stop with it (no database)."""

import asyncio
from typing import Any

import pytest

from app.analysis import worker as analysis
from app.ingest import worker
from app.ingest.pipeline import WorkerDeps

pytestmark = pytest.mark.anyio
LEASE_S = 900


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Loops:
    """Stand-ins for the heartbeat and the analysis loop that record how they were started."""

    def __init__(self) -> None:
        self.heartbeats = 0
        self.analysis_calls: list[tuple[analysis.AnalysisDeps, str, int]] = []

    async def heartbeat(self, deps: WorkerDeps, stop: asyncio.Event) -> None:
        self.heartbeats += 1
        await stop.wait()

    async def run_loop(
        self, deps: analysis.AnalysisDeps, worker_id: str, lease_seconds: int, stop: asyncio.Event
    ) -> None:
        self.analysis_calls.append((deps, worker_id, lease_seconds))
        await stop.wait()


@pytest.fixture
def loops(monkeypatch: pytest.MonkeyPatch) -> Loops:
    fake = Loops()
    monkeypatch.setattr(worker, "heartbeat", fake.heartbeat)
    monkeypatch.setattr(analysis, "run_loop", fake.run_loop)
    return fake


def deps() -> WorkerDeps:
    shared: Any = object()
    return WorkerDeps(
        pool=shared, http=shared, openai=shared, api_url="http://api", internal_token="t"
    )


async def start_and_stop(d: WorkerDeps) -> list[asyncio.Task[None]]:
    stop = asyncio.Event()
    tasks = worker.start_loops(d, "w1", LEASE_S, stop)
    await asyncio.sleep(0)  # let the tasks start
    stop.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=2)
    return tasks


async def test_without_handlers_only_the_heartbeat_runs(
    loops: Loops, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(analysis, "HANDLERS", {})

    tasks = await start_and_stop(deps())

    assert len(tasks) == 1
    assert loops.heartbeats == 1
    assert loops.analysis_calls == []


async def test_a_registered_handler_starts_the_analysis_loop(loops: Loops) -> None:
    async def summarize(*_: object) -> None:
        raise AssertionError("not called here")

    d = deps()
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(analysis.HANDLERS, "summary", summarize)
        tasks = await start_and_stop(d)

    assert len(tasks) == 2
    assert loops.heartbeats == 1
    [(analysis_deps, worker_id, lease)] = loops.analysis_calls
    assert (worker_id, lease) == ("w1", LEASE_S)
    # Same pool and clients as ingestion: POOL_MAX_SIZE counts on it.
    assert analysis_deps.pool is d.pool
    assert analysis_deps.http is d.http
    assert analysis_deps.openai is d.openai
    assert (analysis_deps.api_url, analysis_deps.internal_token) == (d.api_url, d.internal_token)
