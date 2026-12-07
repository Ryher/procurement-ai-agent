# Implementation Plan

Derived from [SPEC.md](SPEC.md). The spec is the source of truth. If implementation shows the spec is wrong, update SPEC.md first, then the code.

## Working rules
- Work through the milestones in order. Each one ends with **green tests + a commit**.
- Domain logic (state machine, rules, ERP client) is written **test-first**.
- No real API calls in automated tests. The live check happens only in M6.
- Check off tasks here as they are done, so the plan always shows the current state.

## Prerequisites
- [x] Install `uv`: `curl -LsSf https://astral.sh/uv/install.sh | sh`
- [x] Docker + Docker Compose available
- [ ] Anthropic Console account + API key (needed from M6 on)

---

## M1 – Project skeleton (~40 min)

**Goal:** `docker compose up` starts db, agent and erp; `/health` answers on both services.

- [x] `pyproject.toml` (src layout, hatchling); deps: `fastapi`, `uvicorn[standard]`, `sqlalchemy>=2`, `psycopg[binary]`, `pydantic-settings`, `httpx2` (switched from `httpx` in M5), `tenacity`, `anthropic`; dev: `pytest`, `ruff`
- [x] `src/procurement_agent/config.py`: `Settings` with all variables from SPEC §11
- [x] `src/procurement_agent/db/session.py`: engine and session factory
- [x] `src/procurement_agent/dependencies.py`: `get_session`, `get_app_settings` (`get_erp_client` follows in M3, `get_llm` in M4)
- [x] `src/procurement_agent/db/models.py`: `Article`, `CostCenter`, `PurchaseRequest`, `RequestEvent` (SPEC §4.1, generic `JSON` columns)
- [x] `src/procurement_agent/db/seed.py`: seed with ~25–30 English articles (no vehicles) and the 4 cost centers from SPEC §4.2; inserts only into empty tables and never resets `spent`
- [x] `src/procurement_agent/main.py`: FastAPI app; lifespan runs `create_all` + seed; `GET /health`
- [x] `src/erp_simulator/main.py`: stub app with `GET /health`
- [x] `Dockerfile` (python:3.12-slim + uv, one image for both services)
- [x] `docker-compose.yml`: `db` (postgres:16, `pg_isready` healthcheck, named volume), `agent` :8000 (`depends_on: condition: service_healthy`), `erp` :8001
- [x] `.env.example` (all variables from SPEC §11)
- [x] `tests/conftest.py`: SQLite in-memory with `StaticPool` + `check_same_thread=False`, fresh schema and seed per test, `TestClient` via `create_app(engine=...)` (dependency overrides for LLM/ERP follow in M3/M4)
- [x] Smoke test: `/health` returns 200; the seed runs twice without creating duplicates

**Done when:** `uv run pytest` is green; `docker compose up --build` → `curl localhost:8000/health` and `curl localhost:8001/health` return OK.
**Commit:** `chore: project skeleton with db, seed and docker setup`

---

## M2 – State machine and business rules (~30 min)

**Goal:** all decision logic is deterministic, tested, and independent of LLM and HTTP.

- [x] `domain/state.py`: `Status` enum including `RECEIVED` (SPEC §5), `ALLOWED_TRANSITIONS` table exactly as in SPEC §5, `InvalidTransition` exception
- [x] `transition(session, request_id, new_status, *, expected_from, fields, event_data, commit=True)`: its own short transaction (or `commit=False` for atomic turns); locks the row (`with_for_update`, a no-op on SQLite), re-checks the status, writes a `status_changed` event, commits immediately
- [x] `is_stale(request, *, stale_after_s, now)` for stale-state recovery (`STALE_AFTER_S`)
- [x] `domain/rules.py`:
  - [x] `validate_proposal(session, proposal) -> ValidatedProposal | list[ValidationError]` (unknown or inactive article, quantity ≤ 0, unknown cost center, empty lines, duplicate article)
  - [x] recompute prices from the DB as `Decimal` with 2 places; helper `money_str(Decimal) -> "1100.00"` for JSON
  - [x] `evaluate_rules(validated, cost_center, *, approval_threshold) -> list[RuleViolation]` (`BUDGET_EXCEEDED`, `ABOVE_THRESHOLD`)
