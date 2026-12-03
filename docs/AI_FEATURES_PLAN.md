# Plan: summaries, version comparison and a research agent

Status: proposed on 2026-12-01. PR A (foundation) is implemented, the features are not. Effort and cost figures are estimates.

## Goal

| # | Feature | What the user gets |
|---|---|---|
| 1 | Document summary | A short overview, key points, obligations and deadlines, each with a page link |
| 2 | Version comparison | Pick an old and a new document; see what was added, removed or changed, with pages from both |
| 3 | Research mode | For hard questions the AI searches several times before it answers, and shows its steps |

Order: foundation → 1 → 2 → 3. The shared plumbing is its own PR, so no feature PR depends on another
feature. The agent comes last, because it is the hardest to test and only worth keeping if it beats
normal chat.

## Pull requests

| PR | Branch | Contains | Needs |
|---|---|---|---|
| A | `feat/analysis-foundation` | This plan, `analyses` table, ledger purposes, flexible budget reservations, worker loop. No visible change | – |
| B | `feat/document-summary` | Feature 1: API, worker step, UI, tests, docs | A |
| C | `feat/document-compare` | Feature 2: API, matching and diff, UI, eval pairs, tests, docs | A |
| D | `feat/research-mode` | Feature 3: agent loop, contract, UI, eval, ADR-011 | A, phase 0 |

Each PR starts from an up-to-date `main` after A is merged, can be reverted on its own, and is
squash-merged into one commit. B and C both touch `DocumentList`, so the second one rebases.

## Decisions

- **No framework.** Plain `openai` SDK, as in ADR-003. The LangChain demo stays a separate experiment.
- **Facts by code, wording by the model.** Comparison finds the changes with a deterministic diff; the
  model only explains them. Citations are validated by code.
- **The agent only searches.** It has read-only tools, and the final answer still goes through the
  existing cited prompt. It cannot delete, send or change anything.
