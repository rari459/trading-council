# PROJECT_STATE.md — Trading Council v3

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Active Epic: `NEU-187`

## 1. Completed Milestones
- **v1 Core Engine & Live DBOS Scheduler** (`df78c1c`, `9f5d4ce`): `src/policy.py`, `src/reconciler.py`, `src/scorer.py`, 4 workflows, `scheduler.py`.
- **v2 Multi-Agent Deliberation, MCP & Web UI** (`5d1d6ac` .. `b4123fe`, Epic `NEU-146` DONE):
  - `src/council_store.py` (Postgres `trading_council` schema + SQLite, 6 v2 tables).
  - `src/connectors/robinhood_mcp.py` + `portfolio_sync.py` (Streamable HTTP SSE + OAuth auto-discovery, fail-closed `PolicyEngine` -> duplicate guard -> `review_*` -> opt-in `place_*`).
  - `src/deliberation/{providers,engine}.py` (`gemini`/`agy`, `codex`, `claude` CLIs, 3-round consensus).
  - `src/web/{server.py,static/index.html}` (stdlib `ThreadingHTTPServer` on `127.0.0.1:33107`, `/health`, `/api/sessions`).
  - `deploy/` (`trading-council-ui.service`, `tailscale-serve.sh`, `docker-compose.trading-council.yaml`).
  - Baseline: `227 passed` (`pytest --ignore=tests/test_workflows.py`; 2 legacy `test_scheduler.py` `--once` tests fail without `neuros` pkg — tracked for v3 Slice 7).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (immutable `COUNCIL.md` hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, Postgres/SQLite).
- `src/connectors/{robinhood_mcp,portfolio_sync}.py`: `JsonRpcMCPTransport`, `RobinhoodMCPConnector`, `load_portfolio_snapshot`.
- `src/deliberation/{providers,engine}.py`: `CLIProviderRunner`, `DeliberationEngine`, `TradeProposal`, `CritiqueVote`.
- `src/web/{server.py,static/index.html}`: `CouncilWebServer`, `CouncilRequestHandler`.
- `workflows/*.py`, `workflows/_neuros_compat.py`, `run.py`, `scheduler.py`, `neuros.yaml`.

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports.
- **Python Env:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg`, `dbos`, `pytest`). Prefer stdlib.
- **Safety Boundaries:** Zero live brokerage writes in tests (100% mocked transport). All live orders MUST pass `PolicyEngine` -> duplicate check -> `review_*_order` -> `place_*_order`, gated by `TRADING_COUNCIL_LIVE_EXECUTION=1` (default dry-run) and fail-closed on `agentic_allowed=false`.
- **Workflow Branching:** All work in `/paperclip/neuros/trading-council` on isolated feature branches off `main`; every slice requires `NeurOs Reviewer` approval + `pytest` before merge.

## 4. Known Issues / Hardening Follow-ups
- `scheduler.py:456` imports `neuros.runtime.ApprovalRejected` directly instead of `workflows/_neuros_compat.py` (causes 2 failures in `test_scheduler.py` without `neuros` pkg); fix in v3 Slice 7.

## 5. Active / Next Milestone — Trading Council v3 (`NEU-187`)
- **Wave 1 (Active `todo`, disjoint):** Slice 1A (`src/desks/` registry + provider pool router w/ same-provider subagent failover) & Slice 2A (`src/connectors/robinhood_mcp.py` read-only research helpers).
- **Backlog:** Slice 2B (`src/research/` toolkit & citations), Slice 3 (`src/council_store.py` v3 schema), Slice 4A (`src/deliberation/ic_models.py`), Slice 4B (`src/deliberation/ic_engine.py`), Slice 5 (fail-closed auto-execution), Slice 6A (Web API `/api/threads`), Slice 6B (IC Discussion Board UI), Slice 7 (DBOS schedules + `tests/test_v3_ic_e2e.py`).
