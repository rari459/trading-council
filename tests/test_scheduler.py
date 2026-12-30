"""Tests for the live DBOS cron scheduler runner and Docker Compose service."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

import scheduler

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST_PATH = REPO_ROOT / "neuros.yaml"
COMPOSE_PATH = REPO_ROOT / "deploy" / "docker-compose.trading-council.yaml"


class TestManifestLoading:
    def test_loads_all_five_scheduled_workflows(self):
        app_name, specs = scheduler.load_manifest_schedules(MANIFEST_PATH)
        assert app_name == "trading-council"
        by_name = {s.name: s for s in specs}
        assert set(by_name.keys()) == {
            "daily-ic-origination",
            "reconciliation-audit",
            "daily-council-pass",
            "twice-weekly-report",
            "exit-coverage-check",
        }
        assert by_name["daily-ic-origination"].schedule == "0 7 * * 1-5"
        assert by_name["reconciliation-audit"].schedule == "45 * * * *"
        assert by_name["daily-council-pass"].schedule == "31 10 * * 1-5"
        assert by_name["twice-weekly-report"].schedule == "52 5 * * 1,4"
        assert by_name["exit-coverage-check"].schedule == "50 12 * * 1-5"
        for spec in specs:
            assert spec.timezone == "America/Los_Angeles"
            assert spec.on_missed == "skip"
            assert spec.automatic_backfill is False
            fn = scheduler.resolve_entrypoint(spec.entrypoint)
            assert callable(fn)

    def test_rejects_invalid_cron_expression(self, tmp_path: Path):
        bad_manifest = tmp_path / "neuros.yaml"
        bad_manifest.write_text(
            yaml.safe_dump(
                {
                    "neuros": "0.1",
                    "name": "bad-cron",
                    "goal": "test",
                    "workflows": {
                        "broken": {
                            "run": "python run.py exit-coverage-check",
                            "entrypoint": "workflows.exit_coverage_check:run_exit_coverage_check",
                            "level": 2,
                            "schedule": "not a cron",
                            "timezone": "America/Los_Angeles",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="invalid cron"):
            scheduler.load_manifest_schedules(bad_manifest)

    def test_rejects_invalid_timezone(self, tmp_path: Path):
        bad_manifest = tmp_path / "neuros.yaml"
        bad_manifest.write_text(
            yaml.safe_dump(
                {
                    "neuros": "0.1",
                    "name": "bad-tz",
                    "goal": "test",
                    "workflows": {
                        "broken": {
                            "run": "python run.py exit-coverage-check",
                            "entrypoint": "workflows.exit_coverage_check:run_exit_coverage_check",
                            "level": 2,
                            "schedule": "45 * * * *",
                            "timezone": "Mars/Olympus_Mons",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="invalid timezone"):
            scheduler.load_manifest_schedules(bad_manifest)


class TestDatabaseUrlResolution:
    def test_precedence_and_postgres_normalization(self):
        env = {
            "DATABASE_URL": "postgres://u:p@db:5432/from_database_url",
            "NEUROS_DBOS_DATABASE_URL": "postgres://u:p@db:5432/from_neuros_dbos_database_url",
            "NEUROS_DBOS_URL": "postgres://u:p@db:5432/from_neuros_dbos_url",
        }
        assert (
            scheduler.resolve_database_url(env=env)
            == "postgresql://u:p@db:5432/from_neuros_dbos_url"
        )
        assert (
            scheduler.resolve_database_url(
                explicit_url="postgres://u:p@db:5432/explicit", env=env
            )
            == "postgresql://u:p@db:5432/explicit"
        )
        env.pop("NEUROS_DBOS_URL")
        assert (
            scheduler.resolve_database_url(env=env)
            == "postgresql://u:p@db:5432/from_neuros_dbos_database_url"
        )
        env.pop("NEUROS_DBOS_DATABASE_URL")
        assert (
            scheduler.resolve_database_url(env=env)
            == "postgresql://u:p@db:5432/from_database_url"
        )
        assert scheduler.resolve_database_url(env={}) is None

    def test_redact_db_url_masks_password(self):
        raw = "postgresql://paperclip:supersecret123@db:5432/neuros"
        redacted = scheduler.redact_db_url(raw)
        assert redacted == "postgresql://paperclip:***@db:5432/neuros"
        assert "supersecret123" not in redacted
        assert scheduler.redact_db_url("sqlite:///tmp/test.sqlite") == "sqlite:///tmp/test.sqlite"
        assert scheduler.redact_db_url(None) is None

    def test_once_and_live_require_database_url(self, monkeypatch):
        for var in scheduler.DB_URL_ENV_VARS:
            monkeypatch.delenv(var, raising=False)
        with pytest.raises(RuntimeError, match="Database URL required"):
            scheduler.run_once(manifest_path=MANIFEST_PATH)
        with pytest.raises(RuntimeError, match="Database URL required"):
            scheduler.run_scheduler(manifest_path=MANIFEST_PATH)


class TestDryRunMode:
    def test_dry_run_summary_reports_all_five_workflows_and_redacts_url(self):
        fixed_now = datetime(2026, 12, 19, 14, 0, 0, tzinfo=timezone.utc)
        report = scheduler.dry_run_summary(
            manifest_path=MANIFEST_PATH,
            database_url="postgresql://paperclip:topsecret@db:5432/neuros",
            now=fixed_now,
        )
        assert report["mode"] == "dry_run"
        assert report["ok"] is True
        assert report["workflow_count"] == 5
        assert report["missing_required_workflows"] == []
        assert report["database_url"] == "postgresql://paperclip:***@db:5432/neuros"
        assert "topsecret" not in json.dumps(report)
        names = [w["name"] for w in report["workflows"]]
        assert set(names) == set(scheduler.REQUIRED_WORKFLOWS)
        for wf in report["workflows"]:
            assert wf["next_fire_time"]
            assert wf["automatic_backfill"] is False

    def test_cli_dry_run_subprocess(self):
        env = {k: v for k, v in os.environ.items() if k not in scheduler.DB_URL_ENV_VARS}
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scheduler.py"), "--dry-run"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True
        assert payload["workflow_count"] == 5


class TestDBOSOnceAndLiveModes:
    def test_once_registers_all_five_schedules_and_executes_subset(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("NEUROS_OFFLINE", "1")
        db_url = f"sqlite:///{tmp_path / 'dbos_once.sqlite'}"
        report = scheduler.run_once(
            manifest_path=MANIFEST_PATH,
            database_url=db_url,
            workflows=["daily-ic-origination", "exit-coverage-check", "daily-council-pass"],
        )
        assert report["ok"] is True
        assert report["mode"] == "once"

        registered = {s["schedule_name"]: s for s in report["registered_schedules"]}
        assert set(registered.keys()) == set(scheduler.REQUIRED_WORKFLOWS)
        for name, entry in registered.items():
            assert entry["status"] == "ACTIVE"
            assert entry["cron_timezone"] == "America/Los_Angeles"
            assert entry["automatic_backfill"] is False

        assert set(report["results"].keys()) == {
            "daily-ic-origination",
            "exit-coverage-check",
            "daily-council-pass",
        }
        assert report["results"]["daily-ic-origination"]["status"] == "completed"
        assert report["results"]["daily-ic-origination"]["kind"] == "ic-origination"
        assert report["results"]["exit-coverage-check"]["status"] == "completed"
        assert report["results"]["exit-coverage-check"]["kind"] == "alert"
        assert report["results"]["daily-council-pass"]["status"] == "completed"
        assert report["results"]["daily-council-pass"]["kind"] == "council-pass"

    def test_once_cli_runs_all_five_workflows_end_to_end(self, tmp_path: Path):
        db_url = f"sqlite:///{tmp_path / 'dbos_cli_once.sqlite'}"
        env = os.environ.copy()
        env["NEUROS_OFFLINE"] = "1"
        env["NEUROS_DBOS_URL"] = db_url
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scheduler.py"), "--once"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        # Extract the JSON object from stdout (DBOS logs go to stderr/stdout)
        json_start = proc.stdout.index("{")
        payload = json.loads(proc.stdout[json_start:])
        assert payload["ok"] is True
        assert len(payload["registered_schedules"]) == 5
        assert set(payload["results"].keys()) == set(scheduler.REQUIRED_WORKFLOWS)
        for wf_name, res in payload["results"].items():
            assert res["status"] in ("completed", "waiting_approval"), (wf_name, res)

    def test_once_rejects_unknown_workflow(self, tmp_path: Path):
        db_url = f"sqlite:///{tmp_path / 'dbos_unknown.sqlite'}"
        with pytest.raises(ValueError, match="Unknown workflow"):
            scheduler.run_once(
                manifest_path=MANIFEST_PATH,
                database_url=db_url,
                workflows=["nonexistent-workflow"],
            )

    def test_live_scheduler_starts_registers_and_shuts_down_cleanly(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("NEUROS_OFFLINE", "1")
        db_url = f"sqlite:///{tmp_path / 'dbos_live.sqlite'}"
        stop_event = threading.Event()
        timer = threading.Timer(0.5, stop_event.set)
        timer.start()
        try:
            rc = scheduler.run_scheduler(
                manifest_path=MANIFEST_PATH,
                database_url=db_url,
                stop_event=stop_event,
            )
            assert rc == 0
        finally:
            timer.cancel()


class TestHardeningNEU55:
    def test_six_field_cron_next_fire_time_consistent_with_manifest_validation(
        self, tmp_path: Path
    ):
        """6-field DBOS cron (seconds first) must validate and fire correctly."""
        manifest = tmp_path / "neuros.yaml"
        manifest.write_text(
            yaml.safe_dump(
                {
                    "neuros": "0.1",
                    "name": "test-6field",
                    "goal": "test",
                    "workflows": {
                        "my-wf": {
                            "run": "python run.py exit-coverage-check",
                            "entrypoint": "workflows.exit_coverage_check:run_exit_coverage_check",
                            "level": 2,
                            "schedule": "0 45 * * * *",  # 6-field: seconds=0, minute=45
                            "timezone": "America/Los_Angeles",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        _app, specs = scheduler.load_manifest_schedules(manifest)
        assert len(specs) == 1
        spec = specs[0]
        assert spec.schedule == "0 45 * * * *"
        # next_fire_time must not raise and must return a future datetime
        fixed_now = datetime(2026, 12, 19, 14, 0, 0, tzinfo=timezone.utc)
        nft = spec.next_fire_time(fixed_now)
        assert isinstance(nft, datetime)
        assert nft > fixed_now

    def test_workflow_without_once_is_rejected(self):
        """--workflow without --once must exit non-zero."""
        proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scheduler.py"),
                "--dry-run",
                "--workflow",
                "exit-coverage-check",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode != 0
        assert "--workflow is only supported with --once" in proc.stderr

    def test_redact_db_url_preserves_ipv6_brackets(self):
        """Password redaction must keep [::1] brackets in the netloc."""
        raw = "postgresql://user:pw@[::1]:5432/neuros"
        redacted = scheduler.redact_db_url(raw)
        assert redacted == "postgresql://user:***@[::1]:5432/neuros"
        assert "pw" not in redacted
        # Also verify no double-bracket or bracket-stripping
        assert "[::1]" in redacted


class TestDockerComposeSnippet:
    def test_compose_file_valid_and_wired_to_neuros_postgres(self):
        assert COMPOSE_PATH.exists(), f"Missing {COMPOSE_PATH}"
        raw = COMPOSE_PATH.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
        assert isinstance(data, dict)
        svc = data["services"]["trading-council-scheduler"]
        assert svc["command"] == ["python", "scheduler.py"]
        assert svc["depends_on"]["db"]["condition"] == "service_healthy"
        env = svc["environment"]
        assert "@db:5432/neuros" in env["NEUROS_DBOS_URL"]
        assert "@db:5432/neuros" in env["DATABASE_URL"]
        assert "${NEUROS_DB_PASSWORD" in env["NEUROS_DBOS_URL"]
        assert env["TZ"] == "America/Los_Angeles"
        assert svc["healthcheck"]["test"] == ["CMD", "python", "scheduler.py", "--dry-run"]
