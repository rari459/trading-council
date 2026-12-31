"""Tests for neuros.yaml contract and Level-2 DBOS repeatable workflows.

Proves:
  1. neuros validate --json passes (manifest is valid).
  2. src/ has zero neuros imports (domain isolation).
  3. Unchanged-input run on the real daily-council-pass workflow spends 0 tokens.
  4. Crash-resume skips completed neuros.agent steps after a mid-workflow crash.
  5. Standalone run.py works with NeurOs service off on both fixture and real repo files.
  6. reconciliation-audit triggers neuros.approval on discrepancy or hard-limit breach.
  7. exit-coverage-check surfaces stop breaches (explicit & data.json plan), <21 DTE
     long options, and kill-switch (half_size / stop_new_trades) alerts.
"""

from __future__ import annotations

import ast
import csv
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import neuros.runtime as runtime_mod
from neuros import agent, step, workflow
from neuros.runtime import ApprovalRejected
from neuros.store import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. neuros validate --json passes
# ---------------------------------------------------------------------------


class TestManifestValid(unittest.TestCase):
    def test_neuros_validate_json_passes(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "neuros.cli", "validate", "--json"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(result.stdout)
        self.assertTrue(data.get("ok"), f"neuros validate --json failed: {data}")
        self.assertEqual(data.get("errors"), [])

    def test_manifest_has_all_four_workflows(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "neuros.cli", "validate", "--json"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(result.stdout)
        workflows = data["manifest"]["workflows"]
        required = {
            "daily-ic-origination",
            "reconciliation-audit",
            "daily-council-pass",
            "twice-weekly-report",
            "exit-coverage-check",
        }
        self.assertGreaterEqual(len(workflows), 5)
        self.assertTrue(
            required.issubset(set(workflows.keys())),
            f"Missing required workflows: {sorted(required - set(workflows.keys()))}",
        )

    def test_all_workflows_are_level_2(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "neuros.cli", "validate", "--json"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(result.stdout)
        for name, wf in data["manifest"]["workflows"].items():
            self.assertEqual(wf.get("level"), 2, f"{name} should be level 2")


# ---------------------------------------------------------------------------
# 2. src/ has zero neuros imports
# ---------------------------------------------------------------------------


class TestSrcNeurosIsolation(unittest.TestCase):
    def test_zero_neuros_imports_in_src(self) -> None:
        src_dir = REPO_ROOT / "src"
        py_files = list(src_dir.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 1, "src/ should have at least one .py file")
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            alias.name.startswith("neuros"),
                            f"{path} imports neuros: {alias.name}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    self.assertFalse(
                        mod.startswith("neuros"),
                        f"{path} imports from neuros: {mod}",
                    )


# ---------------------------------------------------------------------------
# Shared test fixtures
# ---------------------------------------------------------------------------


def _make_data_json(tmp_path: Path, **overrides) -> Path:
    data = {
        "account": {"equity": 950.0},
        "positions": [],
        "closed": [],
        "trades": [],
        "strategies": [],
        **overrides,
    }
    p = tmp_path / "data.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def _make_fills_csv(tmp_path: Path, rows: list[dict] | None = None) -> Path:
    p = tmp_path / "fills.csv"
    fieldnames = [
        "date", "time_et", "agent", "ticker", "side",
        "quantity", "price", "amount_usd", "strategy", "issue", "note",
    ]
    with open(p, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in (rows or []):
            writer.writerow(row)
    return p


def _make_review_log(tmp_path: Path) -> Path:
    p = tmp_path / "review-log.csv"
    fieldnames = ["date", "area", "owner", "finding", "cause", "fix", "status", "evidence"]
    with open(p, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
    return p


def _isolated_store_factory(db_path: str):
    """Return a StateStore factory that ignores the default path and uses db_path."""
    real_store_cls = StateStore

    def _factory(_path: str | None = None) -> StateStore:
        return real_store_cls(db_path)

    return _factory


# ---------------------------------------------------------------------------
# 3. Unchanged-input run on real daily-council-pass spends 0 tokens
# ---------------------------------------------------------------------------


class TestUnchangedInputZeroTokens(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_daily_council_pass_unchanged_input_zero_tokens(self) -> None:
        import workflows.daily_council_pass as dcp_mod

        data_path = str(_make_data_json(self.tmp))
        call_count = {"n": 0}
        original_draft = dcp_mod._draft_council_pass

        def counting_draft(*args, **kwargs):
            call_count["n"] += 1
            return original_draft(*args, **kwargs)

        run_date = "2026-12-19"

        with (
            mock.patch.dict(os.environ, {"NEUROS_OFFLINE": "1"}),
            mock.patch.object(runtime_mod, "StateStore", side_effect=_isolated_store_factory(self.db)),
            mock.patch.object(dcp_mod, "_draft_council_pass", side_effect=counting_draft),
        ):
            # First run: actual run_daily_council_pass calls _draft_council_pass and spends tokens
            rec1 = dcp_mod.run_daily_council_pass(run_date=run_date, data_json_path=data_path)
            self.assertEqual(call_count["n"], 1, "Agent should run once on first call")

            store = StateStore(self.db)
            tokens_run1 = store.get_run_tokens(rec1["run_id"])
            self.assertGreater(tokens_run1, 0, "First run must spend > 0 tokens")

            # Second run with identical inputs: agent cache hit, 0 new calls, 0 tokens
            call_count["n"] = 0
            rec2 = dcp_mod.run_daily_council_pass(run_date=run_date, data_json_path=data_path)
            self.assertEqual(
                call_count["n"],
                0,
                "Agent should not be called on unchanged-input re-run (0-token cache hit)",
            )
            tokens_run2 = store.get_run_tokens(rec2["run_id"])
            self.assertEqual(tokens_run2, 0, "Second run with identical inputs must spend 0 tokens")
            self.assertEqual(rec1["content"], rec2["content"])


# ---------------------------------------------------------------------------
# 4. Crash-resume skips completed neuros.agent step after mid-workflow crash
# ---------------------------------------------------------------------------


class TestCrashResume(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_crash_resume_skips_completed_steps(self) -> None:
        fixed_run_id = "crash-resume-agent-001"
        call_log: list[str] = []
        crash_state = {"should_fail": True}

        def agent_draft(topic: str) -> tuple[dict, int]:
            call_log.append("agent_draft")
            return ({"topic": topic, "draft": f"Draft for {topic}"}, 42)

        def post_crash_step(draft: dict) -> dict:
            call_log.append("post_crash_step")
            if crash_state["should_fail"]:
                raise RuntimeError("simulated mid-workflow crash")
            return {"final": draft["draft"], "completed": True}

        @workflow(name="crash-resume-agent-wf", project="trading-council", db_path=self.db)
        def _wf(topic: str) -> dict:
            # cache=False ensures resume skips via run-level step checkpoint, not input cache
            draft = agent(
                "draft-step",
                fn=agent_draft,
                inputs={"topic": topic},
                cache=False,
            )
            return step("post-crash-step", fn=post_crash_step, args=[draft])

        with (
            mock.patch.dict(os.environ, {"NEUROS_OFFLINE": "1"}),
            mock.patch.object(runtime_mod, "_dbos_workflow_id", return_value=fixed_run_id),
        ):
            # First run: agent completes, then post-crash step raises
            with self.assertRaisesRegex(RuntimeError, "simulated mid-workflow crash"):
                _wf(topic="council-pass")
            self.assertEqual(call_log, ["agent_draft", "post_crash_step"])

            # Resume with same workflow ID after crash is resolved
            call_log.clear()
            crash_state["should_fail"] = False
            result = _wf(topic="council-pass")

            # Completed neuros.agent step MUST NOT re-execute; post-crash step completes
            self.assertEqual(
                call_log,
                ["post_crash_step"],
                "Completed neuros.agent step must be skipped on crash-resume",
            )
            self.assertEqual(result, {"final": "Draft for council-pass", "completed": True})


# ---------------------------------------------------------------------------
# 5. Standalone run.py works with NeurOs service off (fixtures + real repo files)
# ---------------------------------------------------------------------------


class TestStandaloneRunPy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "run.py"), *args],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env={**os.environ, "NEUROS_OFFLINE": "1"},
        )

    def test_reconciliation_audit_runs_standalone(self) -> None:
        data = _make_data_json(self.tmp)
        fills = _make_fills_csv(self.tmp)
        review_log = _make_review_log(self.tmp)
        result = self._run(
            "reconciliation-audit",
            "--data", str(data),
            "--fills", str(fills),
            "--review-log", str(review_log),
        )
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")
        output = json.loads(result.stdout)
        self.assertIn("content", output)

    def test_daily_council_pass_runs_standalone(self) -> None:
        data = _make_data_json(self.tmp)
        result = self._run(
            "daily-council-pass",
            "--date", "2026-12-19",
            "--data", str(data),
        )
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")
        output = json.loads(result.stdout)
        self.assertIn("content", output)

    def test_twice_weekly_report_runs_standalone(self) -> None:
        data = _make_data_json(self.tmp)
        fills = _make_fills_csv(self.tmp)
        result = self._run(
            "twice-weekly-report",
            "--date", "2026-12-19",
            "--fills", str(fills),
            "--data", str(data),
        )
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")
        output = json.loads(result.stdout)
        self.assertIn("content", output)

    def test_exit_coverage_check_runs_standalone(self) -> None:
        data = _make_data_json(self.tmp)
        result = self._run(
            "exit-coverage-check",
            "--data", str(data),
        )
        self.assertEqual(result.returncode, 0, f"stderr: {result.stderr}")
        output = json.loads(result.stdout)
        self.assertIn("content", output)

    def test_run_py_no_args_returns_nonzero(self) -> None:
        result = self._run()
        self.assertEqual(result.returncode, 1)

    def test_all_four_commands_succeed_on_real_repo_files(self) -> None:
        # 1. reconciliation-audit on real data.json, journal/fills.csv, journal/review-log.csv
        r1 = self._run("reconciliation-audit")
        self.assertEqual(r1.returncode, 0, f"reconciliation-audit failed: {r1.stderr}")
        out1 = json.loads(r1.stdout)
        self.assertGreater(
            out1["content"]["limits"]["total_active_risk_usd"],
            0.0,
            "Real data.json Swing position (NVO) should contribute non-zero active risk",
        )

        # 2. daily-council-pass on real data.json
        r2 = self._run("daily-council-pass", "--date", "2026-12-19")
        self.assertEqual(r2.returncode, 0, f"daily-council-pass failed: {r2.stderr}")
        out2 = json.loads(r2.stdout)
        self.assertGreaterEqual(out2["content"]["positions_reviewed"], 1)

        # 3. twice-weekly-report on real journal/fills.csv and data.json
        r3 = self._run("twice-weekly-report", "--date", "2026-12-19")
        self.assertEqual(r3.returncode, 0, f"twice-weekly-report failed: {r3.stderr}")
        out3 = json.loads(r3.stdout)
        self.assertEqual(out3["content"]["status"], "approved")
        strategies = out3["content"]["output"]["strategies"]
        self.assertGreaterEqual(len(strategies), 1)
        sample_strat = next(iter(strategies.values()))
        self.assertIn("sample_size", sample_strat)
        self.assertIn("expectancy", sample_strat)
        self.assertIn("decision", sample_strat)

        # 4. exit-coverage-check on real data.json
        r4 = self._run("exit-coverage-check")
        self.assertEqual(r4.returncode, 0, f"exit-coverage-check failed: {r4.stderr}")
        out4 = json.loads(r4.stdout)
        self.assertEqual(out4["content"]["kill_switch"]["kill_switch_level"], "normal")


# ---------------------------------------------------------------------------
# 6. reconciliation-audit triggers neuros.approval on discrepancy or breach
# ---------------------------------------------------------------------------


class TestReconciliationAuditApproval(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_triggers_approval_on_reconciliation_discrepancy(self) -> None:
        from workflows.reconciliation_audit import run_reconciliation_audit

        # Buy fill for AAPL that is missing from data.json positions & closed trades
        data_path = str(_make_data_json(self.tmp))
        fills_path = str(_make_fills_csv(self.tmp, rows=[{
            "date": "2026-12-18",
            "time_et": "15:50",
            "agent": "Claude",
            "ticker": "AAPL",
            "side": "buy",
            "quantity": "1",
            "price": "200.00",
            "amount_usd": "200.00",
            "strategy": "S1",
            "issue": "#1",
            "note": "Unrecorded fill",
        }]))
        review_log_path = str(_make_review_log(self.tmp))

        fixed_run_id = "recon-discrepancy-001"
        with (
            mock.patch.dict(os.environ, {"NEUROS_OFFLINE": "1"}),
            mock.patch.object(runtime_mod, "StateStore", side_effect=_isolated_store_factory(self.db)),
            mock.patch.object(runtime_mod, "_dbos_workflow_id", return_value=fixed_run_id),
        ):
            with self.assertRaises(ApprovalRejected):
                run_reconciliation_audit(
                    data_json_path=data_path,
                    fills_csv_path=fills_path,
                    review_log_path=review_log_path,
                )

        store = StateStore(self.db)
        approval_rec = store.get_approval(f"{fixed_run_id}:reconciliation-discrepancy")
        self.assertIsNotNone(approval_rec, "Pending approval must be recorded in StateStore")
        self.assertEqual(approval_rec["status"], "pending")

    def test_triggers_approval_on_hard_limit_breach_active_risk(self) -> None:
        from workflows.reconciliation_audit import run_reconciliation_audit

        # Swing sleeve position without risk_usd or stop -> conservative full exposure ($500 > $400 limit)
        data_path = str(_make_data_json(
            self.tmp,
            positions=[{
                "ticker": "NVO",
                "strategy": "S1",
                "sleeve": "Swing",
                "plan": "No stop set",
                "shares": 10,
                "price": 50.0,
                "value": 500.0,
                "cost": 500.0,
            }],
        ))
        fills_path = str(_make_fills_csv(self.tmp))
        review_log_path = str(_make_review_log(self.tmp))

        fixed_run_id = "recon-limit-breach-001"
        with (
            mock.patch.dict(os.environ, {"NEUROS_OFFLINE": "1"}),
            mock.patch.object(runtime_mod, "StateStore", side_effect=_isolated_store_factory(self.db)),
            mock.patch.object(runtime_mod, "_dbos_workflow_id", return_value=fixed_run_id),
        ):
            with self.assertRaises(ApprovalRejected):
                run_reconciliation_audit(
                    data_json_path=data_path,
                    fills_csv_path=fills_path,
                    review_log_path=review_log_path,
                )

        store = StateStore(self.db)
        approval_rec = store.get_approval(f"{fixed_run_id}:reconciliation-discrepancy")
        self.assertIsNotNone(approval_rec)
        self.assertEqual(approval_rec["status"], "pending")


# ---------------------------------------------------------------------------
# 7. exit-coverage-check alerts: stops (explicit & plan), <21 DTE, kill-switch
# ---------------------------------------------------------------------------


class TestExitCoverageCheckAlerts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_exit_check(self, data_path: str) -> dict:
        from workflows.exit_coverage_check import run_exit_coverage_check

        with (
            mock.patch.dict(os.environ, {"NEUROS_OFFLINE": "1"}),
            mock.patch.object(runtime_mod, "StateStore", side_effect=_isolated_store_factory(self.db)),
        ):
            return run_exit_coverage_check(data_json_path=data_path)

    def test_stop_breach_explicit_and_real_data_json_plan(self) -> None:
        data_path = str(_make_data_json(
            self.tmp,
            positions=[
                # Explicit current_price / stop_price breach
                {
                    "ticker": "AMD",
                    "current_price": 120.0,
                    "stop_price": 125.0,
                    "side": "long",
                },
                # Real data.json schema: price + stop parsed from plan
                {
                    "ticker": "NVO",
                    "sleeve": "Swing",
                    "plan": "Stop: close ≤ $38.40 (GTC stop $36.90 resting); target $46.40",
                    "shares": 4,
                    "price": 38.10,
                    "value": 152.40,
                    "cost": 165.50,
                },
                # Long-term thesis review should NOT trigger a stop breach
                {
                    "ticker": "LLY",
                    "sleeve": "Long-term",
                    "plan": "Thesis review at ~$922; Q4 early Feb",
                    "shares": 0.1,
                    "price": 900.0,
                },
            ],
        ))
        rec = self._run_exit_check(data_path)
        content = rec["content"]
        self.assertTrue(content["needs_attention"])
        tickers = {a["ticker"] for a in content["stop_alerts"]}
        self.assertEqual(tickers, {"AMD", "NVO"})
        self.assertEqual(content["alert_count"], 2)

    def test_long_option_dte_under_21_alert(self) -> None:
        data_path = str(_make_data_json(
            self.tmp,
            positions=[
                {
                    "ticker": "SPY",
                    "instrument_type": "long_option",
                    "dte": 14,
                },
                {
                    "ticker": "QQQ",
                    "instrument_type": "long_option",
                    "dte": 30,
                },
            ],
        ))
        rec = self._run_exit_check(data_path)
        content = rec["content"]
        self.assertTrue(content["needs_attention"])
        self.assertEqual(len(content["dte_alerts"]), 1)
        self.assertEqual(content["dte_alerts"][0]["ticker"], "SPY")
        self.assertEqual(content["dte_alerts"][0]["kind"], "dte_breach")

    def test_kill_switch_half_size_alert(self) -> None:
        data_path = str(_make_data_json(self.tmp, account={"equity": 700.0}))
        rec = self._run_exit_check(data_path)
        content = rec["content"]
        self.assertEqual(content["kill_switch"]["kill_switch_level"], "half_size")
        self.assertTrue(content["needs_attention"])

    def test_kill_switch_stop_new_trades_alert(self) -> None:
        data_path = str(_make_data_json(self.tmp, account={"equity": 480.0}))
        rec = self._run_exit_check(data_path)
        content = rec["content"]
        self.assertEqual(content["kill_switch"]["kill_switch_level"], "stop_new_trades")
        self.assertTrue(content["needs_attention"])


if __name__ == "__main__":
    unittest.main()
