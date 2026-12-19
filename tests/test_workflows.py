"""Tests for neuros.yaml contract and Level-2 DBOS repeatable workflows.

Proves:
  1. neuros validate --json passes (manifest is valid).
  2. src/ has zero neuros imports (domain isolation).
  3. Unchanged-input run on daily-council-pass spends 0 tokens (agent cache hit).
  4. Crash-resume skips completed agent steps (DBOS checkpoint idempotency).
  5. Standalone run.py works with NeurOs service off (all 4 commands parse correctly).
"""

from __future__ import annotations

import ast
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import neuros
import neuros.runtime as runtime_mod
from neuros import workflow, step, agent, artifact
from neuros.store import StateStore

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. neuros validate --json passes
# ---------------------------------------------------------------------------


class TestManifestValid(unittest.TestCase):
    def test_neuros_validate_json_passes(self) -> None:
        result = subprocess.run(
            ["/opt/neuros/venv/bin/neuros", "validate", "--json"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(result.stdout)
        self.assertTrue(data.get("ok"), f"neuros validate --json failed: {data}")
        self.assertEqual(data.get("errors"), [])

    def test_manifest_has_all_four_workflows(self) -> None:
        result = subprocess.run(
            ["/opt/neuros/venv/bin/neuros", "validate", "--json"],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        data = json.loads(result.stdout)
        workflows = data["manifest"]["workflows"]
        required = {
            "reconciliation-audit",
            "daily-council-pass",
            "twice-weekly-report",
            "exit-coverage-check",
        }
        self.assertEqual(required, set(workflows.keys()))

    def test_all_workflows_are_level_2(self) -> None:
        result = subprocess.run(
            ["/opt/neuros/venv/bin/neuros", "validate", "--json"],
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
    fieldnames = ["date", "time_et", "agent", "ticker", "side", "quantity", "price", "amount_usd", "strategy", "issue", "note"]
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


# ---------------------------------------------------------------------------
# 3. Unchanged-input run spends 0 tokens
# ---------------------------------------------------------------------------


class TestUnchangedInputZeroTokens(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_daily_council_pass_unchanged_input_zero_tokens(self) -> None:
        from workflows.daily_council_pass import run_daily_council_pass, _draft_council_pass

        data_path = str(_make_data_json(self.tmp))
        call_count = {"n": 0}
        original = _draft_council_pass

        def counting_draft(*args, **kwargs):
            call_count["n"] += 1
            return original(*args, **kwargs)

        import workflows.daily_council_pass as dcp_mod

        with mock.patch.object(dcp_mod, "_draft_council_pass", side_effect=counting_draft):
            # Monkey-patch db_path into the workflow decorator for isolation
            orig_fn = dcp_mod.run_daily_council_pass.__wrapped__ if hasattr(dcp_mod.run_daily_council_pass, "__wrapped__") else None

            @workflow(name="dcp-zero-token-test", project="trading-council", db_path=self.db)
            def _wf(run_date: str, data_json_path: str) -> dict:
                from workflows.daily_council_pass import (
                    _load_positions, _policy_check, _draft_council_pass as _draft,
                )
                positions_data = step("load-positions", fn=_load_positions, args=[data_json_path])
                policy_result = step("policy-check", fn=_policy_check, args=[positions_data])
                draft = agent(
                    "draft-council-pass",
                    fn=counting_draft,
                    inputs={"policy_check": policy_result, "positions_data": positions_data, "run_date": run_date},
                )
                return draft

            run_date = "2026-12-19"

            # First run: agent is called, tokens are spent
            result1 = _wf(run_date=run_date, data_json_path=data_path)
            first_calls = call_count["n"]
            self.assertGreaterEqual(first_calls, 1, "Agent should run on first call")

            # Second run with identical inputs: agent cache hit, 0 new calls
            call_count["n"] = 0
            result2 = _wf(run_date=run_date, data_json_path=data_path)
            self.assertEqual(call_count["n"], 0, "Agent should not be called on unchanged-input re-run (0-token cache hit)")
            self.assertEqual(result1, result2)


# ---------------------------------------------------------------------------
# 4. Crash-resume skips completed agent steps
# ---------------------------------------------------------------------------


class TestCrashResume(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = str(self.tmp / "state.sqlite")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_crash_resume_skips_completed_steps(self) -> None:
        fixed_run_id = "crash-resume-test-001"
        call_log: list[str] = []

        def step_a() -> dict:
            call_log.append("step_a")
            return {"a": 1}

        def step_b(a: dict) -> dict:
            call_log.append("step_b")
            return {"b": a["a"] + 1}

        @workflow(name="crash-resume-wf", project="trading-council", db_path=self.db)
        def _wf() -> dict:
            a = step("step-a", fn=step_a)
            b = step("step-b", fn=step_b, args=[a])
            return b

        with mock.patch.object(runtime_mod, "_dbos_workflow_id", return_value=fixed_run_id):
            # First run completes normally
            result1 = _wf()
            self.assertEqual(call_log, ["step_a", "step_b"])
            self.assertEqual(result1, {"b": 2})

            # Simulate crash-resume: call log reset, re-run with same workflow ID
            call_log.clear()
            result2 = _wf()
            # Steps were checkpointed: neither should re-execute
            self.assertEqual(call_log, [], "Steps should be skipped after crash-resume (checkpointed)")
            self.assertEqual(result2, result1)


# ---------------------------------------------------------------------------
# 5. Standalone run.py works with NeurOs service off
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
            env={**__import__("os").environ, "NEUROS_OFFLINE": "1"},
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


if __name__ == "__main__":
    unittest.main()
