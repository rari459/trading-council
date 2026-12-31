"""Live DBOS cron scheduler runner for Trading Council workflows.

Loads ``neuros.yaml``, validates all scheduled workflows, and registers them
with DBOS backed by PostgreSQL (``NEUROS_DBOS_URL`` / ``NEUROS_DBOS_DATABASE_URL``
/ ``DATABASE_URL``).

Usage:
    # Validate manifest, entrypoints, cron expressions & next fire times (no DB):
    python scheduler.py --dry-run

    # Register all 4 schedules in DBOS and trigger a single verification pass:
    NEUROS_DBOS_URL=postgresql://... python scheduler.py --once

    # Trigger only specific workflow(s) in --once mode:
    NEUROS_DBOS_URL=postgresql://... python scheduler.py --once --workflow exit-coverage-check

    # Run as a live DBOS cron scheduler daemon (SIGINT/SIGTERM for clean shutdown):
    NEUROS_DBOS_URL=postgresql://... python scheduler.py
"""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import logging
import math
import os
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import yaml
from croniter import croniter
from dbos import DBOS, DBOSConfig, ScheduleInput

logger = logging.getLogger("trading_council.scheduler")

REQUIRED_WORKFLOWS: tuple[str, ...] = (
    "daily-ic-origination",
    "reconciliation-audit",
    "daily-council-pass",
    "twice-weekly-report",
    "exit-coverage-check",
)

DB_URL_ENV_VARS: tuple[str, ...] = (
    "NEUROS_DBOS_URL",
    "NEUROS_DBOS_DATABASE_URL",
    "DATABASE_URL",
)

DEFAULT_EVENT_POLL_SECONDS: float = 20.0
MIN_EVENT_POLL_SECONDS: float = 1.0
EVENT_POLL_ENV_VAR: str = "TRADING_COUNCIL_EVENT_POLL_SECONDS"


@dataclass(frozen=True)
class ScheduledWorkflowSpec:
    """Normalized schedule specification loaded from ``neuros.yaml``."""

    name: str
    entrypoint: str
    schedule: str
    timezone: str
    on_missed: str = "skip"
    level: int = 2

    @property
    def automatic_backfill(self) -> bool:
        return self.on_missed.lower() in ("backfill", "run")

    def next_fire_time(self, now: datetime | None = None) -> datetime:
        tz = ZoneInfo(self.timezone)
        base = (now or datetime.now(timezone.utc)).astimezone(tz)
        return croniter(self.schedule, base, second_at_beginning=True).get_next(datetime)


def normalize_db_url(raw_url: str) -> str:
    """Normalize ``postgres://`` to ``postgresql://`` for SQLAlchemy/DBOS."""
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