- [x] `domain/search.py`: search per SPEC §7.1 (terms, plural normalization, OR scoring, sort, top 5)
- [x] `tests/test_state_machine.py`: every allowed transition works, a sample of invalid ones raise, an event is written, stale detection
- [x] `tests/test_rules.py`: budget only / threshold only / both / neither; LLM-supplied prices are ignored; each validation error
- [x] `tests/test_search.py`: `"laptops"` → both laptops; `"ergonomic office chairs"` → `FUR-CHR-ERG` first; `"car"` → empty
- [x] Optional: `TEST_DATABASE_URL=postgresql+psycopg://…` runs the whole suite against a real PostgreSQL (row locks, Numeric, time zones)

**Done when:** `uv run pytest` is green.
**Commit:** `feat: state machine, procurement rules and article search`

---

## M3 – ERP simulator and ERP client (~40 min)

**Goal:** a realistic, deliberately unreliable ERP, and a client that handles failures correctly.

- [x] `erp_simulator/main.py`:
  - [x] `POST /purchase-requisitions` with the body from SPEC §8 (requires `Idempotency-Key`, 201 on first call, 200 with the stored response on repeats, numbers `PR-10001…`)
  - [x] `GET /purchase-requisitions` (list) and `GET /purchase-requisitions/{number}`
  - [x] `POST /admin/failures` / `DELETE /admin/failures` (modes `503`, `500`, `timeout`, `400`, with a count); **only POST /purchase-requisitions consumes the counter**
  - [x] `timeout` mode: store first, then sleep `ERP_TIMEOUT_SLEEP_S` (lost response)
  - [x] `ERP_FAILURE_RATE`, `ERP_LATENCY_MS`
- [x] `get_erp_client` dependency in `dependencies.py`
- [x] `erp/client.py`:
  - [x] `ErpClient.create_requisition(payload, idempotency_key, *, on_attempt) -> ErpResult` (`replayed=True` on a 200 replay)
  - [x] `requisition_payload(request)` builds the SPEC §8 body
  - [x] `httpx2.Client(timeout=ERP_TIMEOUT_S)`, `tenacity` with `ERP_MAX_ATTEMPTS`, exponential backoff with jitter
  - [x] retry on timeout, connection error, 5xx, 429; no retry on other 4xx
  - [x] `on_attempt` callback so the caller can write `erp_attempt` events
  - [x] raises `ErpUnavailable` / `ErpRejected` after the final failure (`ErpRejected` also for a malformed 2xx body)
- [x] `tests/test_erp_simulator.py`: idempotency, failure counter consumed only by POST (not by `/health`), `timeout` stores before sleeping (sleep set to 0 in tests), 400 without a key
- [x] `tests/test_erp_client.py` (`httpx2.MockTransport`, backoff set to 0 in tests): success after 2× 503; gives up after 3 attempts; one attempt only on 400; the same key on every attempt

**Done when:** `uv run pytest` is green; manual check: `docker compose up erp` + `curl` with the same key twice → same requisition number.
_Verified: also a real 3 s client timeout against the container → retry gets 200 replay, one stored requisition (scenario 4c)._
**Commit:** `feat: erp simulator and resilient erp client`

---

## M4 – Agent: tools, LLM client, orchestrator (~60 min)

**Goal:** the tool loop works end to end with the FakeLLM.

- [x] `get_llm` dependency in `dependencies.py`
- [x] `agent/llm.py`:
  - [x] `LLMClient` Protocol: `create(system, messages, tools) -> anthropic.types.Message`
  - [x] `AnthropicLLMClient` (model, adaptive thinking, `output_config.effort`, `max_tokens=16000`; refusal fallback only if `LLM_REFUSAL_FALLBACK` and the model starts with `claude-opus-` / `claude-sonnet-`, otherwise log a warning)
