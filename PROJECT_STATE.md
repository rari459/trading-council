# PROJECT_STATE.md — Trading Council v3

Canonical 1-page project state owned by NeurOs Lead (strictly <= 80 lines).
Repo: `/paperclip/neuros/trading-council` | Upstream: `rari459/trading-council` | Completed Epic: `NEU-187` (Trading Council v3 DONE)

## 1. Completed Milestones
- **v1 Core Engine & Live DBOS Scheduler** (`df78c1c`, `9f5d4ce`): `src/policy.py`, `src/reconciler.py`, `src/scorer.py`, 4 workflows, `scheduler.py`.
- **v2 Multi-Agent Deliberation, MCP & Web UI** (`5d1d6ac`..`b4123fe`, Epic `NEU-146` DONE): Postgres/SQLite `CouncilStore`, Streamable HTTP Robinhood MCP, 3-agent CLI deliberation, Discussion Board UI (`127.0.0.1:33107`), systemd/Tailscale/Compose deploy assets.
- **v3 Slice 1A (`NEU-188`, review `NEU-198` APPROVED, merged `bae31ce`)**: Dynamic Desk Registry & Provider Pool Router (`src/desks/`, `tests/test_desks.py`; `224 passed`).
- **v3 Slice 2A (`NEU-189`, review `NEU-200` APPROVED, merged `fdbc6bc`)**: 12 read-only Robinhood MCP research helpers (`src/connectors/robinhood_mcp.py`, `tests/test_robinhood_research_helpers.py`; `258 passed`).
- **v3 Slice 3 (`NEU-190`, review `NEU-201` APPROVED, merged `d66afe1`)**: Persistent Multi-Round IC Thread Store (`src/council_store.py`, `tests/test_council_store_v3.py`; 6 v3 tables + CRUD; `266 passed`).
- **v3 Slice 4A (`NEU-192`, review `NEU-202` APPROVED, merged `e9156c7`)**: IC Memo Schemas, Prompts & Consensus State Machine (`src/deliberation/ic_models.py`, `tests/test_ic_models.py`; `287 passed`).
- **v3 Slice 2B (`NEU-191`, review `NEU-204` APPROVED, merged `07f90c3`)**: Deep Research Toolkit & Structured Citations (`src/research/`, `tests/test_research_toolkit.py`; `299 passed`).
- **v3 Slice 6A (`NEU-193`, review `NEU-205` APPROVED, merged `e69effa`)**: Investment Committee Web API Routes (`src/web/server.py`, `tests/test_web_threads_api.py`; `305 passed`).
- **v3 Slice 4B (`NEU-194`, review `NEU-207` APPROVED, merged `9d49169`)**: Multi-Round Investment Committee Engine (`src/deliberation/ic_engine.py`, `tests/test_ic_engine.py`; `313 passed`).
- **v3 Slice 6B (`NEU-195`, review `NEU-209` APPROVED, merged `a7cfdcb`)**: Investment Committee Discussion Board UI (`src/web/static/index.html`, `tests/test_web_ui.py`; `314 passed`).
- **v3 Hardening (`NEU-199`, review `NEU-211` APPROVED, merged `debf3f7`)**: Hardened `src/desks/router.py` subset-pool failover, finite `cooldown_seconds`, and canonical `desk_id` normalization (`tests/test_desks.py`; `324 passed`).
- **v3 Hardening (`NEU-206`, review `NEU-212` APPROVED, merged `d533483`)**: Guarded CIO veto on `EXECUTED` threads (`409 Conflict`, comments still allowed) and added `symbol` filter test coverage (`src/web/server.py`, `tests/test_web_threads_api.py`; `325 passed`).
- **v3 Hardening (`NEU-208`, review `NEU-213` APPROVED, merged `9550136`)**: Hardened `src/deliberation/ic_engine.py` citation filtering (`reply_id is None`), packet citation deduplication, explicit `revision_id` resolution, and fail-closed `MAX_VERSION_NUM` handling (`tests/test_ic_engine.py`; `329 passed`).
- **v3 Hardening (`NEU-210`, review `NEU-214` APPROVED, merged `3390dba`)**: Hardened `src/web/static/index.html` `LIVE FILL` badge gating, `apiFetch()` network error handling + button recovery, and async list/detail race guards (`tests/test_web_ui.py`; `329 passed`).
- **v3 Hardening (`NEU-203`, review `NEU-217` APPROVED, merged `2af5fe3`)**: Hardened `src/deliberation/ic_models.py` (`_validate_citations` null tolerance when `allow_empty=True`, strict `prior_version` range validation in `build_revision_prompt`; `tests/test_ic_models.py`; `332 passed`).
- **v3 Slice 5 (`NEU-196` + safety fixes `NEU-216`, review `NEU-218` APPROVED, merged `06dc5d7`)**: Fail-Closed Auto-Execution Pipeline (`src/execution/auto_executor.py`, `workflows/daily_council_pass.py`, `src/connectors/robinhood_mcp.py`, `tests/test_auto_execution.py`; `353 passed`).
- **v3 Slice 7B (`NEU-219`, review `NEU-220` APPROVED, merged `502fae6`)**: Full v3 E2E Verification Suite (`tests/test_v3_ic_e2e.py`; 9 E2E tests covering desk failover, citations, multi-round `OPEN -> REVISE -> v2 -> APPROVE`, fail-closed auto-execution, Web UI/API, and domain isolation; `362 passed`).
- **v3 Slice 7A (`NEU-197`, review `NEU-221` APPROVED, merged `95ca953`)**: DBOS Durable Schedules & Origination/Post-Mortem Workflows (`workflows/daily_ic_origination.py`, `workflows/twice_weekly_report.py`, `workflows/_neuros_compat.py`, `neuros.yaml`, `scheduler.py`, `run.py`, `tests/test_scheduler.py`, `tests/test_v3_schedules_workflows.py`; full standalone suite `383 passed`).

