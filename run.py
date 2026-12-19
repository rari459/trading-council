"""Standalone entry point — works with the NeurOs service off.

Usage:
    python run.py reconciliation-audit [--data data.json] [--fills journal/fills.csv] [--review-log journal/review-log.csv]
    python run.py daily-council-pass [--date YYYY-MM-DD] [--data data.json]
    python run.py twice-weekly-report [--date YYYY-MM-DD] [--fills journal/fills.csv] [--data data.json]
    python run.py exit-coverage-check [--data data.json]
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date


def cmd_reconciliation_audit(data: str, fills: str, review_log: str) -> None:
    from workflows.reconciliation_audit import run_reconciliation_audit

    result = run_reconciliation_audit(
        data_json_path=data,
        fills_csv_path=fills,
        review_log_path=review_log,
    )
    print(json.dumps(result, indent=2, default=str))


def cmd_daily_council_pass(run_date: str, data: str) -> None:
    from workflows.daily_council_pass import run_daily_council_pass

    result = run_daily_council_pass(run_date=run_date, data_json_path=data)
    print(json.dumps(result, indent=2, default=str))


def cmd_twice_weekly_report(run_date: str, fills: str, data: str) -> None:
    from workflows.twice_weekly_report import run_twice_weekly_report

    result = run_twice_weekly_report(
        run_date=run_date,
        fills_csv_path=fills,
        data_json_path=data,
    )
    print(json.dumps(result, indent=2, default=str))


def cmd_exit_coverage_check(data: str) -> None:
    from workflows.exit_coverage_check import run_exit_coverage_check

    result = run_exit_coverage_check(data_json_path=data)
    print(json.dumps(result, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="run.py",
        description="Trading Council NeurOs workflows — standalone runner",
    )
    sub = parser.add_subparsers(dest="command")

    p_recon = sub.add_parser("reconciliation-audit", help="Hourly reconciliation audit")
    p_recon.add_argument("--data", default="data.json")
    p_recon.add_argument("--fills", default="journal/fills.csv")
    p_recon.add_argument("--review-log", default="journal/review-log.csv")

    p_pass = sub.add_parser("daily-council-pass", help="Weekday 10:31 PT council pass")
    p_pass.add_argument("--date", default=date.today().isoformat())
    p_pass.add_argument("--data", default="data.json")

    p_report = sub.add_parser("twice-weekly-report", help="Mon/Thu 05:52 PT strategy report")
    p_report.add_argument("--date", default=date.today().isoformat())
    p_report.add_argument("--fills", default="journal/fills.csv")
    p_report.add_argument("--data", default="data.json")

    p_exit = sub.add_parser("exit-coverage-check", help="Weekday 12:50 PT exit coverage check")
    p_exit.add_argument("--data", default="data.json")

    args = parser.parse_args(argv)

    if args.command == "reconciliation-audit":
        cmd_reconciliation_audit(args.data, args.fills, args.review_log)
        return 0
    if args.command == "daily-council-pass":
        cmd_daily_council_pass(args.date, args.data)
        return 0
    if args.command == "twice-weekly-report":
        cmd_twice_weekly_report(args.date, args.fills, args.data)
        return 0
    if args.command == "exit-coverage-check":
        cmd_exit_coverage_check(args.data)
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
