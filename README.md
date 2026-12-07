# Procurement AI Agent

An LLM agent that turns free-text purchase requests into validated purchase requisitions in a (simulated) ERP system.

> "We need 2 ergonomic office chairs for HR, cost center HR-400."
> → catalog search → price and budget check → requisition `PR-10001` in the ERP

The interesting part is not the happy path. It is what happens when things are unclear or go wrong:

| Situation | What the agent does |
|---|---|
| Ambiguous request ("I need laptops") | Asks **one** clarifying question with concrete options, then resumes the conversation |
| Business rule violated (budget exceeded, order above 5,000 €) | Parks the request for **human approval**; the model cannot bypass it |
| ERP down or slow | Retries with exponential backoff; a manual retry later never creates a duplicate (**idempotency key**) |
| ERP stored the requisition but the response was lost | The retry gets the stored requisition back, so nothing is booked twice |
| Model refuses, runs out of tokens, or a tool crashes | The request ends in `FAILED` with a reason, never half-saved, and can be retried |

**Stack:** Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy 2 · Anthropic Claude API (tool calling) · httpx2 + tenacity · Docker Compose · pytest · uv

---

## Architecture

```
 User (Swagger UI /docs)
   │
   ▼
┌──────────────────────── agent-service (FastAPI, :8000) ────────────────────────┐
│  API routes ──► Orchestrator (state machine + tool loop) ◄──► Claude API        │
│                     │                                                           │
│                     ├─ tool: search_articles ───► PostgreSQL (articles)         │
│                     ├─ tool: check_budget ──────► PostgreSQL (cost_centers)     │
│                     ├─ tool: ask_clarification  (pauses the request)            │
│                     ├─ tool: propose_requisition → rules engine                 │
│                     └─ tool: reject_request                                     │
│                                                                                 │
│  Rules engine ──► ERP client (httpx2 + tenacity) ────────────┐                 │
│  Persistence: requests, conversation, events ──► PostgreSQL   │                 │
└───────────────────────────────────────────────────────────────┼─────────────────┘
                                                                ▼ HTTP
                                            ┌──────────────────────────────────┐
                                            │ erp-simulator (FastAPI, :8001)   │
                                            │ in-memory store, failure modes   │
                                            └──────────────────────────────────┘
```

Three containers: `agent`, `erp` (a deliberately unreliable ERP stand-in) and `db` (PostgreSQL 16).

### Request lifecycle

```
  POST /requests
        │
        ▼
    RECEIVED ──► PROCESSING ──ask────────────► NEEDS_CLARIFICATION
                   │  │  │                          │ reply
                   │  │  └─ reject ──► REJECTED     └──────► PROCESSING
                   │  │
                   │  └─ LLM/loop error ──► FAILED ──retry──► PROCESSING
                   │
                   │ propose_requisition (valid) → rules engine
                   ├─ violations ──► PENDING_APPROVAL ─approve─► SUBMITTING
                   │                       └─reject─► REJECTED
                   └─ no violations ───────────────────────────► SUBMITTING
                                                                   │
                         SUBMITTED ◄──ok───────────────────────────┤
                         ERP_FAILED ◄─all attempts failed──────────┘
                             └──retry──► SUBMITTING
```

The allowed transitions live in one table ([state.py](src/procurement_agent/domain/state.py)). Any other transition is a `409 Conflict`.

---

## Design decisions

**The LLM proposes, the code decides.** Submitting to the ERP is not a tool. The model can only call `propose_requisition` with article ids and quantities. The code recomputes every price from the database and applies the business rules ([rules.py](src/procurement_agent/domain/rules.py)). Only then does it submit, or park the request for approval. A confused or manipulated model cannot order at a made-up price or skip an approval.

**Two kinds of uncertainty, two mechanisms.** *Missing information* (which laptop? how many?) goes back to the requester as a question. *Rule violations* (over budget) go to a human approver. The model handles the first; the second is enforced in code.

**The conversation is persisted and resumable.** The full Claude message history is stored per request. A reply is appended so that every `tool_use` stays paired with its `tool_result`, as the API requires. A turn, meaning the assistant message, its tool results and any status change, is saved in **one transaction**. Refusals and turns that fail half-way are never saved. The stored conversation therefore always ends in a state from which a retry can simply call the model again ([orchestrator.py](src/procurement_agent/agent/orchestrator.py)).

**No locks during slow calls.** Each status change is a short row-locked transaction. No database transaction is open while waiting for Claude or the ERP. If the process dies mid-call, a request stuck in `PROCESSING`/`SUBMITTING` can be recovered with `/retry` after a timeout.

**Idempotent ERP submission.** Every request has a fixed `Idempotency-Key` that is sent on every attempt and on every manual retry. The ERP simulator has a `timeout` mode: it stores the requisition and then answers too late. The client gives up, retries, and gets the stored requisition back (HTTP 200) instead of creating a second one. The budget is charged only on `SUBMITTED`, in the same transaction, so it is charged exactly once.

**Tests that would fail where the real API fails.** The test suite runs without an API key, using a `FakeLLM` with scripted responses ([fakes.py](tests/fakes.py)). The FakeLLM **validates every request like the real Messages API**: alternating roles, every `tool_use` answered by a `tool_result`, no conversation that ends with the assistant. Without that, a broken conversation format would pass all tests and fail only in the live demo.

