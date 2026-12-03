# Plan: summaries, agentic RAG, tracing, Google Drive and an MCP server

Status: revised on 2026-12-03. PR A (foundation) is implemented, nothing else is. Effort and cost
figures are estimates.

## Goal

| # | Feature | What the user gets |
|---|---|---|
| 0 | Golden review | Quality numbers measured on reviewed data, and a calibrated gate |
| 1 | Document summary | A short overview, key points, obligations and deadlines, each with a page link |
| 2 | Tracing | Every question and job as a Langfuse trace: steps, prompts, tokens, cost, time |
| 3 | Agentic RAG | For hard questions the AI searches several times before it answers, and shows its steps |
| 4 | Google Drive import | Pick files in Google Drive; they are ingested like uploaded PDFs |
| 5 | MCP server | Ask the company documents from Claude, Cursor or any other MCP client |

The order follows what each step needs: reviewed numbers before anything is tuned or compared,
tracing before the agent (it is the tool for debugging it), the agent before more sources, and the
MCP server last, because it exposes everything before it.

## Pull requests

| PR | Branch | Contains | Needs |
|---|---|---|---|
| A | `feat/analysis-foundation` | This plan, `analyses` table, ledger purposes, flexible budget reservations, worker loop. No visible change | – |
| 0 | `eval/golden-review` | Reviewed golden set, official baseline, calibrated gate, CI on reviewed items | – |
| B | `feat/document-summary` | Feature 1: API, worker step, UI, tests, docs | A |
| C | `feat/langfuse-tracing` | Feature 2: tracing in the AI service, local Langfuse, masking | – |
| D | `feat/agentic-rag` | Feature 3: agent loop, contract, UI, eval, ADR-011 | 0, C |
| E | `feat/google-drive-import` | Feature 4: Google sign-in, Picker, import and re-sync, token storage | – |
| F | `feat/mcp-server` | Feature 5: MCP tools, authorization, limits, docs | D |

Each PR starts from an up-to-date `main`, can be reverted on its own, and is squash-merged into one
commit.

## Decisions

- **No agent framework.** Plain `openai` SDK, as in ADR-003. The hard parts (tenant scope, cost
  limits, the ledger, safety tests) are ours whatever the framework, and the loop itself is small.
  LangGraph and Mastra were considered; ADR-011 records why they were not used. A LangGraph or
  Mastra version of the same agent may be built in the demo project and compared on the same
  questions.
- **Facts by code, wording by the model.** Citations are validated by code.
- **The agent only reads.** Read-only tools; the final answer still goes through the existing cited
  prompt. It cannot delete, send or change anything.
- **The server sets the scope.** `tenant_id` and the allowed documents never come from the model or
  from an MCP client.
- **Google Drive is a source, not a tool.** Files are imported and go through the normal ingestion,
  so they get hybrid search, page citations, escaping and canaries. The agent does not query Drive
  live.
