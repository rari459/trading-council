# PROJECT_STATE.md — Trading Council v2

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Epic: `NEU-146`

## 1. Completed Milestones
- **v1 Core Engine & Workflows** (`df78c1c`): Deterministic `src/policy.py`, `src/reconciler.py`, `src/scorer.py` (27 core tests passing), 4 Level-2 workflows (`daily-council-pass`, `reconciliation-audit`, `twice-weekly-report`, `exit-coverage-check`), `neuros.yaml`, `run.py`.
- **v1 Live DBOS Scheduler** (`9f5d4ce`, NEU-51 + NEU-55): `scheduler.py` + `deploy/docker-compose.trading-council.yaml`.

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (enforces all 8+ hard limits: GOOGL/GOOG ban, $400 max active risk, sleeve caps, 15/wk cap, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/reconciler.py`: `Reconciler.reconcile_files(data_json, fills_csv, review_log_csv)`.
- `src/scorer.py`: `StrategyScorer.score_from_files(fills_csv, data_json)`.
- `workflows/{daily_council_pass,reconciliation_audit,exit_coverage_check,twice_weekly_report}.py`: Level-2 DBOS workflows.
- `run.py` / `scheduler.py`: Standalone CLI runner & DBOS cron scheduler.
- Planned v2 modules:
  - `src/council_store.py`: Postgres (`psycopg` v3, `trading_council` schema) + SQLite fallback store.
  - `src/connectors/robinhood_mcp.py`: Fail-closed Robinhood MCP adapter (`review_*` before `place_*`, gated by `PolicyEngine`).
  - `src/deliberation/{providers,engine}.py`: 3-agent (Gemini, Codex, Claude) 3-round deliberation runner.
  - `src/web/{server.py,static/index.html}`: Mobile-friendly Discussion Board UI on port `33107`.

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports (enforced by `tests/test_workflows.py`).
- **Python Environment:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg` 3.3, `dbos` 3.9, `SQLAlchemy` 2.1, `pytest` 9.2, `croniter`, `PyYAML`, `jsonschema`). Prefer stdlib (`http.server`, `sqlite3`, `subprocess`, `concurrent.futures`) to avoid extra pip deps.
- **Safety Boundaries:** Zero live brokerage orders in unit tests (100% mocked transport). All live writes MUST pass `PolicyEngine`, duplicate-order check, and `review_*_order` before `place_*_order`. Never weaken `COUNCIL.md` protected core.
- **Robinhood MCP OAuth:** Already authenticated & active inside `neuros-paperclip-1` (`https://agent.robinhood.com/mcp/trading`); no human OAuth blocker.
- **Workflow Branching:** Implementer works on isolated branches from `main` in `/paperclip/neuros/trading-council`; every slice requires `NeurOs Reviewer` approval + `pytest` pass before Lead merges to `main`.

## 4. Known Issues / Hardening Follow-ups
- `neuros` Python package is not currently installed in `/opt/neuros/venv`, so `tests/test_workflows.py` and workflow-importing cases in `tests/test_scheduler.py` fail with `ModuleNotFoundError: No module named 'neuros'` until `neuros` is on `PYTHONPATH`. Core `src/` tests (`tests/test_core_engine.py`: 27 passed) run cleanly standalone.
- Keep all new v2 `src/` modules and their unit tests runnable via `/opt/neuros/venv/bin/pytest` without requiring `neuros`.

## 5. Active / Next Milestone (NEU-146 v2 Flywheel)
- **In Progress (`todo`, parallel disjoint tracks):**
  - `NEU-150` (Slice 1): `src/council_store.py` (Postgres + SQLite schema & persistence)
  - `NEU-151` (Slice 2): `src/connectors/robinhood_mcp.py` (Fail-closed Robinhood MCP connector)
- **Backlog (pipelined):**
  - `NEU-152` (Slice 3): 3-agent CLI provider runner (`src/deliberation/providers.py`)
  - `NEU-153` (Slice 4): 3-round deliberation engine + PolicyEngine gate (`src/deliberation/engine.py`)
  - `NEU-154` (Slice 5): Wire deliberation & live portfolio sync into workflows + `run.py`
  - `NEU-155` (Slice 6): Discussion Board Web API & UI (`src/web/`, port `33107`)
  - `NEU-156` (Slice 7): Hosting config (systemd + Tailscale Serve + Compose) & E2E verification
