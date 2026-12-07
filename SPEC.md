# Procurement AI Agent: Specification

**Version 1.3** (2026-12-07), see the changelog in §16.

## 1. Purpose

A portfolio project that shows how an LLM agent can turn a free-text purchase request into a validated **purchase requisition** in an (simulated) ERP system. It uses tool calling, explicit state management and robust error handling.

The project must be buildable in a few hours. It favors **clarity, correctness and demonstrability** over production features.

### Goals
- Accept free-text requests ("I need 5 laptops for the marketing team, cost center MKT-100").
- Use LLM tool calling to search the article catalog, check budgets and propose a requisition.
- Enforce business rules **deterministically in code**. The LLM never decides whether rules are satisfied.
- Distinguish two kinds of uncertainty:
  - **Missing or ambiguous information**: ask the user (`NEEDS_CLARIFICATION`).
  - **Rule violation**: require human approval (`PENDING_APPROVAL`).
- Submit requisitions to a separately running ERP simulator that fails on purpose, and handle failures with retries, idempotency and a manual retry endpoint.
- Run everything with `docker compose up`. Tests run without an API key.

### Non-goals (explicitly out of scope)
- Authentication, users, roles or permissions (the approver is a free-text name).
- A web UI. The FastAPI Swagger UI at `/docs` is the demo interface.
- A real ERP integration.
- Async or background processing. Requests are processed synchronously within the HTTP call.
- Database migrations. Tables are created with `create_all` and filled by a seed script.

---

## 2. Architecture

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

**docker-compose services:**
- `db`: postgres:16 with a `pg_isready` healthcheck and a named volume.
- `agent`: port 8000, `depends_on: db: condition: service_healthy`.
- `erp`: port 8001.

One Docker image is used for both Python services, each with its own start command.

**Key design decision:** submitting to the ERP is **not** an LLM tool. The LLM can only *propose* a requisition. The orchestrator recomputes prices from the database, applies the rules and only then submits. This way the model cannot bypass approval.

---

## 3. Tech stack

| Area | Choice |
|---|---|
| Language | Python 3.12, dependencies managed with **uv** |
| Web | FastAPI + Pydantic v2 |
| DB | PostgreSQL 16, SQLAlchemy 2.0 (sync); generic `JSON` column type so tests can use SQLite |
| LLM | Official `anthropic` Python SDK, hand-written tool loop (the agent must pause and resume) |
| HTTP to ERP | `httpx2` (timeouts) + `tenacity` (retries); the same HTTP library the Anthropic SDK and Starlette's `TestClient` use |
| Config | `pydantic-settings` + `.env` |
| Tests | pytest, FakeLLM, `httpx2.MockTransport`, SQLite in-memory (optionally PostgreSQL via `TEST_DATABASE_URL`) |
| CI | GitHub Actions: `uv sync` + `pytest` on every push |
| Container | Dockerfile + docker-compose |

---

## 4. Domain model

### 4.1 Tables

**Money convention:** `Numeric` columns hold money as `Decimal` (2 places, EUR). In **JSON columns, tool results and ERP payloads**, money is a decimal **string** such as `"1100.00"`. It is never a float. API responses (`RequestOut`) serialize money as strings as well.

**articles**
| column | type | notes |
|---|---|---|
| id | int PK | |
| sku | str unique | e.g. `IT-LAP-14` |
| name | str | English |
| description | str | English |
| category | str | `it_hardware`, `office_supplies`, `furniture`, `software` |
| unit_price | Numeric(10,2) | EUR, net |
| unit | str | `piece`, `pack`, `license` |
| active | bool | |

**cost_centers**
| column | type | notes |
|---|---|---|
| code | str PK | e.g. `MKT-100` |
| name | str | department name, e.g. `Marketing` |
| annual_budget | Numeric(12,2) | |
| spent | Numeric(12,2) | increased only when a requisition is `SUBMITTED` |

Remaining budget = `annual_budget - spent`.

