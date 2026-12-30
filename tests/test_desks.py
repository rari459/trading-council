"""Unit tests for Trading Council v3 Slice 1A: src/desks/ registry & router.

Zero live API/CLI calls; all provider executions use deterministic mock
command executors.
"""

from __future__ import annotations

import ast
import json
import subprocess
from datetime import date
from pathlib import Path
from typing import Sequence

import pytest

from src.deliberation.providers import CLIProviderRunner, SUPPORTED_PROVIDERS
from src.desks import (
    CORE_DESK_IDS,
    SPECIALIST_DESK_IDS,
    DeskRegistry,
    DeskRunRecord,
    DeskSpec,
    ProviderPoolRouter,
    build_isolated_desk_prompt,
    classify_failure,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_provider_from_cmd(cmd: Sequence[str]) -> str:
    binary = Path(cmd[0]).name.lower()
    if binary in ("gemini", "agy"):
        return "gemini"
    if binary == "codex":
        return "codex"
    if binary == "claude":
        return "claude"
    raise AssertionError(f"Unexpected command binary: {cmd}")


def _extract_prompt_from_call(cmd: Sequence[str], stdin_text: str | None) -> str:
    if stdin_text is not None:
        return stdin_text
    if "-p" in cmd:
        idx = list(cmd).index("-p")
        return cmd[idx + 1]
    raise AssertionError(f"Could not extract prompt from cmd={cmd!r}")


# ---------------------------------------------------------------------------
# 1. Desk Registry & Dynamic Specialist Selection
# ---------------------------------------------------------------------------


def test_default_registry_core_and_specialist_desks() -> None:
    registry = DeskRegistry()

    core = registry.list_core_desks()
    specialists = registry.list_specialist_desks()

    assert tuple(d.desk_id for d in core) == CORE_DESK_IDS
    assert tuple(d.desk_id for d in specialists) == SPECIALIST_DESK_IDS
    assert all(not d.is_specialist for d in core)
    assert all(d.is_specialist for d in specialists)
    assert len(registry.list_all_desks()) == 7

    macro = registry.get("MACRO_CATALYST")
    assert macro.desk_id == "macro_catalyst"
    assert macro.display_name == "Macro & Catalyst Desk"
    assert macro.mandate
    assert len(macro.research_focus) >= 2
    assert macro.system_prompt
    assert macro.to_dict()["desk_id"] == "macro_catalyst"

    with pytest.raises(KeyError):
        registry.get("nonexistent_desk")


def test_desk_spec_validation_and_custom_registration() -> None:
    with pytest.raises(ValueError):
        DeskSpec(
            desk_id="123-bad",
            display_name="Bad",
            mandate="Mandate",
            research_focus=("a",),
            is_specialist=False,
            system_prompt="Prompt",
        )

    custom = DeskSpec(
        desk_id="credit_desk",
        display_name="Credit Desk",
        mandate="Evaluate high-yield spreads and debt covenants.",
        research_focus=("HY OAS", "maturity wall"),
        is_specialist=True,
        system_prompt="You are the Credit Desk.",
        trigger_keywords=("high yield", "covenant"),
    )
    registry = DeskRegistry()
    registry.register(custom)
    assert registry.get("credit_desk") == custom

    with pytest.raises(ValueError):
        registry.register(custom)

    selected = registry.select_specialists("Checking covenant headroom in high yield debt")
    assert [d.desk_id for d in selected] == ["credit_desk"]


def test_select_specialists_by_context_asset_type_and_kind() -> None:
    registry = DeskRegistry()

    # Options thesis
    opts = registry.select_specialists(
        "Evaluate a 45 DTE bull call debit spread on NVDA given elevated IV rank."
    )
    assert "options_structure" in [d.desk_id for d in opts]

    # Options via asset_type
    opts_asset = registry.select_specialists("Plain memo", asset_type="debit_spread")
    assert [d.desk_id for d in opts_asset] == ["options_structure"]

    # Repeatable strategy via context and kind
    strat = registry.select_specialists(
        "Design a repeatable systematic mean reversion playbook with regime filter."
    )
    assert [d.desk_id for d in strat] == ["strategy_designer"]

    strat_kind = registry.select_specialists("Quarterly review", kind="strategy_design")
    assert [d.desk_id for d in strat_kind] == ["strategy_designer"]

    # Sector-specific catalyst
    sector = registry.select_specialists(
        "Upcoming FDA PDUFA decision for small-cap biotech oncology drug."
    )
    assert [d.desk_id for d in sector] == ["sector_specialist"]

    # Combined multi-specialist spawn
    combined = registry.select_specialists(
        "Build a repeatable semiconductor options strategy ahead of GPU earnings.",
        asset_type="long_option",
        kind="sector_catalyst",
    )
    assert [d.desk_id for d in combined] == [
        "options_structure",
        "strategy_designer",
        "sector_specialist",
    ]


def test_select_specialists_avoids_substring_false_positives() -> None:
    registry = DeskRegistry()
    # Words containing substrings 'ai' (daily/gain), 'iv' (active/give),
    # 'put' (output/input), 'call' (recall) must NOT falsely spawn specialists.
    selected = registry.select_specialists(
        "Daily active output review: evaluate whether management can give steady gain "
        "without any product recall across core equity holdings."
    )
    assert selected == []

    panel = registry.build_panel("Simple core equity check on MSFT valuation")
    assert [d.desk_id for d in panel] == list(CORE_DESK_IDS)


# ---------------------------------------------------------------------------
# 2. Diversity-First Daily Rotation
# ---------------------------------------------------------------------------


def test_diversity_first_daily_rotation_across_providers() -> None:
    router = ProviderPoolRouter()
    three_desks = ["macro_catalyst", "quant_technicals", "risk_red_team"]

    day1 = router.assign_desks(three_desks, run_date=date(2026, 4, 1))
    day2 = router.assign_desks(three_desks, run_date=date(2026, 4, 2))
    day3 = router.assign_desks(three_desks, run_date="2026-04-03")

    # Every day assigns 3 distinct providers to the 3 distinct desks.
    assert set(day1.values()) == set(SUPPORTED_PROVIDERS)
    assert set(day2.values()) == set(SUPPORTED_PROVIDERS)
    assert set(day3.values()) == set(SUPPORTED_PROVIDERS)

    # Consecutive days rotate which provider serves each desk.
    for desk_id in three_desks:
        assert {day1[desk_id], day2[desk_id], day3[desk_id]} == set(SUPPORTED_PROVIDERS)

    # Deterministic repeatability for same run_date.
    assert router.assign_desks(three_desks, run_date="2026-04-01") == day1


def test_four_core_desks_three_providers_marks_fourth_as_subagent() -> None:
    calls: list[tuple[str, str]] = []

    def executor(
        cmd: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        provider = _extract_provider_from_cmd(cmd)
        prompt = _extract_prompt_from_call(cmd, stdin_text)
        calls.append((provider, prompt))
        payload = json.dumps({"provider": provider, "ok": True})
        return subprocess.CompletedProcess(list(cmd), 0, stdout=payload, stderr="")

    runner = CLIProviderRunner(command_executor=executor)
    router = ProviderPoolRouter(runner=runner)
    core_desks = router.registry.list_core_desks()
    prompts = {d.desk_id: f"Analyze SPY for {d.desk_id}" for d in core_desks}

    records = router.run_desks(core_desks, prompts, run_date="2026-04-01")
    assert len(records) == 4
    assert all(r.status == "ok" for r in records)
    assert all(r.failover_from is None for r in records)

    # First 3 desks get 3 distinct providers with is_same_provider_subagent=False.
    assert len({r.physical_provider for r in records[:3]}) == 3
    assert [r.is_same_provider_subagent for r in records[:3]] == [False, False, False]

    # 4th desk shares a provider already serving desk 0 -> isolated same-provider subagent.
    assert records[3].physical_provider == records[0].physical_provider
    assert records[3].is_same_provider_subagent is True
    assert len(calls) == 4


# ---------------------------------------------------------------------------
# 3. Automatic Same-Provider Subagent Failover & Health Tracking
# ---------------------------------------------------------------------------


def test_quota_failover_to_healthy_same_provider_subagent_with_fresh_prompt() -> None:
    invocations: list[tuple[str, str]] = []

    def executor(
        cmd: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        provider = _extract_provider_from_cmd(cmd)
        prompt = _extract_prompt_from_call(cmd, stdin_text)
        invocations.append((provider, prompt))

        if provider == "claude":
            return subprocess.CompletedProcess(
                list(cmd),
                1,
                stdout="",
                stderr="Error 429: insufficient_quota - monthly quota exceeded",
            )
        return subprocess.CompletedProcess(
            list(cmd),
            0,
            stdout=json.dumps({"served_by": provider, "verdict": "APPROVE"}),
            stderr="",
        )

    runner = CLIProviderRunner(command_executor=executor)
    router = ProviderPoolRouter(runner=runner)

    desks = [
        router.registry.get("macro_catalyst"),
        router.registry.get("quant_technicals"),
        router.registry.get("risk_red_team"),
    ]
    run_date = date(2026, 4, 1)
    planned = router.assign_desks(desks, run_date=run_date)
    claude_desk_id = next(k for k, v in planned.items() if v == "claude")

    records = router.run_desks(
        desks,
        {d.desk_id: f"Deep research task for {d.desk_id}" for d in desks},
        run_date=run_date,
    )
    by_desk = {r.logical_desk: r for r in records}

    failed_over = by_desk[claude_desk_id]
    assert failed_over.status == "ok"
    assert failed_over.failover_from == "claude"
    assert failed_over.failover_reason is not None
    assert "quota" in failed_over.failover_reason.lower()
    assert failed_over.physical_provider in ("gemini", "codex")
    assert failed_over.attempt_providers == ("claude", failed_over.physical_provider)
    assert failed_over.is_same_provider_subagent is True
    assert failed_over.error is None
    assert failed_over.parsed_payload == {
        "served_by": failed_over.physical_provider,
        "verdict": "APPROVE",
    }

    # Verify claude is marked unhealthy in the health tracker.
    assert router.is_healthy("claude") is False
    claude_health = router.get_health("claude")
    assert claude_health.last_failure_kind == "quota"
    assert claude_health.total_failures == 1

    # Verify the failover invocation received a fresh-context isolated prompt
    # specifically tailored to the failed-over desk's identity and mandate.
    desk_spec = router.registry.get(claude_desk_id)
    failover_prompts = [
        prompt
        for prov, prompt in invocations
        if prov == failed_over.physical_provider and claude_desk_id in prompt
    ]
    assert len(failover_prompts) == 1
    assert f"[ISOLATED DESK SESSION: {claude_desk_id}" in failover_prompts[0]
    assert desk_spec.display_name in failover_prompts[0]
    assert desk_spec.system_prompt in failover_prompts[0]
    assert f"Deep research task for {claude_desk_id}" in failover_prompts[0]

    # A subsequent desk assigned to claude should skip claude immediately (0 calls to claude)
    # and run directly on a healthy provider as a failover subagent.
    calls_before = len(invocations)
    follow_up = router.run_desk(
        "options_structure",
        "Check NVDA spread greeks",
        assigned_provider="claude",
        run_date=run_date,
    )
    assert follow_up.status == "ok"
    assert follow_up.failover_from == "claude"
    assert follow_up.is_same_provider_subagent is True
    assert "claude" not in follow_up.attempt_providers
    assert len(invocations) == calls_before + 1


def test_timeout_failover_and_cooldown_recovery() -> None:
    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    should_timeout = {"gemini": True}

    def executor(
        cmd: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        provider = _extract_provider_from_cmd(cmd)
        if provider == "gemini" and should_timeout["gemini"]:
            raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout)
        return subprocess.CompletedProcess(
            list(cmd), 0, stdout=json.dumps({"provider": provider}), stderr=""
        )

    runner = CLIProviderRunner(command_executor=executor)
    router = ProviderPoolRouter(
        runner=runner,
        cooldown_seconds=60.0,
        clock=fake_clock,
    )

    rec1 = router.run_desk(
        "macro_catalyst",
        "Check CPI impact",
        assigned_provider="gemini",
        run_date="2026-04-02",
    )
    assert rec1.status == "ok"
    assert rec1.failover_from == "gemini"
    assert rec1.failover_reason is not None and "timeout" in rec1.failover_reason
    assert rec1.physical_provider in ("codex", "claude")
    assert rec1.is_same_provider_subagent is True
    assert router.is_healthy("gemini") is False

    # Advance clock past cooldown; gemini should auto-recover.
    now[0] += 61.0
    should_timeout["gemini"] = False
    assert router.is_healthy("gemini") is True

    rec2 = router.run_desk(
        "macro_catalyst",
        "Check FOMC impact",
        assigned_provider="gemini",
        run_date="2026-04-02",
    )
    assert rec2.status == "ok"
    assert rec2.physical_provider == "gemini"
    assert rec2.failover_from is None
    assert rec2.is_same_provider_subagent is False


# ---------------------------------------------------------------------------
# 4. All-Providers-Failed Graceful Handling & Utilities
# ---------------------------------------------------------------------------


def test_all_providers_failed_returns_structured_failed_record() -> None:
    def failing_executor(
        cmd: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        provider = _extract_provider_from_cmd(cmd)
        return subprocess.CompletedProcess(
            list(cmd),
            1,
            stdout="",
            stderr=f"{provider} rate limit exceeded (429)",
        )

    runner = CLIProviderRunner(command_executor=failing_executor)
    router = ProviderPoolRouter(runner=runner)

    rec = router.run_desk(
        "fundamental_balance_sheet",
        "Underwrite AAPL balance sheet",
        run_date="2026-04-05",
    )
    assert isinstance(rec, DeskRunRecord)
    assert rec.status == "failed"
    assert rec.logical_desk == "fundamental_balance_sheet"
    assert rec.physical_provider is None
    assert set(rec.attempt_providers) == set(SUPPORTED_PROVIDERS)
    assert len(rec.attempt_providers) == 3
    assert rec.failover_from == rec.attempt_providers[0]
    assert rec.failover_reason is not None and "rate_limit" in rec.failover_reason
    assert rec.is_same_provider_subagent is False
    assert rec.error is not None and "All providers failed" in rec.error
    assert router.healthy_providers() == []

    # Second call when all providers are already unhealthy also fails gracefully.
    rec2 = router.run_desk("risk_red_team", "Stress test portfolio", run_date="2026-04-05")
    assert rec2.status == "failed"
    assert rec2.physical_provider is None
    assert rec2.attempt_providers == ()
    assert rec2.error is not None


def test_classify_failure_and_isolated_prompt_helpers() -> None:
    assert classify_failure("insufficient_quota for project") == "quota"
    assert classify_failure("HTTP 429 Too Many Requests") == "rate_limit"
    assert classify_failure("codex CLI timed out after 120s") == "timeout"
    assert classify_failure("claude CLI binary not found") == "not_found"
    assert classify_failure("unexpected exit code 2") == "error"

    prompt = build_isolated_desk_prompt("custom_desk", "Evaluate MSFT")
    assert "[ISOLATED DESK SESSION: custom_desk" in prompt
    assert "Evaluate MSFT" in prompt


# ---------------------------------------------------------------------------
# 5. Edge-Case Hardening (NEU-199: Subset Pool, Cooldown NaN, Desk ID Norm)
# ---------------------------------------------------------------------------


def test_subset_pool_provider_validation_and_clean_failover() -> None:
    def executor(
        cmd: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        provider = _extract_provider_from_cmd(cmd)
        return subprocess.CompletedProcess(
            list(cmd),
            0,
            stdout=json.dumps({"provider": provider}),
            stderr="",
        )

    runner = CLIProviderRunner(providers=("gemini", "codex"), command_executor=executor)
    router = ProviderPoolRouter(runner=runner, providers=("gemini", "codex"))

    assert router.is_healthy("claude") is False
    with pytest.raises(ValueError, match="not configured in router pool"):
        router.get_health("claude")
    with pytest.raises(ValueError, match="not configured in router pool"):
        router.mark_unhealthy("claude", "quota exceeded")
    with pytest.raises(ValueError, match="not configured in router pool"):
        router.mark_healthy("claude")

    # run_desk with assigned_provider outside pool must cleanly fail over, not raise KeyError.
    rec = router.run_desk(
        "macro_catalyst",
        "Analyze SPY",
        assigned_provider="claude",
        run_date="2026-04-06",
    )
    assert rec.status == "ok"
    assert rec.physical_provider in ("gemini", "codex")
    assert rec.failover_from == "claude"
    assert rec.failover_reason is not None and rec.failover_reason.startswith("not_in_pool:")
    assert rec.is_same_provider_subagent is True
    assert "claude" not in rec.attempt_providers

    # If all configured providers are also unhealthy, fail gracefully with structured record.
    router.mark_unhealthy("gemini", "quota")
    router.mark_unhealthy("codex", "rate limit 429")
    failed = router.run_desk(
        "macro_catalyst",
        "Analyze SPY",
        assigned_provider="claude",
        run_date="2026-04-06",
    )
    assert failed.status == "failed"
    assert failed.physical_provider is None
    assert failed.failover_from == "claude"
    assert failed.failover_reason is not None and failed.failover_reason.startswith("not_in_pool:")


@pytest.mark.parametrize(
    "bad_cooldown",
    [float("nan"), float("inf"), float("-inf"), -0.1, -10, True, False, "60"],
)
def test_cooldown_seconds_rejects_non_finite_and_invalid_values(
    bad_cooldown: object,
) -> None:
    with pytest.raises(ValueError, match="cooldown_seconds"):
        ProviderPoolRouter(cooldown_seconds=bad_cooldown)  # type: ignore[arg-type]

    router = ProviderPoolRouter()
    with pytest.raises(ValueError, match="cooldown_seconds"):
        router.mark_unhealthy(
            "gemini",
            "temporary error",
            cooldown_seconds=bad_cooldown,  # type: ignore[arg-type]
        )
    # Provider state must remain untouched when validation fails.
    assert router.is_healthy("gemini") is True


def test_hyphenated_desk_id_canonicalization_in_router() -> None:
    invocations: list[tuple[str, str]] = []

    def executor(
        cmd: Sequence[str], stdin_text: str | None, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        provider = _extract_provider_from_cmd(cmd)
        prompt = _extract_prompt_from_call(cmd, stdin_text)
        invocations.append((provider, prompt))
        return subprocess.CompletedProcess(
            list(cmd), 0, stdout=json.dumps({"ok": True}), stderr=""
        )

    runner = CLIProviderRunner(command_executor=executor)
    router = ProviderPoolRouter(runner=runner)

    resolved_id, resolved_spec = router._resolve_desk("macro-catalyst")
    assert resolved_id == "macro_catalyst"
    assert isinstance(resolved_spec, DeskSpec)
    assert resolved_spec.desk_id == "macro_catalyst"

    custom_id, custom_spec = router._resolve_desk("custom-desk")
    assert custom_id == "custom_desk"
    assert custom_spec == "custom_desk"

    assignments = router.assign_desks(
        ["macro-catalyst", "quant-technicals"],
        run_date="2026-04-07",
    )
    assert set(assignments.keys()) == {"macro_catalyst", "quant_technicals"}

    single = router.run_desk("macro-catalyst", "Check CPI", run_date="2026-04-07")
    assert single.status == "ok"
    assert single.logical_desk == "macro_catalyst"
    assert "[ISOLATED DESK SESSION: macro_catalyst" in invocations[-1][1]

    panel_records = router.run_desks(
        ["macro-catalyst", "risk-red-team"],
        {"macro_catalyst": "Macro task", "risk_red_team": "Risk task"},
        run_date="2026-04-07",
    )
    assert [r.logical_desk for r in panel_records] == ["macro_catalyst", "risk_red_team"]
    assert all(r.status == "ok" for r in panel_records)


# ---------------------------------------------------------------------------
# 6. Domain Isolation (Zero `neuros` imports in src/desks/)
# ---------------------------------------------------------------------------


def test_zero_neuros_imports_in_src_desks() -> None:
    desks_dir = REPO_ROOT / "src" / "desks"
    py_files = sorted(desks_dir.glob("*.py"))
    assert len(py_files) == 3

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros"), (
                        f"Forbidden neuros import in {py_file}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.startswith("neuros"), (
                    f"Forbidden neuros import in {py_file}: {module}"
                )