---

## Quickstart

Requirements: Docker with Compose. For running tests locally: [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Ryher/procurement-ai-agent.git
cd procurement-ai-agent
cp .env.example .env          # put your ANTHROPIC_API_KEY into .env
docker compose up --build
```

- Agent API and Swagger UI: <http://localhost:8000/docs>
- ERP simulator: <http://localhost:8001/docs>

You need your own key from the [Claude Console](https://console.anthropic.com). Without a key the service still starts; requests then end in `FAILED` with an authentication error. Reset all data with `docker compose down -v`.

### Demo

Run all scenarios against the running stack:

```bash
uv run python scripts/demo.py          # or e.g. `scripts/demo.py 2 4` for a subset
```

Or try them by hand in the Swagger UI:

| # | `POST /requests` with `text` | Expected |
|---|---|---|
| 1 | `We need 2 ergonomic office chairs for HR, cost center HR-400.` | `SUBMITTED`, HR budget 8,000 → 7,100 € |
| 2 | `I need laptops for the sales team.` | `NEEDS_CLARIFICATION` (which model, how many; cost center derived as `SAL-200`). Then `POST /requests/{id}/reply` with `3 of the 14 inch one` → `SUBMITTED` |
| 3 | `5 Laptop 16 Pro for marketing, MKT-100.` | `PENDING_APPROVAL` (9,500 €: `BUDGET_EXCEEDED`, `ABOVE_THRESHOLD`). Then `POST /requests/{id}/approve` → `SUBMITTED` |
| 4 | First `POST :8001/admin/failures` with `{"mode": "503", "count": 2}` (or `5`, or `"timeout"`), then scenario 1 | Recovers after 3 attempts / `ERP_FAILED` and later `/retry` / lost response replayed; always exactly one requisition in the ERP |
| 5 | `Please order a company car.` | `REJECTED`: the catalog has no vehicles |

`GET /requests/{id}/events` shows the full trace of a request: every status change, LLM call (with token counts), tool call and ERP attempt.

### Model and cost

The default model is **Claude Haiku 5.5** (`LLM_MODEL=claude-haiku-5-5`), the cheapest current model. It passed every demo scenario. A scenario uses roughly 250–600 output tokens; with prompt caching almost all input comes from the cache. That is well under one cent per scenario. For harder requests set `LLM_MODEL=claude-sonnet-5-5` or `claude-opus-5-5`. With those, also set `LLM_REFUSAL_FALLBACK=true` to enable the server-side refusal fallback.

Each request is limited to `MAX_AGENT_STEPS=10` LLM calls. Setting a spend limit in the Console is still a good idea.

---

## Tests

```bash
uv sync
uv run pytest                          # 179 offline tests, SQLite, no API key
uv run ruff check . && uv run ruff format --check .
```

| Command | What it does |
|---|---|
| `uv run pytest` | Domain rules, state machine, search, ERP client and simulator, orchestrator, and all demo scenarios through the HTTP API |
| `TEST_DATABASE_URL=postgresql+psycopg://… uv run pytest` | The same suite against a real PostgreSQL (row locks, `Numeric`, time zones) |
| `uv run pytest -m live` | Two smoke tests against the real Claude API (needs the key in `.env`) |

CI ([ci.yml](.github/workflows/ci.yml)) runs lint plus the suite on SQLite and on PostgreSQL, and builds and starts the Docker stack. It needs no secrets.

---

## Project structure

```
src/procurement_agent/
  agent/        orchestrator (tool loop, persistence, ERP submission), tools, prompt, LLM client
  domain/       state machine, business rules, article search: no LLM, no HTTP
  erp/          resilient ERP client (timeouts, retries, idempotency)
  api/          FastAPI routes and schemas
  db/           SQLAlchemy models and demo seed data
src/erp_simulator/  the unreliable ERP stand-in
tests/          offline test suite, FakeLLM
scripts/demo.py live demo runner
SPEC.md         specification (source of truth)
PLAN.md         implementation plan with checklists and results
```

---

## How this was built: spec-driven development

1. **[SPEC.md](SPEC.md) first.** Requirements were collected question by question, then written down as a specification: state machine, data model, tools, rules, API, error handling, and acceptance scenarios.
2. **Independent review.** Three reviewers who saw *only* the spec and the one-paragraph task looked for gaps, contradictions and ambiguities. All three found the same top issue independently: the spec did not say how a reply is attached after a clarification question. The naive way breaks the `tool_use`/`tool_result` pairing, which the real API rejects. That bug would have shown up only in the live run, at the very end. The findings went into SPEC 1.1, together with the FakeLLM's request validation.
3. **[PLAN.md](PLAN.md)** split the spec into seven milestones with checklists and a "done when" check for each, one commit per milestone. Domain logic was written test-first.
4. **Spec changes during implementation are versioned.** Example: SPEC 1.2 switched the ERP client from `httpx` to `httpx2`. The scenario tests had shown that FastAPI's test client and the Anthropic SDK use `httpx2`, and mixing the two libraries would have let transport errors slip past the retry logic.

## Scope

This is a portfolio project, built in a day. Deliberately out of scope: authentication and roles (the approver is a free-text name), a web UI (Swagger is the UI), a real ERP integration, async processing (requests are handled synchronously within the HTTP call), and database migrations (`create_all` plus seed data).