## 2. Key Modules & Interfaces
- `src/policy.py`: `PolicyEngine.evaluate(OrderIntent, AccountState) -> PolicyDecision` (immutable `COUNCIL.md` hard limits: GOOGL/GOOG ban, $400 active risk, sleeve caps, 15/wk, PDT <=3/5d, kill switch $750/$500, 30d wash sale, options OI>=100 & spread<10%, 21-DTE long options, no naked shorts).
- `src/desks/{registry,router}.py`: `DeskSpec`, `DeskRegistry` (4 core: `macro_catalyst`, `quant_technicals`, `fundamental_balance_sheet`, `risk_red_team`; 3 specialists: `options_structure`, `strategy_designer`, `sector_specialist`), `ProviderPoolRouter` (diversity-first rotation, health/cooldown, isolated same-provider subagent failover).
- `src/connectors/{robinhood_mcp,portfolio_sync}.py`: `JsonRpcMCPTransport`, `RobinhoodMCPConnector` (portfolio/account + fail-closed order execution + 12 read-only research helpers: `get_financials`, `get_equity_fundamentals`, `get_sec_filing_index`, `get_sec_filing_facts`, `get_earnings_calendar`, `get_earnings_results`, `get_equity_historicals`, `get_index_historicals`, `get_equity_quotes`, `get_option_chains`, `run_scan`, `get_politician_trades`), `load_portfolio_snapshot`.
- `src/research/toolkit.py`: `ResearchCitation`, `ResearchPacket` (`format_for_prompt`), `ResearchConnectorProtocol`, `ResearchToolkit` (`gather_fundamental_packet`, `gather_technical_packet`, `gather_options_packet`, `gather_macro_catalyst_packet`, `gather_red_team_packet`, `gather_for_desk`).
- `src/council_store.py`: `CouncilStore` (`from_env()`, `init_schema()`, Postgres `trading_council` schema / SQLite; v2 tables + v3 tables `research_threads`, `memo_revisions`, `thread_replies`, `research_citations`, `desk_runs`, `ic_memory` + CRUD/query APIs).
- `src/deliberation/{providers,engine,ic_models,ic_engine}.py`: `CLIProviderRunner`, `DeliberationEngine`, `TradeProposal`, `CritiqueVote`; v3 IC models (`InvestmentMemo`, `RedTeamReply`, `RoundEvaluation`, anti-spoofing parsers, prompt builders, `evaluate_round_consensus`) + `InvestmentCommitteeEngine` (Stage 1 origination, Stage 2 peer red-team, Stage 3 iterative revision loop up to 3 rounds, failover `desk_runs`, `ic_memory`).
- `src/execution/auto_executor.py`: `is_live_execution_enabled` (`TRADING_COUNCIL_LIVE_EXECUTION=1`, default dry-run), `memo_to_order_intent`, `memo_to_order_params`, `AutoExecutionPipeline`, `AutoExecutionOutcome` (fail-closed `PolicyEngine` + live `agentic_allowed` check + duplicate-order check + `review_*` -> `place_*`, wired into `workflows/daily_council_pass.py`).
- `src/web/{server.py,static/index.html}`: `CouncilWebServer`, `CouncilRequestHandler` (v2 `/api/sessions*` + v3 `/api/threads`, `/api/threads/<id>`, `POST /api/threads/trigger`, `POST /api/threads/<id>/challenge`, isolated `ic_trigger_coordinator`), and v3 IC Research Threads UI (memo v1..v3 diffs, cited peer red-team replies, desk/provider badges, policy/execution receipts, CIO challenge/veto, legacy sessions view).
- `workflows/daily_ic_origination.py`, `workflows/daily_council_pass.py`, `workflows/twice_weekly_report.py` (+ `ic_memory` post-mortems), `workflows/_neuros_compat.py`, `run.py` (`daily-ic-origination` CLI), `scheduler.py` (5 DBOS schedules in `America/Los_Angeles`), `neuros.yaml`.

## 3. Architectural Decisions & Conventions
- **Domain Isolation:** `src/` MUST have zero `neuros` imports.
- **Python Env:** `/opt/neuros/venv/bin/python3` (Python 3.13, `psycopg`, `dbos`, `pytest`). Prefer stdlib.
- **Safety Boundaries:** Zero live brokerage writes in tests (100% mocked transport). All live orders MUST pass `PolicyEngine` -> duplicate check -> `review_*_order` -> `place_*_order`, gated by `TRADING_COUNCIL_LIVE_EXECUTION=1` (default dry-run) and fail-closed on `agentic_allowed=false`.
- **Workflow Branching:** All work in `/paperclip/neuros/trading-council` on isolated feature branches off `main`; every slice requires `NeurOs Reviewer` approval + `pytest` before merge.

## 4. Known Issues / Hardening Follow-ups
- None open. All v3 review hardening items (`NEU-199`, `NEU-203`, `NEU-206`, `NEU-208`, `NEU-210`, `NEU-216`) and legacy `scheduler.py` `ApprovalRejected` compat fix (`NEU-197`) are merged and verified (`383 passed`).

## 5. Active / Next Milestone
- **Trading Council v3 (`NEU-187`) — COMPLETE:** All 7 slices + hardening merged to `main` (`95ca953`), `0` `neuros` imports in `src/`, `src/policy.py` strictly unchanged/fail-closed, `383 passed` in full standalone pytest suite (`--ignore=tests/test_workflows.py`). Ready for next owner-directed milestone or live `neuros-cloud` deployment.