- **The server sets the scope.** `tenant_id` and the allowed documents never come from the model.
- **Agents were a non-goal** of the original plan (`planning/IMPLEMENTATION_PLAN.md`, "Agents or
  tools"). A new ADR-011 records why this changed.

## Phase 0: baseline (before feature 3)

- Review the 40 golden items (`make golden-review`): all are still `pending`, and only a person can do it.
- Calibrate the gate ([runbook](runbooks/calibration.md)).
- Add about 20 reviewed questions that need several searches; today there are 6 multi-hop ones.

Features 1 and 2 do not have to wait for this.

## PR A: foundation (about 1 day)

1. **Database:** table `analyses` (`kind` summary/compare, one or two document ids with
   `ON DELETE CASCADE`, `status`, lease columns as in `ingestion_jobs`, `input_hash`, `result` jsonb,
   `cost_usd`, error). Ledger purposes `summary`, `compare` and `agent` (TypeScript, the SQL CHECK and
   the Python `Purpose` type).
2. **Budget:** `BudgetService.reserve` takes an estimate and a TTL instead of fixed constants (chat
   keeps its values). An internal route lets the worker release the reservation.
3. **Worker:** a second loop, so a long analysis does not block uploads. Claiming, leases and fencing
   follow `ingest/jobs.py`. It has no job handlers yet.

**Done when** chat and ingestion behave as before, all existing tests pass, and the queue and the
reservations have their own database tests.

## Phase 1: document summary (about 1–2 days)

**Flow:** Summarize → API checks ownership and reserves budget → job → worker → result → UI polls.

1. **API:** `POST` and `GET /documents/:id/summary`, on top of the foundation.
2. **Summarizing (map-reduce):** rebuild section text from `chunks` (drop the overlap using
   `char_start`) → summarize groups of sections → merge. Structured JSON output; every item names the
   chunks it came from.
3. **Checks:** drop an item whose source does not exist. Reuse the result while `input_hash`
   (document `ready_at`, prompt version, model) is unchanged.
4. **UI:** a Summary button in `DocumentList`, a panel with progress, page links and the cost.

Estimated cost: a 102-page PDF (214 chunks, about 107k input tokens) is about $0.01–0.02.

**Must handle (from the PR A review):**

- The reservation TTL covers the lease (15 min) plus the longest retry backoff, so neither a running
  job nor one reclaimed after a crash outlives its reservation.
- The handler calls `renew()` between map-reduce steps, so a long job is not claimed a second time.
- The reservation estimate uses the summary model's price, not the chat model's.
- A test runs the worker with the summary handler registered.

**Done when** a deleted document takes its summary with it, a second click costs $0, another user gets
404, budget exhaustion gives 429, and the injection canaries do not appear in summaries.

## Phase 2: version comparison (about 3–4 days)

1. **API:** `POST /comparisons {oldDocumentId, newDocumentId}`, `GET /comparisons/:id`. The user picks
   both documents; there is no automatic version chain.
2. **Match sections:** by number and heading first, then by text similarity, then by the stored
   embeddings for renamed or moved sections.
3. **Diff** the matched text after normalizing whitespace. Each section becomes `added`, `removed`,
   `changed`, `moved` or `unchanged`. Unchanged sections never reach the model.
4. **Explain** only the changed sections: what changed, who it affects, whether it is important.
   Numbers and dates shown in the result come from the document text.
5. **UI:** choose two documents, filter by kind of change, old and new text side by side, links to
   both pages.
6. **Guard:** if too few sections match, say the documents look unrelated instead of calling the model.

**Eval:** generate PDF pairs with known changes (`evals/pdfs.py` already writes PDFs) and measure
precision and recall of the detected changes, including moved sections and changed numbers.

**Done when** identical documents report no changes and cost $0, and every planted change of a number
or date is found.

## Phase 3: research mode (about 4–6 days)

```
question → planner: which search next?
             ↓ search_documents / read_section  (our code, fixed scope)
           enough evidence, or a limit reached?
             no → planner again      yes → existing cited answer
```

1. **Loop** in `app/rag/agent.py` with Responses API tool calling. Two tools: `search_documents`
   (wraps `retrieve()`) and `read_section`.
2. **Limits:** 4 planner steps, 6 tool calls, 60 s, a token cap and a cost cap. On a limit, answer from
   the evidence found so far. The breaker, cancel and ledger work as in chat.
3. **Answer:** merge and deduplicate the evidence, then use the existing generation step with a larger
   context budget. The exact cache is off in this mode.
4. **Contract:** a new `step` SSE event ("Searching for…"), a `mode` field on the request and on
   `rag_requests`. The final event is still one `done` or `error`.
5. **UI:** an opt-in "Research" switch and a collapsible list of steps. Normal chat stays the default.
6. **Safety:** canaries inside tool results, cross-tenant probes through every tool, a loop test with a
   model that never stops.

**Eval:** normal chat against research mode on the same questions: answered, citation precision,
refusals, cost, latency. Register the claim in `eval/claims.yaml` before the first run.

**Go / no-go:** keep it only if it answers more multi-search questions correctly, with no canary
success, no tenant leak and no more wrong answers on ordinary questions. Publish the result either way.

## How we work

- One branch and one squash-merged PR per row of the table above. Small commits inside each branch.
- Every phase: migration → service → API → UI → tests → docs (`openapi.yaml`, PRD, ADR, Cost page).
- Checks: `make check`, `make test-db`, `make eval-ci`, then a manual run in the app with a real PDF.
- Live model tests start with a small pilot; its measured cost decides whether the full run goes ahead.

## Risks

| Risk | Answer |
|---|---|
| A summary leaves out something important | Show section coverage; it links to pages and does not replace the document |
| Wrong section matching creates false changes | Show both texts; measure on pairs with known changes |
| The agent loops or gets expensive | Hard limits, a reservation up front, opt-in |
| A document injects instructions | Escaping, read-only tools, scope set by the server, canaries |
| Long jobs outlive their reservation | Longer TTL; a job whose reservation expired is not started |
