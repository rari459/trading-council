# PROJECT_STATE.md — Trading Council v2

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Epic: `NEU-146` (COMPLETED)

## 1. Completed Milestones
- **v1 Core Engine & Workflows** (`df78c1c`): Deterministic `src/policy.py`, `src/reconciler.py`, `src/scorer.py` (27 tests), 4 Level-2 workflows, `neuros.yaml`, `run.py`.
- **v1 Live DBOS Scheduler** (`9f5d4ce`, NEU-51 + NEU-55): `scheduler.py` + `deploy/docker-compose.trading-council.yaml`.
- **v2 Slice 1 — CouncilStore + Hardening** (`d813f37` NEU-150 / `8a223c9` NEU-158, approved NEU-157 + NEU-164): `src/council_store.py` + `tests/test_council_store.py` (17 tests; Postgres `trading_council` schema & SQLite, reconnect/rollback guard, 5 `session_id` indexes).
- **v2 Slice 2 — Robinhood MCP Connector + Hardening** (`c8f1ad9` NEU-151 / `b0279c1` NEU-160, approved NEU-159 + NEU-168): `src/connectors/robinhood_mcp.py` + `tests/test_robinhood_mcp.py` (55 tests; fail-closed PolicyEngine -> duplicate guard -> `review_*_order` -> opt-in `place_*_order`, `"MCP"` account guard).
- **v2 Slice 3 — 3-Agent CLI Providers + Hardening** (`c272e2d` NEU-152 / `127382a` NEU-163, approved NEU-162 + NEU-169): `src/deliberation/providers.py` + `tests/test_deliberation_providers.py` (60 tests; `gemini`/`codex`/`claude` parallel runner, anti-spoofing identity enforcement, strict validation).
- **v2 Slice 4 — 3-Round Deliberation Engine + Hardening** (`9cf6cee` NEU-153 / `cb2c9d6` NEU-171, approved NEU-170 + NEU-176): `src/deliberation/engine.py` + `tests/test_deliberation_engine.py` (24 tests; parallel Round 1/2, `>=2/3` consensus, anti-self-vote/duplicate guards, `PolicyEngine` gate + intra-session risk).
- **v2 Slice 5 — Workflow Wiring & Live Sync + Hardening** (`cbf2412` NEU-154 / `49cd955` NEU-182, approved NEU-180 + NEU-183): `src/connectors/portfolio_sync.py`, `workflows/_neuros_compat.py`, `workflows/*.py`, `run.py`, `tests/test_workflow_v2_wiring.py` (17 tests; fail-closed missing-file sync, null-safe lists, canonical `resolve_db_url`, `serve-ui` shutdown drain).
- **v2 Slice 6 — Discussion Board Web API & UI + Hardening** (`753363b` NEU-155 / `0580190` NEU-175, approved NEU-174 + NEU-179): `src/web/{__init__.py,server.py,static/index.html}` + `tests/test_web_ui.py` (7 tests; stdlib `ThreadingHTTPServer` on `127.0.0.1:33107`, `/health`, `/api/sessions`, async `POST /api/sessions/trigger`, tightened CSP, zero-CDN mobile UI).
- **v2 Slice 7 — Runtime Hosting & Full E2E Integration** (`5d1d6ac` NEU-156, approved NEU-184): `deploy/trading-council-ui.service`, `deploy/tailscale-serve.sh`, `deploy/docker-compose.trading-council.yaml` (`trading-council-ui` on `127.0.0.1:33107`), `tests/test_e2e_council.py` (6 tests).
- **Full `main` standalone test suite:** `213 passed` across all 8 test files (`test_core_engine`, `test_council_store`, `test_robinhood_mcp`, `test_deliberation_providers`, `test_deliberation_engine`, `test_web_ui`, `test_workflow_v2_wiring`, `test_e2e_council`).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (8+ hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, 6 tables in Postgres `trading_council` schema or SQLite, 9 CRUD/query methods, closed-conn reconnect) & `VALID_VOTE_VERDICTS`.
- `src/connectors/robinhood_mcp.py` & `portfolio_sync.py`: `RobinhoodMCPConnector` (`execute_order` -> `PolicyEngine` -> duplicate guard -> `review_*_order` -> opt-in `place_*_order`), `load_portfolio_snapshot` (fail-closed if file missing), `build_account_state_from_snapshot`, `proposal_to_order_params`.
- `src/deliberation/{providers,engine}.py`: `CLIProviderRunner` (`gemini`/`codex`/`claude`), `DeliberationEngine.run_session`, `TradeProposal`, `CritiqueVote`, `ProposalOutcome`, `SessionResult`.
- `src/web/`: `CouncilWebServer`, `create_server`, `main` (`src/web/server.py`), `src/web/static/index.html` (port `33107`, `dry_run=True` default).
- `workflows/*.py`, `workflows/_neuros_compat.py`, `run.py` (`deliberate`, `serve-ui`, `resolve_db_url`), `scheduler.py`, `src/reconciler.py`, `src/scorer.py`.
- `deploy/`: `trading-council-ui.service`, `tailscale-serve.sh` (`--dry-run`/`--status`/`--reset`), `docker-compose.trading-council.yaml`.

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports (enforced by `tests/test_core_engine.py` & `tests/test_e2e_council.py`).
- **Python Environment:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg` 3.3, `dbos` 3.9, `SQLAlchemy` 2.1, `pytest` 9.2). Prefer stdlib (`http.server`, `sqlite3`, `urllib.request`, `subprocess`, `concurrent.futures`).
- **Safety Boundaries:** Zero live brokerage orders in unit/E2E tests (100% mocked transport). All live writes MUST pass `PolicyEngine`, duplicate-order check, and `review_*_order` before `place_*_order`. Dry-run is default everywhere; never weaken `COUNCIL.md` protected core.
- **Robinhood MCP OAuth:** Already authenticated & active inside `neuros-paperclip-1` (`https://agent.robinhood.com/mcp/trading`).
- **Workflow Branching:** Every v2 slice and hardening fix passed independent `NeurOs Reviewer` approval + `pytest` before merging to `main`.

## 4. Known Issues / Notes
- None open. All v2 slices (Slices 1–7) and reviewer hardening follow-ups (`NEU-158`, `NEU-160`, `NEU-163`, `NEU-171`, `NEU-175`, `NEU-182`) are merged and verified on `main`.
- `neuros` Python package is not installed in `/opt/neuros/venv`, so legacy `tests/test_workflows.py` needs `neuros` on `PYTHONPATH`; all v2 `src/` modules and tests are standalone.

## 5. Status
- **Epic `NEU-146` Complete:** All 7 v2 slices + 6 hardening follow-ups independently reviewed, merged to `main`, and E2E verified (`213 passed`). Ready for deployment on `neuros-cloud` via `deploy/trading-council-ui.service`, `deploy/tailscale-serve.sh`, or `deploy/docker-compose.trading-council.yaml`.