- **Agents were a non-goal** of the original plan (`planning/IMPLEMENTATION_PLAN.md`, "Agents or
  tools"). ADR-011 records why this changed.

## Phase 0: golden review and calibration (about 1 day)

Follow the runbooks: [golden review](runbooks/golden-review.md), then
[calibration](runbooks/calibration.md).

1. Review the 40 golden items and the 20-item synthetic spot check (`make golden-review`). All are
   `pending` today, and only a person can do it.
2. Run the official baseline on reviewed items (`make eval`) and commit the result.
3. Drop `--include-pending` from `make eval-ci` in CI.
4. Calibrate the gate. On the dry run it refused 0 of 7 questions that must be refused.
5. Add about 20 reviewed questions that need several searches (today there are 6 multi-hop ones).
   They are the agent's test set, so they can land later, but before PR D.

## PR B: document summary (about 1–2 days)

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

## PR C: Langfuse tracing (about 1 day)

1. **Local Langfuse** in its own compose file, pinned to the official v4 release, bound to
   `127.0.0.1`, on ports that do not clash with ours (3000 and 5432 are taken). Off unless its keys
   are set; the app works the same without it.
2. **Traces in the AI service:** one trace per chat request and per analysis job. Spans for scope
   check, rewrite, cache, embedding, retrieval, gate and generation, with tokens, cost (from the
   ledger) and the prompt version. Our `request_id` is the trace id, so a trace can be found from a
   log line or a ledger row.
3. **Privacy:** document text and questions are masked by default; full text only with an explicit
   setting in local development. Production sends nothing until a self-hosted instance exists.
4. **Eval runs** are traced too, tagged with the config hash, so two runs can be compared.

**Done when** a chat question shows every step in Langfuse with tokens and cost, masking is covered
by a test, and stopping Langfuse changes nothing for the user.

## PR D: agentic RAG (about 4–6 days)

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
4. **Contract:** a new `step` SSE event ("Searching for…"), named after the AG-UI events so a client
   such as CopilotKit could read it later. A `mode` field on the request and on `rag_requests`. The
   final event is still one `done` or `error`.
5. **UI:** an opt-in "Research" switch and a collapsible list of steps. Normal chat stays the default.
6. **Safety:** canaries inside tool results, cross-tenant probes through every tool, a loop test with a
   model that never stops.
7. **Tracing:** every planner step and tool call is a span (PR C).

**Eval:** normal chat against agentic mode on the same questions: answered, citation precision,
refusals, cost, latency. Register the claim in `eval/claims.yaml` before the first run.

**Go / no-go:** keep it only if it answers more multi-search questions correctly, with no canary
success, no tenant leak and no more wrong answers on ordinary questions. Publish the result either way.

## PR E: Google Drive import (about 3–4 days)

1. **Connect:** Google OAuth from the Settings page. Scope `drive.file` only: the app sees just the
   files the user picks, and this scope needs no Google security assessment.
2. **Pick:** Google Picker in the web app; the API stores the chosen file ids.
3. **Import:** the worker downloads each file (Google Docs exported as PDF), stores it in S3 and
   queues it like an upload. A document remembers its Drive id and version.
4. **Re-sync:** a button that re-imports files whose Drive version changed. The old chunks are
   replaced in one transaction, and summaries are invalidated through `input_hash`.
5. **Tokens:** the refresh token is encrypted with KMS, never logged, and revoked at Google when the
   user disconnects. Deleting the user deletes it.
6. **Limits:** file size and page limits as for uploads; unsupported types are listed, not imported.

**Prerequisite (yours):** a Google Cloud project with the Drive and Picker APIs, an OAuth client and
the test users on the consent screen.

**Done when** a picked Google Doc and a PDF from Drive are answerable with page citations, another
user cannot see them, re-sync picks up an edit, and disconnecting revokes the token.

## PR F: MCP server (about 2–3 days)

1. **Tools:** `search_documents` (passages with document, section and pages) and `ask` (a cited
   answer, through the normal or the agentic pipeline). Read-only.
2. **Transport:** Streamable HTTP, served by the AI service behind the same reverse proxy.
3. **Authorization:** OAuth as the MCP specification requires, with users signing in through Cognito.
   Cognito has no dynamic client registration, so the design step decides between pre-registered
   clients and a small authorization proxy. The token decides the tenant; a tool argument never does.
4. **Limits:** the same budget, reservations, rate limits and ledger as chat; the ledger records the
   source.
5. **Docs:** how to add SmartDoc to Claude and to Cursor.

**Done when** Claude can answer from the user's documents with citations, a token from one user never
returns another user's passages, and an exhausted budget is reported as a tool error.

## Later

- **Version comparison:** pick an old and a new document and see what was added, removed or changed.
  Deterministic section matching and diff; the model only explains. The `analyses.kind` value
  `compare` stays reserved for it.
- **Web search as an agent tool:** opt-in per tenant, web sources cited separately from documents,
  web text treated as untrusted like PDF text.
- **The agent as an MCP client**, using other MCP servers as tools.

## How we work

- One branch and one squash-merged PR per row of the table above. Small commits inside each branch.
- Every phase: migration → service → API → UI → tests → docs (`openapi.yaml`, PRD, ADR, Cost page).
- Checks: `make check`, `make test-db`, `make eval-ci`, then a manual run in the app with a real PDF.
- Live model tests start with a small pilot; its measured cost decides whether the full run goes ahead.

## Risks

| Risk | Answer |
|---|---|
| A summary leaves out something important | Show section coverage; it links to pages and does not replace the document |
| The agent loops or gets expensive | Hard limits, a reservation up front, opt-in |
| A document injects instructions | Escaping, read-only tools, scope set by the server, canaries |
| Long jobs outlive their reservation | Longer TTL; a job whose reservation expired is not started |
| Traces leak document text | Masked by default; production sends nothing to a hosted service |
| A Drive token leaks | Narrow scope, encrypted at rest, revoked on disconnect |
| An MCP client asks for another tenant's data | The tenant comes from the token; cross-tenant probes through every tool |
