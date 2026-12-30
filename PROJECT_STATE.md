# PROJECT_STATE.md — Trading Council v3

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Active Epic: `NEU-187`

## 1. Completed Milestones
- **v1 Core Engine & Live DBOS Scheduler** (`df78c1c`, `9f5d4ce`): `src/policy.py`, `src/reconciler.py`, `src/scorer.py`, 4 workflows, `scheduler.py`.
- **v2 Multi-Agent Deliberation, MCP & Web UI** (`5d1d6ac`..`b4123fe`, Epic `NEU-146` DONE): Postgres/SQLite `CouncilStore`, Streamable HTTP Robinhood MCP, 3-agent CLI deliberation, Discussion Board UI (`127.0.0.1:33107`), systemd/Tailscale/Compose deploy assets.
- **v3 Slice 1A (`NEU-188`, review `NEU-198` APPROVED, merged `bae31ce`)**: Dynamic Hedge Fund Desk Registry & Provider Pool Router (`src/desks/`, `tests/test_desks.py`; `224 passed` non-legacy suite).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (immutable `COUNCIL.md` hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/desks/{registry,router}.py`: `DeskSpec`, `DeskRegistry` (4 core desks: `macro_catalyst`, `quant_technicals`, `fundamental_balance_sheet`, `risk_red_team`; 3 dynamic specialists: `options_structure`, `strategy_designer`, `sector_specialist`), `ProviderPoolRouter` (diversity-first daily rotation, health/cooldown tracking, isolated same-provider subagent failover), `DeskRunRecord`, `ProviderHealth`, `build_isolated_desk_prompt`, `classify_failure`.
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, Postgres `trading_council` schema / SQLite).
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
- `NEU-199` (`todo`): Harden `src/desks/router.py` edge cases from `NEU-198` (subset-pool `KeyError`, non-finite `cooldown_seconds`, hyphenated `desk_id` normalization).
- `scheduler.py:456` imports `neuros.runtime.ApprovalRejected` directly instead of `workflows/_neuros_compat.py` (causes 2 failures in `test_scheduler.py` without `neuros` pkg); fix in v3 Slice 7 (`NEU-197`).

## 5. Active / Next Milestone — Trading Council v3 (`NEU-187`)
- **In Review (`NeurOs Reviewer`):** `NEU-200` (review of `NEU-189` Slice 2A: `src/connectors/robinhood_mcp.py` 12 read-only helpers, `feat/v3-rh-research-helpers`).
- **Active (`in_progress`):** `NEU-190` (Slice 3: `src/council_store.py` v3 schema).
- **Queued (`todo`, disjoint):** `NEU-199` (`src/desks/router.py` hardening) & `NEU-192` (Slice 4A: `src/deliberation/ic_models.py`).
- **Backlog:** `NEU-191` (Slice 2B `src/research/`), `NEU-193` (Slice 6A Web API), `NEU-194` (Slice 4B `ic_engine.py`), `NEU-195` (Slice 6B UI), `NEU-196` (Slice 5 auto-exec), `NEU-197` (Slice 7 DBOS schedules + E2E).