- [x] `tests/fakes.py` (write this **first**):
  - [x] `FakeLLM(scripted_messages)` records requests and **validates the structure like the real API** (alternating roles, user first, every `tool_use` paired with a `tool_result` in the next message, `tool_result` blocks first, does not end with an assistant message)
  - [x] helpers `tool_use(name, input)`, `text(...)`, `refusal()`, `max_tokens()` that build real `anthropic.types.Message` objects
- [x] `tests/test_fake_llm.py`: the validator rejects broken conversations
- [x] `agent/prompts.py`: system prompt per SPEC §7.4 (English singular search keywords, deriving the cost center from the department, one clarification message for all missing points, precise rejection rule); cost centers included statically
- [x] `agent/tools.py`:
  - [x] JSON schemas for the 5 tools (`strict: true`, `additionalProperties: false`, `amount` as a string)
  - [x] handlers take a `ToolContext(session, approval_threshold)` and return `ToolOutcome(content, is_error, terminal, status, fields, event_data)`; they never write to the DB
  - [x] `search_articles` (uses `domain/search.py`), `check_budget`, `ask_clarification`, `propose_requisition`, `reject_request`
- [x] `agent/orchestrator.py` per SPEC §7.2, as class `Orchestrator` with one method per API operation (`create_request`, `reply`, `approve`, `reject`, `retry`):
  - [x] first user message in the "Requester / Purchase request" format
  - [x] step counter per run; `MAX_AGENT_STEPS` → `FAILED`
  - [x] `stop_reason` handling: `tool_use` / `end_turn` → clarification / `refusal` and everything else → `FAILED`, **not persisted**
  - [x] run tools in order, the first successful terminal tool wins, later ones get `is_error` "not executed"
  - [x] **atomic turn persistence**: the assistant message (`model_dump(mode="json", exclude_none=True)`), the tool-result message and the status change in one transaction
  - [x] `apply_reply(request, message)`: append the text block to the final user message, or as a new user message
  - [x] top-level `try/except` → `FAILED` / `ERP_FAILED` with `last_error` and an `error` event
  - [x] `submit_request(...)`: `SUBMITTING` (commit) → ERP call without a lock → in one transaction `SUBMITTED` + requisition number + budget charge, or `ERP_FAILED`
  - [x] events for each `llm_call`, `tool_call` and `tool_result`
- [x] `tests/test_orchestrator.py`: invalid proposal → `is_error` → the model corrects itself; two terminal tools → only the first runs; step limit is per run; refusal is not persisted and retry works; `max_tokens` → `FAILED`; a tool exception → `FAILED` with nothing partial persisted; reply after `ask_clarification` and after an `end_turn` question passes the FakeLLM validator; approve/reject; ERP outage → retry → exactly one requisition, budget charged once; stale recovery
- [x] `tests/test_llm.py`: request parameters of `AnthropicLLMClient` (beta endpoint + `fallbacks: "default"` for Opus/Sonnet, plain endpoint + warning for Haiku), strict tool schemas

**Done when:** `uv run pytest` is green.
**Commit:** `feat: tool-calling agent with orchestrator loop`

---

## M5 – API routes and scenario tests (~40 min)

**Goal:** the full API from SPEC §10, with all demo scenarios automated.