**purchase_requests**
| column | type | notes |
|---|---|---|
| id | UUID PK | |
| status | str (enum) | see §5 |
| requester | str nullable | free text |
| original_text | text | |
| cost_center_code | str nullable FK | set by the proposal |
| lines | JSON | `[{article_id, sku, name, quantity, unit_price, line_total}]`; prices come from the DB, money as strings |
| total_amount | Numeric(12,2) nullable | |
| justification | text nullable | from the LLM proposal |
| approval_reasons | JSON | list of rule codes that triggered approval |
| clarification_question | text nullable | current open question; cleared on reply |
| rejection_reason | text nullable | set by `reject_request` or by the approver's rejection |
| erp_requisition_number | str nullable | e.g. `PR-10023` |
| erp_idempotency_key | str | `pr-{id}`, fixed for the request's lifetime |
| last_error | text nullable | |
| decided_by / decision_comment | str nullable | approver name and comment |
| conversation | JSON | Anthropic message history, see §7.2 |
| created_at / updated_at | timestamptz | `updated_at` is used to detect stale states (§5) |

**request_events** (audit log, makes the agent's behavior visible in the demo)
| column | type | notes |
|---|---|---|
| id | int PK | |
| request_id | UUID FK | |
| created_at | timestamptz | |
| type | str | `status_changed`, `llm_call`, `tool_call`, `tool_result`, `erp_attempt`, `error` |
| data | JSON | details (tool name and input, result summary, HTTP status, …) |

### 4.2 Seed data
- **~25–30 articles in English** in 4 categories. Some are similar on purpose so the agent has to ask, e.g.:
  - `IT-LAP-14` Laptop 14" Standard, 1,100 €
  - `IT-LAP-16` Laptop 16" Pro, 1,900 €
  - `IT-MON-24` / `IT-MON-27` Monitors, 180 € / 320 €
  - `FUR-CHR-ERG` Ergonomic office chair, 450 €; `FUR-CHR-STD` Standard office chair, 190 €
  - office supplies (paper, pens, notebooks), software licenses (Office suite, design tool)
  - No vehicles. Scenario 5 relies on that.
- **4 cost centers** chosen so that every demo scenario can be triggered:
  | code | name | annual budget | spent | remaining |
  |---|---|---|---|---|
  | `MKT-100` | Marketing | 20,000 | 16,500 | 3,500 |
  | `SAL-200` | Sales | 30,000 | 10,000 | 20,000 |
  | `IT-300` | IT | 80,000 | 40,000 | 40,000 |
  | `HR-400` | HR | 10,000 | 2,000 | 8,000 |

The seed runs on agent startup and **inserts only into empty tables**. It never resets `spent`, so state survives restarts. To reset the demo, run `docker compose down -v && docker compose up` (this drops the DB volume).

---

## 5. State machine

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

| Status | Meaning | Terminal? |
|---|---|---|
| `RECEIVED` | request stored, agent not started yet | no (transient) |
| `PROCESSING` | agent loop running | no (transient) |
| `NEEDS_CLARIFICATION` | waiting for a user reply | no |
| `PENDING_APPROVAL` | proposal violates a rule and waits for a human | no |
| `SUBMITTING` | ERP call in progress | no (transient) |
| `SUBMITTED` | ERP accepted, requisition number stored, budget charged | yes |
| `REJECTED` | rejected by the agent or the approver | yes |
| `ERP_FAILED` | ERP failed after all retries | no (manual retry) |
| `FAILED` | LLM error, refusal, unexpected exception, or step limit exceeded | no (manual retry) |

**Allowed transitions** (in `domain/state.py`, the single source of truth):

| From | To |
|---|---|
| `RECEIVED` | `PROCESSING` |
| `PROCESSING` | `NEEDS_CLARIFICATION`, `PENDING_APPROVAL`, `SUBMITTING`, `REJECTED`, `FAILED` |
| `NEEDS_CLARIFICATION` | `PROCESSING` |
| `PENDING_APPROVAL` | `SUBMITTING`, `REJECTED` |
| `SUBMITTING` | `SUBMITTED`, `ERP_FAILED` |
| `ERP_FAILED` | `SUBMITTING` |
| `FAILED` | `PROCESSING` |

Rules:
- Any other transition raises `InvalidTransition`, which the API returns as **409 Conflict**.
- Every transition writes a `status_changed` event.
- **Transaction boundaries:** each transition is its own short transaction. It locks the row (`SELECT … FOR UPDATE`, a no-op on SQLite), re-checks the current status and commits immediately. **No transaction or lock is held during LLM or ERP calls.** The row lock plus the status check prevents double processing, e.g. two concurrent `/approve` calls.
- **Unexpected exceptions:** the orchestrator wraps every run in a top-level `try/except`. Any exception moves the request to `FAILED` (from `PROCESSING`) or `ERP_FAILED` (from `SUBMITTING`), sets `last_error` and writes an `error` event.
- **Stale-state recovery** (for crashes mid-call): if a request has been in `PROCESSING` or `SUBMITTING` for longer than `STALE_AFTER_S` (default 120 s), `/retry` first moves it to `FAILED` or `ERP_FAILED` (the event notes "recovered stale state"), then retries as usual. Before that time, `/retry` returns 409.

---

## 6. Business rules (`domain/rules.py`)

The rules are pure functions over `(proposal, cost_center, settings)` and return a list of violations.

| Code | Rule | Consequence |
|---|---|---|
| `BUDGET_EXCEEDED` | `total_amount > remaining budget` of the cost center | approval required |
| `ABOVE_THRESHOLD` | `total_amount > APPROVAL_THRESHOLD_EUR` (default 5,000) | approval required |

Validation happens before the rules and returns errors to the LLM as `is_error` tool results, so the model can correct itself:
- unknown or inactive `article_id`
- `quantity` not a positive integer
- unknown `cost_center_code`
- empty line list
- duplicate `article_id` in the lines

Further rules:
- Prices and totals are always recomputed from the DB (`Decimal`, 2 places, EUR).
- The budget is charged (`spent += total`) **only** on the transition to `SUBMITTED`, in the same DB transaction.
- An approved request is submitted even if it still exceeds the budget. The approval overrides the rule.

---

## 7. Agent / LLM design

### 7.1 Tools exposed to the LLM
All tools set `strict: true` and `additionalProperties: false`. Money in tool results is a string.

| Tool | Input | Behavior | Terminal? |
|---|---|---|---|
| `search_articles` | `query: str`, `category?: enum` | see search semantics below; returns up to 5 active articles `{id, sku, name, unit_price, unit}` | no |
| `check_budget` | `cost_center_code: str`, `amount: str` | returns `{exists, name, remaining, sufficient}` | no |
| `ask_clarification` | `question: str` | status → `NEEDS_CLARIFICATION`, stores the question | **yes** |
| `propose_requisition` | `cost_center_code`, `lines: [{article_id, quantity}]`, `justification` | validates (errors are `is_error` results and the loop continues), then runs the rules engine → `PENDING_APPROVAL` or `SUBMITTING` | **yes** (only if valid) |
| `reject_request` | `reason: str` | status → `REJECTED` | **yes** |

`check_budget` is informational only. The rules engine is the authority. `reject_request` is the agent's one final decision. It is allowed only for requests that cannot be fulfilled from the catalog at all, or that are not purchase requests. It is not used for rule violations.

**Search semantics (`search_articles`):**
1. Lowercase the query and split it on whitespace and punctuation. Drop terms shorter than 2 characters. Normalize a trailing plural `s` for terms longer than 3 characters (`laptops` → `laptop`, `chairs` → `chair`).
2. A term matches an article if it occurs as a case-insensitive substring of `name`, `description`, `sku` or `category`.
3. Score = number of distinct matching terms (OR semantics). Articles with score 0 are excluded.
4. Sort by score descending, then `name` ascending. Return the top 5. If `category` is given, filter first.
5. The catalog is English. The system prompt tells the model to search with English singular keywords, whatever language the request is in.

### 7.2 Loop (`agent/orchestrator.py`)

**Conversation format.** `conversation` stores the `messages` array sent to the API. The first user message is:
```
Requester: {requester or "unknown"}

Purchase request:
{original_text}
```

**Run.** A *run* starts with `POST /requests`, `POST /reply` or `POST /retry`. Within a run:
1. Transition to `PROCESSING` (commit).
2. Call the LLM with the system prompt, the tools and the conversation (`tool_choice: auto`; forced tool choice is not supported on the default model). One LLM call = **one step**. The step counter starts at 0 **for every run**. When `MAX_AGENT_STEPS` (default 10) is reached → `FAILED` ("step limit exceeded").
3. Handle `stop_reason`:
   - `tool_use` → step 4.
   - `end_turn` (no tool call) → append the assistant message. Its text becomes the `clarification_question` → `NEEDS_CLARIFICATION`.
   - `refusal` → **do not** append the response → `FAILED` with the refusal category in `last_error`.
   - anything else (`max_tokens`, `pause_turn`, …) → do not append → `FAILED`.
4. Execute the `tool_use` blocks **in the order given**:
   - Non-terminal tools run normally.
   - The **first successful terminal tool wins**. Every later `tool_use` block in the same response gets `is_error: true` with content `"not executed: a final action was already taken in this turn"`.
   - A terminal tool's own `tool_result` content describes the outcome, e.g. `"Question sent to the user; waiting for reply."` or `"Requisition proposed; status PENDING_APPROVAL (BUDGET_EXCEEDED)."`.
   - **All** `tool_result` blocks go into **one** user message.
5. **Persist the turn atomically:** in one transaction, append the assistant message (the full `response.content`, including thinking blocks, unchanged) and the tool-result user message, and apply the terminal tool's status change. If anything fails before this commit, the whole turn is discarded. The conversation then still ends at the last persisted turn, so a retry repeats the LLM call cleanly.
6. If a terminal tool ran, the run ends (`propose_requisition` without violations continues with the ERP submission, §9). Otherwise, go back to step 2.

**Reply (`POST /reply`).** The user's answer is added as a text block `"User reply: {message}"`:
- If the conversation ends with a **user** message (the tool results after `ask_clarification`), append the text block **to that message**, after the `tool_result` blocks.
- If it ends with an **assistant** message (an `end_turn` question), append a **new** user message with the text block.

Then clear `clarification_question` and start a new run. This keeps every `tool_use` paired with its `tool_result`.

**Retry from `FAILED`.** Start a new run from the persisted conversation. Because refusals and partial turns are never persisted (steps 3 and 5), the conversation always ends with a user message.

**Storage.** Content blocks are stored with `model_dump(mode="json", exclude_none=True)` and sent back as stored.

### 7.3 LLM client
- `LLMClient` Protocol with one method `create(system, messages, tools) -> anthropic.types.Message`.
- `AnthropicLLMClient`:
  - model from `LLM_MODEL`, default `claude-haiku-5-5`: the cheapest current model, and it passed every demo scenario live. Switch to `claude-sonnet-5-5` or `claude-opus-5-5` for harder requests.
  - adaptive thinking; `output_config.effort` from `LLM_EFFORT` (default `medium`); `max_tokens` 16000
  - the SDK's built-in retries (`max_retries=2`)
  - **refusal fallback** (default off, because Haiku has no server-side fallback): if `LLM_REFUSAL_FALLBACK=true` **and** the model name starts with `claude-opus-` or `claude-sonnet-`, send `fallbacks: "default"` with beta `server-side-fallback-2026-07-01` on the beta Messages endpoint. For any other model, the flag is ignored and a warning is logged at startup.
- `FakeLLM` (tests):
  - returns scripted `anthropic.types.Message` objects in order
  - records every request it receives
  - **validates the request structure like the real API**: roles alternate, the first message is from the user, every `tool_use` in an assistant message has a matching `tool_result` in the following user message, `tool_result` blocks come first in their message, and the conversation does not end with an assistant message. A violation raises an error, so a test fails where the real API would return 400.
- SDK errors that remain after the built-in retries (connection, 5xx, 429, auth) → `FAILED`, with `last_error` set and an `error` event.

### 7.4 System prompt (summary)
- Role: procurement assistant that turns requests into requisitions using only catalog articles.
- Always search the catalog (English singular keywords) before proposing. Never invent article IDs or prices.
- **Cost center:** use an explicit code if given. If the request names a department that matches exactly one cost center name (e.g. "sales team" → `SAL-200`), use that code and mention it in the justification. Otherwise ask.
- **Clarification:** when information is missing or ambiguous (article, quantity, cost center, or several articles match equally well), send **one clarification message** that asks for **all** missing points at once. Offer the concrete options (SKU, name, price) where possible.
- **Rejection:** call `reject_request` only if no catalog article fits the request at all (e.g. a vehicle), or if it is not a purchase request. If similar articles exist, ask instead.
- Do not judge budgets or approvals yourself. Just propose; the system decides.
- Answer the user in the language of the request.
- Include the list of valid cost center codes and names (static, so it can be cached).

---

## 8. ERP simulator (`erp_simulator/`)

Separate FastAPI app with an in-memory store (data is lost on restart, which is fine).

| Endpoint | Behavior |
|---|---|
| `POST /purchase-requisitions` | Header `Idempotency-Key` required (400 if missing). On success **201** `{requisition_number: "PR-10001", status: "created"}`, numbered sequentially. Same key again → **200** with the stored response, no duplicate; the body is not compared (a documented simplification). |
| `GET /purchase-requisitions` | list of all stored requisitions (used to verify "exactly one" in demos and tests) |
| `GET /purchase-requisitions/{number}` | returns the stored requisition, 404 if unknown |
| `POST /admin/failures` | `{"mode": "503" \| "500" \| "timeout" \| "400", "count": N}`: the next N **`POST /purchase-requisitions`** calls fail this way. No other endpoint consumes the counter. |
| `DELETE /admin/failures` | clear scheduled failures |
| `GET /health` | health check (never fails, never consumes failures) |

**Request body:**
```json
{
  "external_id": "<purchase request UUID>",
  "cost_center": "MKT-100",
  "requester": "Jane Doe",
  "currency": "EUR",
  "total_amount": "9500.00",
  "lines": [{"sku": "IT-LAP-16", "name": "Laptop 16\" Pro", "quantity": 5, "unit_price": "1900.00", "line_total": "9500.00"}]
}
```

**Failure modes:**
- `503` / `500`: return that status immediately, nothing stored.
- `400`: return 400 with `{"error": "simulated validation error"}`, nothing stored.
- `timeout`: **store the requisition first**, then sleep `ERP_TIMEOUT_SLEEP_S` (default 10 s, longer than the client timeout) before responding. This simulates a *lost response*: the ERP did the work, but the client never saw it. The client's retry with the same key then gets the stored response (200). This is the case that idempotency protects against.
- `ERP_FAILURE_RATE`: probability of a random 503 per POST (default 0.0). `ERP_LATENCY_MS`: added delay (default 0).

---

## 9. ERP client and error handling (`erp/client.py`)

- `httpx2.Client` with `ERP_TIMEOUT_S` (default 3 s).
- `tenacity`: `ERP_MAX_ATTEMPTS` (default 3), exponential backoff with jitter (≈0.5 s, 1 s, 2 s; set to 0 in tests).
  - Retried: timeouts, connection errors, HTTP 5xx, 429.
  - Not retried: other 4xx. These fail immediately.
- Each attempt writes an `erp_attempt` event (attempt number, outcome, HTTP status or exception type).
- Idempotency key `pr-{request_id}` is reused for every attempt **and** for manual retries, so no duplicates are created.
- Final failure → `ERP_FAILED` with `last_error`. A 4xx error is recorded as `non-retryable: …`. `/retry` is still allowed then (for example after the simulator's failure mode was cleared), but against a real ERP it would fail again.
- Success (201 or 200) → in one transaction: `SUBMITTED`, store the requisition number, charge the budget.

---

## 10. Agent API (`agent-service`)

| Method & path | Body | Result | Valid in status |
|---|---|---|---|
| `POST /requests` | `{text, requester?}` | 201 + request (after the first run) | – |
| `GET /requests` | query `status?` | list, newest first | – |
| `GET /requests/{id}` | – | request | – |
| `GET /requests/{id}/events` | – | event list (audit trail) | – |
| `POST /requests/{id}/reply` | `{message}` | request | `NEEDS_CLARIFICATION` |
| `POST /requests/{id}/approve` | `{approver, comment?}` | request | `PENDING_APPROVAL` |
| `POST /requests/{id}/reject` | `{approver, comment?}` | request | `PENDING_APPROVAL` |
| `POST /requests/{id}/retry` | – | request | `ERP_FAILED`, `FAILED`; `PROCESSING` / `SUBMITTING` only when stale (§5) |
| `GET /articles` | query `q?`, `category?` | list (uses the same search as the tool) | – |
| `GET /cost-centers` | – | list with remaining budget | – |
| `GET /health` | – | `{status, db, erp}` | – |

**`RequestOut`:** id, status, requester, original_text, cost_center_code, lines, total_amount, justification, approval_reasons, clarification_question, rejection_reason, decided_by, decision_comment, erp_requisition_number, last_error, created_at, updated_at. The conversation is not included; use `/events`.

**Approver decisions:** `/approve` sets `decided_by` and `decision_comment`, then submits. `/reject` sets the same fields, plus `rejection_reason = comment` (or `"Rejected by approver"` if there is no comment).

**Errors:** 404 unknown id, 409 invalid transition, 422 validation (FastAPI default). A failed LLM or ERP call is **not** an HTTP error: the endpoint returns 200/201 with status `FAILED` / `ERP_FAILED`.

---

## 11. Configuration (`.env.example`)

```
ANTHROPIC_API_KEY=
LLM_MODEL=claude-haiku-5-5
LLM_EFFORT=medium
LLM_REFUSAL_FALLBACK=false   # set true with an Opus or Sonnet model
MAX_AGENT_STEPS=10
STALE_AFTER_S=120
DATABASE_URL=postgresql+psycopg://procurement:procurement@db:5432/procurement
ERP_BASE_URL=http://erp:8001
ERP_TIMEOUT_S=3
ERP_MAX_ATTEMPTS=3
APPROVAL_THRESHOLD_EUR=5000
# erp-simulator
ERP_FAILURE_RATE=0.0
ERP_LATENCY_MS=0
ERP_TIMEOUT_SLEEP_S=10
```

`.env` is git-ignored.

---

## 12. Project structure

```
.
├── SPEC.md
├── PLAN.md
├── README.md
├── pyproject.toml
├── uv.lock
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── .github/workflows/ci.yml
├── src/
│   ├── procurement_agent/
│   │   ├── main.py              # FastAPI app, startup: create tables + seed
│   │   ├── config.py            # pydantic-settings
│   │   ├── dependencies.py      # get_session, get_llm, get_erp_client (overridable in tests)
│   │   ├── api/routes.py
│   │   ├── api/schemas.py       # Pydantic request/response models
│   │   ├── db/models.py
│   │   ├── db/session.py
│   │   ├── db/seed.py
│   │   ├── domain/state.py      # statuses + transition table
│   │   ├── domain/rules.py      # validation + business rules
│   │   ├── domain/search.py     # article search (shared by tool and API)
│   │   ├── agent/orchestrator.py
│   │   ├── agent/tools.py       # tool schemas + implementations
│   │   ├── agent/llm.py         # LLMClient protocol, Anthropic impl
│   │   ├── agent/prompts.py
│   │   └── erp/client.py
│   └── erp_simulator/
│       └── main.py
└── tests/
    ├── conftest.py
    ├── fakes.py                 # FakeLLM (with request validation), message builders
    ├── test_fake_llm.py         # the validator itself rejects broken conversations
    ├── test_state_machine.py
    ├── test_rules.py
    ├── test_search.py
    ├── test_orchestrator.py
    ├── test_erp_client.py
    ├── test_erp_simulator.py
    └── test_scenarios.py
```

---

## 13. Testing

All tests run offline.

**Test infrastructure:**
- SQLite in-memory engine with `StaticPool` and `check_same_thread=False`, so every session sees the same DB. A fresh schema and seed for each test.
- The FastAPI `TestClient` with `app.dependency_overrides` for `get_session`, `get_llm` (FakeLLM) and `get_erp_client`. The ERP client either uses `httpx2.MockTransport`, or `TestClient(erp_app)` as its HTTP client for scenario tests.
- In tests, the app startup does not touch PostgreSQL (the seed is called through the overridden session).

**Required coverage:**
- **FakeLLM validator:** rejects an unpaired `tool_use`, consecutive assistant messages, and a conversation that ends with an assistant message.
- **State machine:** every allowed transition works; a sample of invalid ones raise; the API returns 409; stale recovery works only after `STALE_AFTER_S`.
- **Rules:** budget exceeded, threshold exceeded, both, neither; price recomputation ignores LLM-supplied values; each validation error.
- **Search:** `"laptops"` finds both laptops; `"ergonomic office chairs"` ranks `FUR-CHR-ERG` first; `"car"` finds nothing.
- **Orchestrator:** invalid proposal → `is_error` → the model corrects itself; two terminal tools in one response → only the first runs; step limit is per run; refusal is not persisted and retry works; `max_tokens` → `FAILED`; an exception inside a tool → `FAILED`, nothing partial persisted.
- **ERP client:** succeeds after 2× 503; gives up after 3 attempts; a single attempt on 400; the same key on every attempt.
- **ERP simulator:** a duplicate key returns the same requisition; the failure counter is consumed only by POST; `timeout` stores before sleeping.
- **Scenarios** (§14), through the API with FakeLLM: every scenario reaches exactly its expected status.

Optional: one manual smoke test against the real Claude API (`pytest -m live`, skipped without a key).

---

## 14. Demo scenarios (acceptance criteria)

Run with `docker compose up`, use `http://localhost:8000/docs`. Reset between demo runs with `docker compose down -v && docker compose up`.

| # | Input | Expected result |
|---|---|---|
| 1 | "We need 2 ergonomic office chairs for HR, cost center HR-400." | `SUBMITTED`; requisition number set; HR remaining budget 8,000 → 7,100 € |
| 2 | "I need laptops for the sales team." | `NEEDS_CLARIFICATION` with **one** question that asks for model **and** quantity and lists both laptops; cost center `SAL-200` derived from "sales team". Reply "3 of the 14 inch one" → `SUBMITTED` (3,300 €, no approval) |
| 3 | "5 Laptop 16 Pro for marketing, MKT-100." | `PENDING_APPROVAL`, total 9,500 €, `approval_reasons = [BUDGET_EXCEEDED, ABOVE_THRESHOLD]`. `/approve` → `SUBMITTED` |
| 4a | `POST :8001/admin/failures {"mode":"503","count":2}`, then scenario 1's text | `SUBMITTED` after 3 attempts (3 `erp_attempt` events) |
| 4b | `{"mode":"503","count":5}`, then scenario 1's text | `ERP_FAILED`. `DELETE :8001/admin/failures`, then `/retry` → `SUBMITTED`; `GET :8001/purchase-requisitions` shows exactly one requisition for this request |
| 4c | `{"mode":"timeout","count":1}`, then scenario 1's text | `SUBMITTED` after 2 attempts; the second attempt gets 200 (idempotent replay); exactly one requisition in the ERP |
| 5 | "Please order a company car." | `REJECTED` with a reason that says the catalog has no vehicles |

Done when: all scenarios work against the real Claude API, `pytest` is green locally and in CI, and the README explains setup, architecture (diagram from §2) and the demo steps.

---

## 15. Implementation plan

See [PLAN.md](PLAN.md).

---

## 16. Changelog

**1.3** (2026-12-07): default model `claude-haiku-5-5` instead of `claude-opus-5-5` (owner's decision after the live run: cheapest model, all demo scenarios passed); `LLM_REFUSAL_FALLBACK` defaults to `false` accordingly.

**1.2** (2026-12-07): HTTP library for the ERP client is `httpx2` instead of `httpx` (found in M5: Starlette's `TestClient` and the Anthropic SDK use `httpx2`, and mixing both would let transport errors escape the retry logic).

**1.1** (2026-12-07): after an independent review by three reviewers who had only this spec:
- §7.2: precise conversation protocol: first message format, atomic turn persistence, reply as a text block next to the `tool_result`, refusals and partial turns are not persisted, step counter per run, handling of every `stop_reason`, first terminal tool wins.
- §7.3: the FakeLLM validates the request structure like the real API; refusal fallback only for Opus and Sonnet models.
- §7.1: exact search semantics (OR, ranking, plural normalization, English keywords).
- §5: new status `RECEIVED`, explicit transition table, transaction boundaries (no lock during LLM or ERP calls), top-level exception handling, stale-state recovery.
- §4: money as decimal strings in JSON; English catalog; the seed never resets; demo reset via `down -v`.
- §8: only POST consumes the failure counter; `timeout` stores before sleeping (lost response); request body defined; list endpoint added.
- §10: `RequestOut` gets `requester`, `decided_by` and `decision_comment`; approver rejection fills `rejection_reason`; failures return 200 with a failure status.
- §7.4 and §14: cost-center inference from the department name, one clarification message for all missing points, a precise rejection rule, exactly one expected result per scenario (adds 4c).
- §2 and §13: DB healthcheck and `service_healthy`; test infrastructure (`StaticPool`, dependency overrides).

**1.0** (2026-12-07): initial version.
