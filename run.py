"""Standalone entry point — works with the NeurOs service off.

Usage:
    python run.py daily-ic-origination [--date YYYY-MM-DD] [--data data.json] [--live-sync] [--db-url DSN] [--symbols SYM1,SYM2]
    python run.py reconciliation-audit [--data data.json] [--fills journal/fills.csv] [--review-log journal/review-log.csv] [--live-sync]
    python run.py daily-council-pass [--date YYYY-MM-DD] [--data data.json] [--deliberate] [--live-sync] [--execute] [--db-url DSN]
    python run.py deliberate [--date YYYY-MM-DD] [--data data.json] [--live-sync] [--execute] [--db-url DSN]
    python run.py twice-weekly-report [--date YYYY-MM-DD] [--fills journal/fills.csv] [--data data.json] [--live-sync]
    python run.py exit-coverage-check [--data data.json] [--live-sync]
    python run.py serve-ui [--host 127.0.0.1] [--port 33107] [--db-url DSN] [--data data.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date

from workflows.daily_council_pass import DEFAULT_SQLITE_DB_URL, resolve_db_url


def cmd_daily_ic_origination(
    run_date: str,
    data: str,
    *,
    live_sync: bool = False,
    db_url: str | None = None,
    symbols: list[str] | None = None,
) -> None:
    from workflows.daily_ic_origination import run_daily_ic_origination

    result = run_daily_ic_origination(
        run_date=run_date,
        data_json_path=data,
        symbols=symbols,
        live_sync=live_sync,
        db_url=db_url,
    )
    print(json.dumps(result, indent=2, default=str))


def cmd_reconciliation_audit(
    data: str,
    fills: str,
    review_log: str,
    *,
    live_sync: bool = False,
) -> None:
    from workflows.reconciliation_audit import run_reconciliation_audit

    result = run_reconciliation_audit(
        data_json_path=data,
        fills_csv_path=fills,
        review_log_path=review_log,
        live_sync=live_sync,
    )
    print(json.dumps(result, indent=2, default=str))


def cmd_daily_council_pass(
    run_date: str,
    data: str,
    *,
    deliberate: bool = False,
    live_sync: bool = False,
    execute_live: bool = False,
    db_url: str | None = None,
    trigger_source: str = "daily-council-pass",
) -> None:
    from workflows.daily_council_pass import run_daily_council_pass

    result = run_daily_council_pass(
        run_date=run_date,
        data_json_path=data,
        deliberate=deliberate,
        live_sync=live_sync,
        execute_live=execute_live,
        db_url=resolve_db_url(db_url) if deliberate else db_url,
        trigger_source=trigger_source,
    )
    print(json.dumps(result, indent=2, default=str))


def cmd_twice_weekly_report(
    run_date: str,
    fills: str,
    data: str,
    *,
    live_sync: bool = False,
) -> None:
    from workflows.twice_weekly_report import run_twice_weekly_report

    result = run_twice_weekly_report(
        run_date=run_date,
        fills_csv_path=fills,
        data_json_path=data,
        live_sync=live_sync,
    )
    print(json.dumps(result, indent=2, default=str))


def cmd_exit_coverage_check(data: str, *, live_sync: bool = False) -> None:
    from workflows.exit_coverage_check import run_exit_coverage_check

    result = run_exit_coverage_check(data_json_path=data, live_sync=live_sync)
    print(json.dumps(result, indent=2, default=str))


def cmd_serve_ui(
    host: str,
    port: int,
    db_url: str | None,
    data: str,
    *,
    live_sync: bool = False,
) -> int:
    resolved_db = resolve_db_url(db_url)
    try:
        from src.web import server as web_server
    except ImportError as exc:
        print(
            f"Discussion Board Web UI (src.web.server) is not available yet: {exc}",
            file=sys.stderr,
        )
        return 2

    create_server = getattr(web_server, "create_server", None)
    if create_server is None:
        print(
            "src.web.server does not expose a create_server() entrypoint.",
            file=sys.stderr,
        )
        return 2

    from workflows.daily_council_pass import run_daily_council_pass

    def _trigger_session(
        *,
        store: object,
        dry_run: bool = True,
        trigger_source: str = "web_ui",
        run_date: str | None = None,
    ) -> str:
        _ = dry_run  # Web UI triggers always stay in dry-run mode (never live writes).
        rec = run_daily_council_pass(
            run_date=run_date,
            data_json_path=data,
            deliberate=True,
            live_sync=live_sync,
            execute_live=False,
            store=store,
            trigger_source=trigger_source,
        )
        return str(rec["content"]["session_id"])

    server = create_server(
        host=host,
        port=port,
        db_url=resolved_db,
        trigger_fn=_trigger_session,
    )
    bound_host, bound_port = server.server_address[:2]
    print(f"Trading Council Discussion Board listening on http://{bound_host}:{bound_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        coordinator = getattr(server, "trigger_coordinator", None)
        if coordinator is not None and hasattr(coordinator, "wait_for_idle"):
            coordinator.wait_for_idle(timeout=5.0)
        server.store.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run.py",
        description="Trading Council NeurOs workflows — standalone runner",
    )
    sub = parser.add_subparsers(dest="command")

    p_orig = sub.add_parser(
        "daily-ic-origination",
        help="Weekday 07:00 PT Stage 1 Daily IC Origination",
    )
    p_orig.add_argument("--date", default=date.today().isoformat())
    p_orig.add_argument("--data", default="data.json")
    p_orig.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP before origination",
    )
    p_orig.add_argument(
        "--db-url",
        default=None,
        help="CouncilStore DSN (defaults to NEUROS_DBOS_URL / DATABASE_URL / sqlite:///journal/council.db)",
    )
    p_orig.add_argument(
        "--symbols",
        default=None,
        help="Optional comma-separated ticker symbols to prioritize for origination",
    )

    p_recon = sub.add_parser("reconciliation-audit", help="Hourly reconciliation audit")
    p_recon.add_argument("--data", default="data.json")
    p_recon.add_argument("--fills", default="journal/fills.csv")
    p_recon.add_argument("--review-log", default="journal/review-log.csv")
    p_recon.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP before reconciling",
    )

    p_pass = sub.add_parser("daily-council-pass", help="Weekday 10:31 PT council pass")
    p_pass.add_argument("--date", default=date.today().isoformat())
    p_pass.add_argument("--data", default="data.json")
    p_pass.add_argument(
        "--deliberate",
        action="store_true",
        default=False,
        help="Run 3-round DeliberationEngine (gemini/codex/claude) and persist to CouncilStore",
    )
    p_pass.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP before deliberation",
    )
    p_pass.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Opt-in live Robinhood order placement (default: dry-run review only)",
    )
    p_pass.add_argument(
        "--db-url",
        default=None,
        help="CouncilStore DSN (defaults to NEUROS_DBOS_URL / DATABASE_URL / sqlite:///journal/council.db)",
    )

    p_delib = sub.add_parser(
        "deliberate",
        help="Run a 3-round Trading Council deliberation session (dry-run by default)",
    )
    p_delib.add_argument("--date", default=date.today().isoformat())
    p_delib.add_argument("--data", default="data.json")
    p_delib.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP before deliberation",
    )
    p_delib.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Opt-in live Robinhood order placement (default: dry-run review only)",
    )
    p_delib.add_argument(
        "--db-url",
        default=None,
        help="CouncilStore DSN (defaults to NEUROS_DBOS_URL / DATABASE_URL / sqlite:///journal/council.db)",
    )

    p_report = sub.add_parser("twice-weekly-report", help="Mon/Thu 05:52 PT strategy report")
    p_report.add_argument("--date", default=date.today().isoformat())
    p_report.add_argument("--fills", default="journal/fills.csv")
    p_report.add_argument("--data", default="data.json")
    p_report.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP before reporting",
    )

    p_exit = sub.add_parser("exit-coverage-check", help="Weekday 12:50 PT exit coverage check")
    p_exit.add_argument("--data", default="data.json")
    p_exit.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP before checking exit coverage",
    )

    p_ui = sub.add_parser("serve-ui", help="Start the Trading Council Discussion Board Web UI")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=33107)
    p_ui.add_argument(
        "--db-url",
        default=None,
        help="CouncilStore DSN (defaults to NEUROS_DBOS_URL / DATABASE_URL / sqlite:///journal/council.db)",
    )
    p_ui.add_argument("--data", default="data.json")
    p_ui.add_argument(
        "--live-sync",
        action="store_true",
        default=False,
        help="Refresh account/positions from Robinhood MCP on UI-triggered sessions",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "daily-ic-origination":
        parsed_symbols = (
            [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
            if args.symbols
            else None
        )
        cmd_daily_ic_origination(
            args.date,
            args.data,
            live_sync=args.live_sync,
            db_url=args.db_url,
            symbols=parsed_symbols,
        )
        return 0
    if args.command == "reconciliation-audit":
        cmd_reconciliation_audit(
            args.data,
            args.fills,
            args.review_log,
            live_sync=args.live_sync,
        )
        return 0
    if args.command == "daily-council-pass":
        cmd_daily_council_pass(
            args.date,
            args.data,
            deliberate=args.deliberate,
            live_sync=args.live_sync,
            execute_live=args.execute,
            db_url=args.db_url,
        )
        return 0
    if args.command == "deliberate":
        cmd_daily_council_pass(
            args.date,
            args.data,
            deliberate=True,
            live_sync=args.live_sync,
            execute_live=args.execute,
            db_url=args.db_url,
            trigger_source="cli-deliberate",
        )
        return 0
    if args.command == "twice-weekly-report":
        cmd_twice_weekly_report(
            args.date,
            args.fills,
            args.data,
            live_sync=args.live_sync,
        )
        return 0
    if args.command == "exit-coverage-check":
        cmd_exit_coverage_check(args.data, live_sync=args.live_sync)
        return 0
    if args.command == "serve-ui":
        return cmd_serve_ui(
            args.host,
            args.port,
            args.db_url,
            args.data,
            live_sync=args.live_sync,
        )

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
