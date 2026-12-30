# PROJECT_STATE.md — Trading Council v2

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Epic: `NEU-146`

## 1. Completed Milestones
- **v1 Core Engine & Workflows** (`df78c1c`): Deterministic `src/policy.py`, `src/reconciler.py`, `src/scorer.py` (27 tests), 4 Level-2 workflows, `neuros.yaml`, `run.py`.
- **v1 Live DBOS Scheduler** (`9f5d4ce`, NEU-51 + NEU-55): `scheduler.py` + `deploy/docker-compose.trading-council.yaml`.
- **v2 Slice 1 — CouncilStore + Hardening** (`d813f37` NEU-150 / `8a223c9` NEU-158, approved NEU-157 + NEU-164): `src/council_store.py` + `tests/test_council_store.py` (17 tests; Postgres reconnect/rollback guard, 5 `session_id` indexes, `from_env()` tests).
- **v2 Slice 2 — Robinhood MCP Connector** (`c8f1ad9` / `517a875`, NEU-151, approved NEU-159): `src/connectors/robinhood_mcp.py` + `tests/test_robinhood_mcp.py` (21 tests).
- **v2 Slice 3 — 3-Agent CLI Providers** (`c272e2d` / `c1c515e`, NEU-152, approved NEU-162): `src/deliberation/providers.py` + `tests/test_deliberation_providers.py` (26 tests).
- **Current `main` standalone test suite:** `91 passed` (`test_core_engine.py`, `test_council_store.py`, `test_robinhood_mcp.py`, `test_deliberation_providers.py`).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (enforces 8+ hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, 6 tables in Postgres `trading_council` schema via lazy `psycopg` v3 or SQLite `:memory:`/`sqlite:///`, 9 CRUD/query methods, closed-conn reconnect) & `VALID_VOTE_VERDICTS`.
- `src/connectors/robinhood_mcp.py`: `MCPTransport`, `JsonRpcMCPTransport` (HTTPS-only, fail-closed), `RobinhoodMCPConnector` (`get_account_snapshot`, `get_positions`, `get_recent_orders`, `build_account_state`, `execute_order` -> frozen `ExecutionResult` enforcing PolicyEngine -> duplicate guard -> `review_*_order` -> opt-in `place_*_order`).
- `src/deliberation/providers.py`: `TradeProposal`, `CritiqueVote`, `ProviderCallResult`, `CLIProviderRunner` (`gemini -p`, `codex exec -`, `claude -p`, parallel `run_all_pitches`/`run_all_critiques`), `extract_json_payload`, prompt builders & parsers.
- `src/reconciler.py`, `src/scorer.py`, `workflows/*.py`, `run.py`, `scheduler.py`.
- Planned v2 modules: `src/deliberation/engine.py`, `src/web/{server.py,static/index.html}` (port `33107`).

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports (enforced by `tests/test_core_engine.py`).
- **Python Environment:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg` 3.3, `dbos` 3.9, `SQLAlchemy` 2.1, `pytest` 9.2). Prefer stdlib (`http.server`, `sqlite3`, `urllib.request`, `subprocess`, `concurrent.futures`).
- **Safety Boundaries:** Zero live brokerage orders in unit tests (100% mocked transport). All live writes MUST pass `PolicyEngine`, duplicate-order check, and `review_*_order` before `place_*_order`. Never weaken `COUNCIL.md` protected core.
- **Robinhood MCP OAuth:** Already authenticated & active inside `neuros-paperclip-1` (`https://agent.robinhood.com/mcp/trading`); no human OAuth blocker.
- **Workflow Branching:** Implementer works on isolated branches from `main` in `/paperclip/neuros/trading-council`; every slice requires `NeurOs Reviewer` approval + `pytest` pass before Lead merges to `main`.

## 4. Known Issues / Hardening Follow-ups
- **`NEU-160` (under review in `NEU-168`, branch `hardening/neu-160-robinhood-mcp` @ `f7f7885`, before `NEU-154`):** Fail-closed guards in `src/connectors/robinhood_mcp.py`.
- **`NEU-163` (`todo`, Slice 3 follow-up):** Enforce caller-authenticated `agent_name`/`voter_agent`, reject `None`/`bool` `proposal_id`, finite `timeout_seconds`, and prose JSON fallback in `src/deliberation/providers.py`.
- `neuros` Python package is not installed in `/opt/neuros/venv`, so `tests/test_workflows.py` needs `neuros` on `PYTHONPATH`; keep all v2 `src/` modules and tests standalone.

## 5. Active / Next Milestone (NEU-146 v2 Flywheel)
- **Active Review (`in_progress`):** `NEU-168` (`NeurOs Reviewer` reviewing `NEU-160` `hardening/neu-160-robinhood-mcp`).
- **Queued (`todo`, 2 disjoint tracks for `NeurOs Implementer`):**
  - `NEU-153` (Slice 4): 3-round deliberation engine + PolicyEngine gate (`src/deliberation/engine.py`).
  - `NEU-163` (Hardening): Provider parser identity & validation (`src/deliberation/providers.py`).
- **Backlog (pipelined):**
  - `NEU-154` (Slice 5): Wire deliberation & live portfolio sync into workflows + `run.py` — waits on `NEU-153`, `NEU-160`.
  - `NEU-155` (Slice 6): Discussion Board Web API & UI (`src/web/`, port `33107`) — waits on `NEU-153`.
  - `NEU-156` (Slice 7): Hosting config (systemd + Tailscale Serve + Compose) & E2E verification — waits on `NEU-154`, `NEU-155`.