def resolve_database_url(
    explicit_url: str | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Resolve DBOS system database URL from CLI arg or environment variables.

    Precedence: explicit_url > NEUROS_DBOS_URL > NEUROS_DBOS_DATABASE_URL > DATABASE_URL.
    """
    if explicit_url and explicit_url.strip():
        return normalize_db_url(explicit_url)
    source = env if env is not None else os.environ
    for var in DB_URL_ENV_VARS:
        val = source.get(var)
        if val and val.strip():
            return normalize_db_url(val)
    return None


def redact_db_url(url: str | None) -> str | None:
    """Return a log-safe DB URL with any embedded password replaced by ``***``."""
    if not url:
        return None
    parts = urlsplit(url)
    if parts.password is None:
        return url
    user = parts.username or ""
    raw_host = parts.hostname or ""
    host = f"[{raw_host}]" if ":" in raw_host else raw_host
    port = f":{parts.port}" if parts.port else ""
    netloc = f"{user}:***@{host}{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def resolve_entrypoint(entrypoint: str) -> Callable[..., Any]:
    """Import and return the callable referenced by ``module.path:attr``."""
    if ":" not in entrypoint:
        raise ValueError(
            f"Invalid entrypoint '{entrypoint}': expected 'module.path:callable_name'"
        )
    module_name, attr_name = entrypoint.split(":", 1)
    module = importlib.import_module(module_name)
    fn = getattr(module, attr_name, None)
    if fn is None or not callable(fn):
        raise AttributeError(
            f"Entrypoint '{entrypoint}' did not resolve to a callable"
        )
    return fn


def load_manifest_schedules(
    manifest_path: str | Path = "neuros.yaml",
) -> tuple[str, list[ScheduledWorkflowSpec]]:
    """Load and validate scheduled workflows from ``neuros.yaml``.

    Returns ``(app_name, specs)``.
    """
    path = Path(manifest_path)
    if not path.exists():
        raise FileNotFoundError(f"Manifest not found: {path}")

    try:
        from neuros.contracts import validate_manifest

        result = validate_manifest(path)
        if not result.get("ok"):
            errors = "; ".join(result.get("errors") or ["unknown manifest error"])
            raise ValueError(f"Invalid neuros.yaml ({path}): {errors}")
        manifest = result["manifest"]
    except ImportError:
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError(f"Manifest must be a YAML mapping: {path}")

    app_name = str(manifest.get("name") or "trading-council")
    workflows_cfg = manifest.get("workflows")
    if not isinstance(workflows_cfg, dict) or not workflows_cfg:
        raise ValueError(f"Manifest {path} defines no workflows")

    specs: list[ScheduledWorkflowSpec] = []
    for wf_name, cfg in workflows_cfg.items():
        if not isinstance(cfg, dict):
            continue
        cron_expr = cfg.get("schedule")
        if not cron_expr:
            continue
        entrypoint = cfg.get("entrypoint")
        if not entrypoint:
            raise ValueError(
                f"Scheduled workflow '{wf_name}' is missing 'entrypoint' in {path}"
            )
        if not croniter.is_valid(str(cron_expr), second_at_beginning=True):
            raise ValueError(
                f"Workflow '{wf_name}' has invalid cron expression: '{cron_expr}'"
            )
        tz_name = str(cfg.get("timezone") or "UTC")
        try:
            ZoneInfo(tz_name)
        except Exception as exc:
            raise ValueError(
                f"Workflow '{wf_name}' has invalid timezone '{tz_name}': {exc}"
            ) from exc

        specs.append(
            ScheduledWorkflowSpec(
                name=str(wf_name),
                entrypoint=str(entrypoint),
                schedule=str(cron_expr),
                timezone=tz_name,
                on_missed=str(cfg.get("on_missed") or "skip"),
                level=int(cfg.get("level", 2)),
            )
        )

    if not specs:
        raise ValueError(f"Manifest {path} has no scheduled workflows")

    return app_name, specs


def _invoke_workflow_entrypoint(
    entrypoint: str,
    scheduled_time: datetime,
    context: dict[str, Any] | None,
) -> dict[str, Any]:
    """Invoke a NeurOs workflow entrypoint from a DBOS scheduled trigger."""
    ctx = context or {}
    fn = resolve_entrypoint(entrypoint)
    tz_name = str(ctx.get("timezone") or "UTC")
    local_dt = scheduled_time.astimezone(ZoneInfo(tz_name))

    sig = inspect.signature(fn)
    kwargs: dict[str, Any] = {}
    if "run_date" in sig.parameters:
        kwargs["run_date"] = local_dt.date().isoformat()
    for path_key in ("data_json_path", "fills_csv_path", "review_log_path"):
        if path_key in sig.parameters and path_key in ctx and ctx[path_key] is not None:
            kwargs[path_key] = ctx[path_key]

    return fn(**kwargs)


# ---------------------------------------------------------------------------
# DBOS-registered scheduled workflow entrypoints
# ---------------------------------------------------------------------------
# Top-level @DBOS.workflow() functions guarantee stable workflow names across
# process restarts and DBOS crash recovery.


@DBOS.workflow(name="trading-council.daily-ic-origination")
def scheduled_daily_ic_origination(
    scheduled_time: datetime, context: Any = None
) -> dict[str, Any]:
    """DBOS scheduled wrapper for ``daily-ic-origination`` (weekdays 07:00 PT)."""
    ctx = context if isinstance(context, dict) else {}
    entrypoint = ctx.get(
        "entrypoint", "workflows.daily_ic_origination:run_daily_ic_origination"
    )
    return _invoke_workflow_entrypoint(entrypoint, scheduled_time, ctx)


@DBOS.workflow(name="trading-council.reconciliation-audit")
def scheduled_reconciliation_audit(
    scheduled_time: datetime, context: Any = None
) -> dict[str, Any]:
    """DBOS scheduled wrapper for ``reconciliation-audit`` (hourly :45 PT)."""
    ctx = context if isinstance(context, dict) else {}
    entrypoint = ctx.get(
        "entrypoint", "workflows.reconciliation_audit:run_reconciliation_audit"
    )
    return _invoke_workflow_entrypoint(entrypoint, scheduled_time, ctx)


@DBOS.workflow(name="trading-council.daily-council-pass")
def scheduled_daily_council_pass(
    scheduled_time: datetime, context: Any = None
) -> dict[str, Any]:
    """DBOS scheduled wrapper for ``daily-council-pass`` (weekdays 10:31 PT)."""
    ctx = context if isinstance(context, dict) else {}
    entrypoint = ctx.get(
        "entrypoint", "workflows.daily_council_pass:run_daily_council_pass"
    )
    return _invoke_workflow_entrypoint(entrypoint, scheduled_time, ctx)


@DBOS.workflow(name="trading-council.twice-weekly-report")
def scheduled_twice_weekly_report(
    scheduled_time: datetime, context: Any = None
) -> dict[str, Any]:
    """DBOS scheduled wrapper for ``twice-weekly-report`` (Mon/Thu 05:52 PT)."""
    ctx = context if isinstance(context, dict) else {}
    entrypoint = ctx.get(
        "entrypoint", "workflows.twice_weekly_report:run_twice_weekly_report"
    )
    return _invoke_workflow_entrypoint(entrypoint, scheduled_time, ctx)


@DBOS.workflow(name="trading-council.exit-coverage-check")
def scheduled_exit_coverage_check(
    scheduled_time: datetime, context: Any = None
) -> dict[str, Any]:
    """DBOS scheduled wrapper for ``exit-coverage-check`` (weekdays 12:50 PT)."""
    ctx = context if isinstance(context, dict) else {}
    entrypoint = ctx.get(
        "entrypoint", "workflows.exit_coverage_check:run_exit_coverage_check"
    )
    return _invoke_workflow_entrypoint(entrypoint, scheduled_time, ctx)


@DBOS.workflow(name="trading-council.generic-scheduled-workflow")
def scheduled_generic_workflow(
    scheduled_time: datetime, context: Any = None
) -> dict[str, Any]:
    """Fallback DBOS scheduled wrapper for additional manifest workflows."""
    ctx = context if isinstance(context, dict) else {}
    entrypoint = ctx.get("entrypoint")
    if not entrypoint:
        raise ValueError("Missing 'entrypoint' in scheduled workflow context")
    return _invoke_workflow_entrypoint(str(entrypoint), scheduled_time, ctx)


SCHEDULED_WORKFLOW_MAP: dict[str, Callable[..., Any]] = {
    "daily-ic-origination": scheduled_daily_ic_origination,
    "reconciliation-audit": scheduled_reconciliation_audit,
    "daily-council-pass": scheduled_daily_council_pass,
    "twice-weekly-report": scheduled_twice_weekly_report,
    "exit-coverage-check": scheduled_exit_coverage_check,
}


def build_schedule_inputs(
    specs: list[ScheduledWorkflowSpec],
    *,
    context_overrides: dict[str, Any] | None = None,
) -> list[ScheduleInput]:
    """Build DBOS ``ScheduleInput`` entries from manifest schedule specs."""
    inputs: list[ScheduleInput] = []
    for spec in specs:
        workflow_fn = SCHEDULED_WORKFLOW_MAP.get(spec.name, scheduled_generic_workflow)
        ctx: dict[str, Any] = {
            "workflow": spec.name,
            "entrypoint": spec.entrypoint,
            "timezone": spec.timezone,
        }
        if context_overrides:
            ctx.update(context_overrides)
        inputs.append(
            ScheduleInput(
                schedule_name=spec.name,
                workflow_fn=workflow_fn,
                schedule=spec.schedule,
                context=ctx,
                automatic_backfill=spec.automatic_backfill,
                cron_timezone=spec.timezone,
            )
        )
    return inputs


def build_dbos_config(
    app_name: str,
    database_url: str,
    *,
    application_version: str | None = None,
    executor_id: str | None = None,
) -> DBOSConfig:
    """Build a ``DBOSConfig`` dict wired to the configured system database URL."""
    config: DBOSConfig = {
        "name": app_name,
        "system_database_url": normalize_db_url(database_url),
    }
    if application_version:
        config["application_version"] = application_version
    if executor_id:
        config["executor_id"] = executor_id
    return config


def dry_run_summary(
    manifest_path: str | Path = "neuros.yaml",
    database_url: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate manifest, resolve all entrypoints, and return a dry-run report."""
    app_name, specs = load_manifest_schedules(manifest_path)
    workflows_report: list[dict[str, Any]] = []
    for spec in specs:
        fn = resolve_entrypoint(spec.entrypoint)
        dbos_fn = SCHEDULED_WORKFLOW_MAP.get(spec.name, scheduled_generic_workflow)
        next_fire = spec.next_fire_time(now=now)
        workflows_report.append(
            {
                "name": spec.name,
                "entrypoint": spec.entrypoint,
                "resolved_callable": f"{fn.__module__}.{fn.__qualname__}",
                "dbos_workflow": f"{dbos_fn.__module__}.{dbos_fn.__qualname__}",
                "schedule": spec.schedule,
                "timezone": spec.timezone,
                "on_missed": spec.on_missed,
                "automatic_backfill": spec.automatic_backfill,
                "next_fire_time": next_fire.isoformat(),
            }
        )

    found_names = {s.name for s in specs}
    missing_required = [w for w in REQUIRED_WORKFLOWS if w not in found_names]

    return {
        "mode": "dry_run",
        "ok": len(missing_required) == 0,
        "app_name": app_name,
        "manifest": str(manifest_path),
        "database_url": redact_db_url(database_url),
        "workflow_count": len(workflows_report),
        "missing_required_workflows": missing_required,
        "workflows": workflows_report,
    }


def _launch_and_register(
    app_name: str,
    specs: list[ScheduledWorkflowSpec],
    database_url: str,
    *,
    context_overrides: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Initialize DBOS, launch it, and apply all schedules from ``specs``."""
    # Ensure all target workflow modules are imported before DBOS.launch()
    # so any @neuros.workflow()/@DBOS.workflow() functions are registered.
    for spec in specs:
        resolve_entrypoint(spec.entrypoint)

    config = build_dbos_config(
        app_name=app_name,
        database_url=database_url,
        application_version=os.environ.get("NEUROS_APP_VERSION"),
        executor_id=os.environ.get("NEUROS_EXECUTOR_ID"),
    )
    DBOS(config=config)
    DBOS.launch()

    schedule_inputs = build_schedule_inputs(specs, context_overrides=context_overrides)
    DBOS.apply_schedules(schedule_inputs)

    registered = DBOS.list_schedules()
    return [
        {
            "schedule_name": s["schedule_name"],
            "workflow_name": s["workflow_name"],
            "schedule": s["schedule"],
            "cron_timezone": s.get("cron_timezone"),
            "status": s.get("status"),
            "automatic_backfill": s.get("automatic_backfill"),
        }
        for s in registered
    ]


def run_once(
    manifest_path: str | Path = "neuros.yaml",
    database_url: str | None = None,
    workflows: list[str] | None = None,
    *,
    context_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Register all schedules in DBOS, trigger selected workflows once, and shut down."""
    resolved_url = resolve_database_url(database_url)
    if not resolved_url:
        raise RuntimeError(
            "Database URL required for --once mode. Set NEUROS_DBOS_URL, "
            "NEUROS_DBOS_DATABASE_URL, or DATABASE_URL (or pass --db-url)."
        )

    app_name, specs = load_manifest_schedules(manifest_path)
    spec_names = [s.name for s in specs]
    target_names = workflows if workflows else spec_names
    unknown = [w for w in target_names if w not in spec_names]
    if unknown:
        raise ValueError(
            f"Unknown workflow(s): {', '.join(unknown)}. Available: {', '.join(spec_names)}"
        )

    from workflows._neuros_compat import ApprovalRejected

    results: dict[str, dict[str, Any]] = {}
    has_failure = False
    registered: list[dict[str, Any]] = []

    try:
        registered = _launch_and_register(
            app_name,
            specs,
            resolved_url,
            context_overrides=context_overrides,
        )
        for wf_name in target_names:
            try:
                handle = DBOS.trigger_schedule(wf_name)
                output = handle.get_result()
                results[wf_name] = {
                    "status": "completed",
                    "workflow_id": handle.workflow_id,
                    "artifact_id": output.get("id") if isinstance(output, dict) else None,
                    "kind": output.get("kind") if isinstance(output, dict) else None,
                }
            except ApprovalRejected as exc:
                results[wf_name] = {
                    "status": "waiting_approval",
                    "detail": str(exc),
                    "paperclip_issue_id": exc.paperclip_issue_id,
                }
            except Exception as exc:
                has_failure = True
                results[wf_name] = {
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
    finally:
        try:
            DBOS.destroy()
        except Exception:
            pass

    return {
        "mode": "once",
        "ok": not has_failure,
        "app_name": app_name,
        "database_url": redact_db_url(resolved_url),
        "registered_schedules": registered,
        "results": results,
    }


def resolve_event_poll_seconds(
    explicit_seconds: float | None = None,
    env: Mapping[str, str] | None = None,
) -> float:
    """Resolve the background ``thread_events`` poll interval in seconds.

    Precedence: ``explicit_seconds`` > ``TRADING_COUNCIL_EVENT_POLL_SECONDS`` >
    ``DEFAULT_EVENT_POLL_SECONDS`` (20.0).

    Returns ``0.0`` when explicitly disabled (``0``). Any positive value below
    ``MIN_EVENT_POLL_SECONDS`` (1.0) is clamped up to ``MIN_EVENT_POLL_SECONDS``.
    Raises ``ValueError`` for negative, non-finite, boolean, or non-numeric inputs.
    """
    raw: Any = explicit_seconds
    if raw is None:
        source = env if env is not None else os.environ
        env_val = source.get(EVENT_POLL_ENV_VAR)
        if env_val is not None and str(env_val).strip() != "":
            raw = str(env_val).strip()
        else:
            return DEFAULT_EVENT_POLL_SECONDS

    if isinstance(raw, bool):
        raise ValueError(f"Invalid event poll interval: {raw!r}")

    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid event poll interval: {raw!r}") from exc

    if not math.isfinite(value) or value < 0.0:
        raise ValueError(
            f"Event poll interval must be >= 0 (0 to disable), got {raw!r}"
        )

    if value == 0.0:
        return 0.0
    if value < MIN_EVENT_POLL_SECONDS:
        return MIN_EVENT_POLL_SECONDS
    return value


def _build_default_thread_event_dispatcher(
    database_url: str | None = None,
) -> tuple[Any, Any]:
    """Construct a default ``ThreadEventDispatcher`` and its owned ``CouncilStore``."""
    from src.connectors.portfolio_sync import (
        build_account_state_from_snapshot,
        load_portfolio_snapshot,
    )
    from src.connectors.robinhood_mcp import RobinhoodMCPConnector
    from src.council_store import CouncilStore
    from src.deliberation.ic_engine import InvestmentCommitteeEngine
    from src.deliberation.providers import CLIProviderRunner
    from src.deliberation.thread_dispatcher import ThreadEventDispatcher
    from src.desks.registry import DeskRegistry
    from src.desks.router import ProviderPoolRouter
    from src.execution.auto_executor import (
        AutoExecutionPipeline,
        is_live_execution_enabled,
    )
    from src.research.toolkit import ResearchToolkit
    from workflows.daily_council_pass import resolve_db_url

    dsn = resolve_db_url(database_url)
    store = CouncilStore(dsn=dsn)
    try:
        store.init_schema()
        registry = DeskRegistry()
        router = ProviderPoolRouter(
            runner=CLIProviderRunner(),
            registry=registry,
        )
        connector = RobinhoodMCPConnector(
            live_writes_enabled=is_live_execution_enabled()
        )
        toolkit = ResearchToolkit(connector=connector)
        ic_engine = InvestmentCommitteeEngine(
            desk_registry=registry,
            router=router,
            research_toolkit=toolkit,
            store=store,
        )
        auto_executor = AutoExecutionPipeline(
            store=store,
            connector=connector,
        )

        def _load_snapshot() -> dict[str, Any]:
            return load_portfolio_snapshot("data.json", live_sync=False)

        def _load_account_state() -> Any:
            return build_account_state_from_snapshot(_load_snapshot())

        dispatcher = ThreadEventDispatcher(
            store=store,
            ic_engine=ic_engine,
            auto_executor=auto_executor,
            portfolio_snapshot_fn=_load_snapshot,
            account_state_fn=_load_account_state,
        )
        return dispatcher, store
    except Exception:
        store.close()
        raise


def run_thread_event_poll_once(
    dispatcher: Any | None = None,
    *,
    max_events: int = 10,
    database_url: str | None = None,
) -> Any:
    """Drain up to ``max_events`` pending ``thread_events`` via ``ThreadEventDispatcher``.

    Spends 0 LLM tokens when the queue is empty.
    """
    if dispatcher is not None:
        return dispatcher.process_pending_events(max_events=max_events)

    default_dispatcher, owned_store = _build_default_thread_event_dispatcher(
        database_url=database_url
    )
    try:
        return default_dispatcher.process_pending_events(max_events=max_events)
    finally:
        owned_store.close()


def start_thread_event_poller(
    stop_event: threading.Event,
    *,
    interval_seconds: float = DEFAULT_EVENT_POLL_SECONDS,
    poll_fn: Callable[[], Any] | None = None,
) -> threading.Thread:
    """Start a lightweight daemon thread that drains pending ``thread_events``.

    Waits on ``stop_event.wait(timeout=interval_seconds)`` between iterations so
    shutdown is immediate, and catches/logs poll errors without crashing.
    """
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, (int, float))
        or not math.isfinite(float(interval_seconds))
        or float(interval_seconds) <= 0.0
    ):
        raise ValueError(
            f"interval_seconds must be a finite positive number, got {interval_seconds!r}"
        )

    interval = float(interval_seconds)
    active_poll_fn = poll_fn if poll_fn is not None else run_thread_event_poll_once

    def _poll_loop() -> None:
        logger.info("Thread event poller started (interval=%.2fs)", interval)
        while not stop_event.is_set():
            try:
                result = active_poll_fn()
                claimed = getattr(result, "claimed", 0)
                if claimed:
                    logger.info(
                        "Thread event poller processed batch: claimed=%s completed=%s failed=%s desk_calls=%s",
                        claimed,
                        getattr(result, "completed", 0),
                        getattr(result, "failed", 0),
                        getattr(result, "desk_calls", 0),
                    )
            except Exception:
                logger.exception("Thread event poller iteration failed")
            if stop_event.wait(timeout=interval):
                break
        logger.info("Thread event poller stopped")

    thread = threading.Thread(
        target=_poll_loop,
        name="thread-event-poller",
        daemon=True,
    )
    thread.start()
    return thread


def run_scheduler(
    manifest_path: str | Path = "neuros.yaml",
    database_url: str | None = None,
    *,
    stop_event: threading.Event | None = None,
    enable_event_poller: bool = True,
    event_poll_seconds: float | None = None,
    poll_fn: Callable[[], Any] | None = None,
) -> int:
    """Run the live DBOS cron scheduler until SIGINT/SIGTERM (or ``stop_event``)."""
    resolved_url = resolve_database_url(database_url)
    if not resolved_url:
        raise RuntimeError(
            "Database URL required for live scheduler mode. Set NEUROS_DBOS_URL, "
            "NEUROS_DBOS_DATABASE_URL, or DATABASE_URL (or pass --db-url)."
        )

    resolved_poll_seconds = (
        resolve_event_poll_seconds(event_poll_seconds)
        if enable_event_poller
        else 0.0
    )

    app_name, specs = load_manifest_schedules(manifest_path)
    shutdown = stop_event or threading.Event()
    poller_thread: threading.Thread | None = None

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %s; shutting down DBOS scheduler...", signum)
        shutdown.set()

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        registered = _launch_and_register(app_name, specs, resolved_url)
        logger.info(
            "DBOS scheduler active for '%s' (%s) with %d schedule(s): %s",
            app_name,
            redact_db_url(resolved_url),
            len(registered),
            ", ".join(
                f"{r['schedule_name']} [{r['schedule']} {r['cron_timezone']}]"
                for r in registered
            ),
        )
        if enable_event_poller and resolved_poll_seconds > 0.0:
            effective_poll_fn = (
                poll_fn
                if poll_fn is not None
                else lambda: run_thread_event_poll_once(database_url=resolved_url)
            )
            poller_thread = start_thread_event_poller(
                shutdown,
                interval_seconds=resolved_poll_seconds,
                poll_fn=effective_poll_fn,
            )
        while not shutdown.is_set():
            shutdown.wait(timeout=1.0)
    finally:
        shutdown.set()
        if poller_thread is not None:
            poller_thread.join(timeout=5.0)
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)
        try:
            DBOS.destroy()
        except Exception:
            pass

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scheduler.py",
        description="Trading Council live DBOS cron scheduler runner",
    )
    parser.add_argument(
        "--manifest",
        default="neuros.yaml",
        help="Path to neuros.yaml manifest (default: neuros.yaml)",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="Override DBOS system database URL (defaults to NEUROS_DBOS_URL / NEUROS_DBOS_DATABASE_URL / DATABASE_URL)",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate manifest, cron schedules, and entrypoints without connecting to the database",
    )
    mode_group.add_argument(
        "--once",
        action="store_true",
        help="Register all schedules with DBOS, trigger a single verification pass, and exit",
    )
    parser.add_argument(
        "--workflow",
        action="append",
        dest="workflows",
        default=None,
        help="Limit --once execution to specific workflow name(s) (repeatable)",
    )
    parser.add_argument(
        "--event-poll-seconds",
        type=float,
        default=None,
        help=(
            "Background thread_events poll interval in seconds "
            f"(default: {EVENT_POLL_ENV_VAR} or {DEFAULT_EVENT_POLL_SECONDS:g}; "
            f"positive values clamped to >= {MIN_EVENT_POLL_SECONDS:g}; 0 disables)"
        ),
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        help="Python logging level (default: INFO)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.workflows and not args.once:
        parser.error("--workflow is only supported with --once")

    if args.event_poll_seconds is not None:
        try:
            resolve_event_poll_seconds(args.event_poll_seconds)
        except ValueError as exc:
            parser.error(str(exc))

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.dry_run:
        db_url = resolve_database_url(args.db_url)
        report = dry_run_summary(manifest_path=args.manifest, database_url=db_url)
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["ok"] else 1

    if args.once:
        report = run_once(
            manifest_path=args.manifest,
            database_url=args.db_url,
            workflows=args.workflows,
        )
        print(json.dumps(report, indent=2, default=str))
        return 0 if report["ok"] else 1

    return run_scheduler(
        manifest_path=args.manifest,
        database_url=args.db_url,
        event_poll_seconds=args.event_poll_seconds,
    )


if __name__ == "__main__":
    sys.exit(main())
