# PROJECT_STATE.md — Trading Council v2

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Epic: `NEU-146`

## 1. Completed Milestones
- **v1 Core Engine & Workflows** (`df78c1c`): Deterministic `src/policy.py`, `src/reconciler.py`, `src/scorer.py` (27 tests), 4 Level-2 workflows, `neuros.yaml`, `run.py`.
- **v1 Live DBOS Scheduler** (`9f5d4ce`, NEU-51 + NEU-55): `scheduler.py` + `deploy/docker-compose.trading-council.yaml`.
- **v2 Slice 1 — CouncilStore + Hardening** (`d813f37` NEU-150 / `8a223c9` NEU-158, approved NEU-157 + NEU-164): `src/council_store.py` + `tests/test_council_store.py` (17 tests; Postgres reconnect/rollback guard, 5 `session_id` indexes, `from_env()`).
- **v2 Slice 2 — Robinhood MCP Connector + Hardening** (`c8f1ad9` NEU-151 / `b0279c1` NEU-160, approved NEU-159 + NEU-168): `src/connectors/robinhood_mcp.py` + `tests/test_robinhood_mcp.py` (55 tests; intent/`order_params` consistency, fail-closed duplicate & sleeve guards, `"MCP"` account guard).
- **v2 Slice 3 — 3-Agent CLI Providers + Hardening** (`c272e2d` NEU-152 / `127382a` NEU-163, approved NEU-162 + NEU-169): `src/deliberation/providers.py` + `tests/test_deliberation_providers.py` (60 tests; anti-spoofing identity enforcement, strict `proposal_id`/timeout validation, prose JSON fallback).
- **v2 Slice 4 — 3-Round Deliberation Engine + Hardening** (`9cf6cee` NEU-153 / `cb2c9d6` NEU-171, approved NEU-170 + NEU-176): `src/deliberation/engine.py` + `tests/test_deliberation_engine.py` (24 tests; parallel Round 1/2, `>=2/3` consensus, anti-self-vote/duplicate guards, `PolicyEngine` gate + intra-session risk).
- **v2 Slice 5 — Workflow Deliberation & Live Portfolio Sync** (`cbf2412` NEU-154, approved NEU-180): `src/connectors/portfolio_sync.py`, `workflows/_neuros_compat.py`, `workflows/{daily_council_pass,reconciliation_audit,exit_coverage_check,twice_weekly_report}.py`, `run.py`, `tests/test_workflow_v2_wiring.py` (13 tests; offline-compatible + opt-in `--deliberate`, `--live-sync`, `--execute`, `deliberate`, `serve-ui`).
- **v2 Slice 6 — Discussion Board Web API & UI + Hardening** (`753363b` NEU-155 / `0580190` NEU-175, approved NEU-174 + NEU-179): `src/web/{__init__.py,server.py,static/index.html}` + `tests/test_web_ui.py` (7 tests; stdlib `ThreadingHTTPServer` on `127.0.0.1:33107`, `/health`, `/api/sessions`, async `POST /api/sessions/trigger`, tightened CSP, zero-CDN mobile UI).
- **Current `main` standalone test suite:** `203 passed` (`test_core_engine`, `test_council_store`, `test_robinhood_mcp`, `test_deliberation_providers`, `test_deliberation_engine`, `test_web_ui`, `test_workflow_v2_wiring`).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (8+ hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, 6 tables in Postgres `trading_council` schema or SQLite, 9 CRUD/query methods, closed-conn reconnect) & `VALID_VOTE_VERDICTS`.
- `src/connectors/robinhood_mcp.py` & `portfolio_sync.py`: `RobinhoodMCPConnector` (`execute_order` -> `PolicyEngine` -> duplicate guard -> `review_*_order` -> opt-in `place_*_order`), `load_portfolio_snapshot`, `build_account_state_from_snapshot`, `proposal_to_order_params`.
- `src/deliberation/{providers,engine}.py`: `CLIProviderRunner` (`gemini`/`codex`/`claude`), `DeliberationEngine.run_session`, `TradeProposal`, `CritiqueVote`, `ProposalOutcome`, `SessionResult`.
- `src/web/`: `CouncilWebServer`, `create_server`, `main` (`src/web/server.py`), `src/web/static/index.html` (port `33107`, `dry_run=True` default).
- `workflows/*.py`, `workflows/_neuros_compat.py`, `run.py`, `scheduler.py`, `src/reconciler.py`, `src/scorer.py`.
- Planned final slice: `deploy/trading-council-ui.service`, `deploy/tailscale-serve.sh`, `tests/test_e2e_council.py`.

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports (enforced by `tests/test_core_engine.py`).
- **Python Environment:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg` 3.3, `dbos` 3.9, `SQLAlchemy` 2.1, `pytest` 9.2). Prefer stdlib (`http.server`, `sqlite3`, `urllib.request`, `subprocess`, `concurrent.futures`).
- **Safety Boundaries:** Zero live brokerage orders in unit tests (100% mocked transport). All live writes MUST pass `PolicyEngine`, duplicate-order check, and `review_*_order` before `place_*_order`. Dry-run is default everywhere; never weaken `COUNCIL.md` protected core.
- **Robinhood MCP OAuth:** Already authenticated & active inside `neuros-paperclip-1` (`https://agent.robinhood.com/mcp/trading`); no human OAuth blocker.
- **Workflow Branching:** Implementer works on isolated branches from `main` in `/paperclip/neuros/trading-council`; every slice requires `NeurOs Reviewer` approval + `pytest` pass before Lead merges to `main`.

## 4. Known Issues / Hardening Follow-ups
- `NEU-182` (`in_progress`, `NeurOs Implementer`): Non-blocking hardening from `NEU-180` (`portfolio_sync` fail-closed missing-file fallback & null-safe lists, `resolve_db_url` dedup, `serve-ui` shutdown drain).
- `neuros` Python package is not installed in `/opt/neuros/venv`, so `tests/test_workflows.py` needs `neuros` on `PYTHONPATH`; keep all v2 `src/` modules and tests standalone.

## 5. Active / Next Milestone (NEU-146 v2 Flywheel)
- **Active / Queued (`NeurOs Implementer`, disjoint files):**
  - `NEU-182` (`in_progress`, `medium`): Hardening on `src/connectors/portfolio_sync.py`, `run.py`, `workflows/daily_council_pass.py`.
  - `NEU-156` (`todo`, `high`): Slice 7 — Runtime hosting (`deploy/trading-council-ui.service`, `deploy/tailscale-serve.sh`, `deploy/docker-compose.trading-council.yaml`) & full v2 E2E integration test (`tests/test_e2e_council.py`).
