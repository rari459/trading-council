# PROJECT_STATE.md — Trading Council v2

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Epic: `NEU-146`

## 1. Completed Milestones
- **v1 Core Engine & Workflows** (`df78c1c`): Deterministic `src/policy.py`, `src/reconciler.py`, `src/scorer.py` (27 tests), 4 Level-2 workflows, `neuros.yaml`, `run.py`.
- **v1 Live DBOS Scheduler** (`9f5d4ce`, NEU-51 + NEU-55): `scheduler.py` + `deploy/docker-compose.trading-council.yaml`.
- **v2 Slice 1 — CouncilStore + Hardening** (`d813f37` NEU-150 / `8a223c9` NEU-158, approved NEU-157 + NEU-164): `src/council_store.py` + `tests/test_council_store.py` (17 tests; Postgres reconnect/rollback guard, 5 `session_id` indexes, `from_env()` tests).
- **v2 Slice 2 — Robinhood MCP Connector + Hardening** (`c8f1ad9` NEU-151 / `b0279c1` NEU-160, approved NEU-159 + NEU-168): `src/connectors/robinhood_mcp.py` + `tests/test_robinhood_mcp.py` (55 tests; intent/`order_params` consistency, fail-closed duplicate & sleeve guards, one-account `"MCP"` guard, finite timeout).
- **v2 Slice 3 — 3-Agent CLI Providers + Hardening** (`c272e2d` NEU-152 / `127382a` NEU-163, approved NEU-162 + NEU-169): `src/deliberation/providers.py` + `tests/test_deliberation_providers.py` (60 tests; anti-spoofing identity enforcement, strict `proposal_id`/timeout validation, prose JSON fallback).
- **v2 Slice 4 — 3-Round Deliberation Engine & PolicyEngine Gate** (`9cf6cee` NEU-153, approved NEU-170): `src/deliberation/engine.py` + `tests/test_deliberation_engine.py` (13 tests; parallel Round 1/2 via `ThreadPoolExecutor`, deterministic `>=2/3` consensus, anti-self-vote/duplicate protection, full `PolicyEngine` gate + intra-session risk accumulation).
- **v2 Slice 6 — Council Discussion Board Web API & UI** (`753363b` NEU-155, approved NEU-174): `src/web/{__init__.py,server.py,static/index.html}` + `tests/test_web_ui.py` (4 integration tests; stdlib `ThreadingHTTPServer` on `127.0.0.1:33107`, `/health`, `/api/sessions`, `/api/sessions/<id>`, async `POST /api/sessions/trigger` with `202`/`409` guard, zero-CDN XSS-safe mobile UI).
- **Current `main` standalone test suite:** `176 passed` (`test_core_engine.py`, `test_council_store.py`, `test_robinhood_mcp.py`, `test_deliberation_providers.py`, `test_deliberation_engine.py`, `test_web_ui.py`).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (enforces 8+ hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, 6 tables in Postgres `trading_council` schema via lazy `psycopg` v3 or SQLite `:memory:`/`sqlite:///`, 9 CRUD/query methods, closed-conn reconnect) & `VALID_VOTE_VERDICTS`.
- `src/connectors/robinhood_mcp.py`: `MCPTransport`, `JsonRpcMCPTransport` (HTTPS-only, fail-closed), `RobinhoodMCPConnector` (`get_account_snapshot`, `get_positions`, `get_recent_orders`, `build_account_state`, `execute_order` -> frozen `ExecutionResult` enforcing PolicyEngine -> duplicate guard -> `review_*_order` -> opt-in `place_*_order`).
- `src/deliberation/providers.py`: `TradeProposal`, `CritiqueVote`, `ProviderCallResult`, `CLIProviderRunner` (`gemini -p`, `codex exec -`, `claude -p`, parallel `run_all_pitches`/`run_all_critiques`), `extract_json_payload`, prompt builders & parsers.
- `src/deliberation/engine.py`: `DeliberationEngine` (`run_session`), `ProposalOutcome`, `SessionResult`, `required_consensus_approvals`, `proposal_to_order_intent`.
- `src/web/`: `CouncilWebServer`, `create_server`, `main` (`src/web/server.py`), `src/web/static/index.html` (port `33107`, `dry_run=True` default).
- `src/reconciler.py`, `src/scorer.py`, `workflows/*.py`, `run.py`, `scheduler.py`.
- Planned v2 modules: `deploy/trading-council-ui.service`, `deploy/tailscale-serve.sh`, `tests/test_e2e_council.py`.

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports (enforced by `tests/test_core_engine.py`).
- **Python Environment:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg` 3.3, `dbos` 3.9, `SQLAlchemy` 2.1, `pytest` 9.2). Prefer stdlib (`http.server`, `sqlite3`, `urllib.request`, `subprocess`, `concurrent.futures`).
- **Safety Boundaries:** Zero live brokerage orders in unit tests (100% mocked transport). All live writes MUST pass `PolicyEngine`, duplicate-order check, and `review_*_order` before `place_*_order`. Never weaken `COUNCIL.md` protected core.
- **Robinhood MCP OAuth:** Already authenticated & active inside `neuros-paperclip-1` (`https://agent.robinhood.com/mcp/trading`); no human OAuth blocker.
- **Workflow Branching:** Implementer works on isolated branches from `main` in `/paperclip/neuros/trading-council`; every slice requires `NeurOs Reviewer` approval + `pytest` pass before Lead merges to `main`.

## 4. Known Issues / Hardening Follow-ups
- `NEU-171` (`in_progress`, `NeurOs Implementer`): Non-blocking hardening on `src/deliberation/engine.py` (strict ISO `run_date` validation, `str`/`bytes` payload guards, `ProposalOutcome.to_dict()` JSON serialization, failure cleanup, `enforce_agent_name=True`).
- `NEU-175` (`todo`, `NeurOs Implementer`): Non-blocking hardening on `src/web/` (reuse `required_consensus_approvals`, bool guard, `do_HEAD`, `411` chunked guard, strict `run_date`, CSP tighten, UI polling UX fixes).
- `neuros` Python package is not installed in `/opt/neuros/venv`, so `tests/test_workflows.py` needs `neuros` on `PYTHONPATH`; keep all v2 `src/` modules and tests standalone.

## 5. Active / Next Milestone (NEU-146 v2 Flywheel)
- **Active / Queued (disjoint files for `NeurOs Implementer`):**
  - `NEU-154` (Slice 5, `todo`, `high`): Wire deliberation & live portfolio sync into `workflows/*.py` + `run.py` (draft on `feat/v2-workflow-wiring`).
  - `NEU-171` (Hardening, `in_progress`, `medium`): `src/deliberation/engine.py` follow-ups from `NEU-170`.
  - `NEU-175` (Hardening, `todo`, `medium`): `src/web/` follow-ups from `NEU-174`.
- **Backlog:**
  - `NEU-156` (Slice 7): Hosting config (systemd + Tailscale Serve + Compose) & E2E verification — waits on `NEU-154`, `NEU-171`, `NEU-175`.