- [x] `api/schemas.py`: `CreateRequestIn`, `ReplyIn`, `DecisionIn`, `RequestOut`, `EventOut`, `ArticleOut`, `CostCenterOut`
- [x] `api/schemas.py`: `RequestOut` with all fields from SPEC §10, including `requester`, `decided_by`, `decision_comment`; money as strings
- [x] `api/routes.py`: all endpoints from SPEC §10; `InvalidTransition` → 409, unknown id → 404; LLM or ERP failure → 200/201 with a failure status
- [x] `/reject` sets `rejection_reason` (the comment, or "Rejected by approver"); `/retry` with stale recovery
- [x] `/health` also checks the DB and the ERP
- [x] `tests/test_scenarios.py` (SPEC §14, exactly one expected result each):
  - [x] 1 happy path → `SUBMITTED`, HR budget 8,000 → 7,100
  - [x] 2 clarification (one question, model + quantity) → reply → `SUBMITTED` with `SAL-200`
  - [x] 3 approval → approve → `SUBMITTED`; variant approval → reject → `REJECTED` with `rejection_reason`
  - [x] 4a 2× 503 → `SUBMITTED` after 3 attempts
  - [x] 4b 5× 503 → `ERP_FAILED` → clear failures → retry → `SUBMITTED`, exactly one ERP requisition
  - [x] 4c timeout → `SUBMITTED` after 2 attempts, exactly one ERP requisition
  - [x] 5 company car → `REJECTED`
  - [x] invalid actions → 409 (e.g. approve while `NEEDS_CLARIFICATION`, retry on a fresh `PROCESSING`), unknown id → 404, invalid body → 422
  - [x] 4c runs end to end through a transport that drops the first ERP response after the simulator stored it
- [x] ERP client switched to `httpx2` (SPEC 1.2): Starlette's `TestClient` is `httpx2`-based, and `httpx` exceptions would not have matched

**Done when:** `uv run pytest` is green; all endpoints are visible in `/docs`.
**Commit:** `feat: rest api and end-to-end scenario tests`

---

## M6 – Live run against Claude (~20 min)

**Goal:** the 5 demo scenarios from SPEC §14 work with the real model.

- [x] Create `.env` with `ANTHROPIC_API_KEY`
- [x] `docker compose up --build`, run scenarios 1–5 (including 4a–4c) through `/docs`; between runs reset with `docker compose down -v`
- [x] Tune the system prompt if the agent asks too much or too little (not needed: every scenario reached its expected status on the first live run)
- [x] Optional: `tests/test_live.py` with `@pytest.mark.live` (skipped without a key; `uv run pytest -m live`)
- [x] Note the cost per scenario for the README

_Live results (2026-12-07):_ scenario 1 with `claude-opus-5-5` (9 s); then, at the user's request, the cheapest model `claude-haiku-5-5` for all scenarios 1–5 plus a German request (2–7 s each). Final state: 7 SUBMITTED ↔ exactly 7 ERP requisitions (no duplicate in 4c), all budgets match. Prompt caching hits (~1.8k cached tokens per call). Token usage per scenario: ~6 uncached input, 250–600 output, 1.8–4.5k cache reads → far below one cent per scenario on Haiku 5.5.

**Done when:** all 5 scenarios reach the expected final status.
**Commit:** `test: live smoke tests against the Claude API`

---

## M7 – README and CI (~20 min)

- [x] `README.md`: what and why, architecture diagram, state diagram, quickstart (`cp .env.example .env`, `docker compose up`), demo walkthrough with example requests, design decisions (LLM proposes, code decides; idempotency; FakeLLM), how to run the tests
- [x] `.github/workflows/ci.yml`: checkout → install uv → `uv sync` → `ruff check` + `ruff format --check` → `pytest` on SQLite **and** PostgreSQL (service container); second job builds and starts the Docker stack and checks `/health`. No secrets needed.
- [x] `scripts/demo.py`: runs the demo scenarios against the running stack
- [x] Final check: clean clone → `docker compose up` works (verified without `.env`: health ok, a request without a key ends in `FAILED`)

**Commit:** `docs: readme and ci workflow`

---

## Cut list (if time runs short, in this order)
1. CI workflow
2. `GET /articles`, `GET /cost-centers`
3. Random `ERP_FAILURE_RATE` (keep the deterministic `/admin/failures`)
4. Optional live test
