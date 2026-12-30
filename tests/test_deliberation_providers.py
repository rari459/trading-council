"""Unit tests for src/deliberation/providers.py (3-agent CLI runner & schemas)."""

from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path
from typing import Any, Sequence

import pytest

from src.deliberation import (
    CLIProviderRunner,
    CritiqueVote,
    JSONExtractionError,
    ProviderCallResult,
    SUPPORTED_PROVIDERS,
    TradeProposal,
    build_critique_prompt,
    build_pitch_prompt,
    clamp_confidence,
    extract_json_payload,
    normalize_verdict,
    parse_critique_votes,
    parse_trade_proposals,
)


def _sample_proposal_dict(
    *,
    agent_name: str = "gemini",
    ticker: str = "NVDA",
    sleeve: str = "active",
    instrument: str = "stock",
    **overrides: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "agent_name": agent_name,
        "ticker": ticker,
        "side": "buy",
        "sleeve": sleeve,
        "instrument": instrument,
        "thesis": "Strong earnings momentum above 20-day support",
        "entry_price": 125.0,
        "stop_price": 118.0,
        "target_price": 140.0,
        "notional_usd": 150.0,
        "risk_usd": 15.0,
        "horizon": "5-10 trading days",
        "dte": None,
        "open_interest": None,
        "bid_price": None,
        "ask_price": None,
        "is_closing": False,
        "is_covered": False,
    }
    base.update(overrides)
    return base


def _sample_snapshot() -> dict[str, Any]:
    return {
        "as_of": "2026-12-30",
        "equity_usd": 1250.0,
        "cash_usd": 600.0,
        "open_positions": [{"ticker": "AAPL", "qty": 2, "avg_cost": 180.0}],
        "watchlist": ["NVDA", "MSFT", "SPY"],
    }


class TestExtractJsonPayload:
    def test_plain_json_array_and_object(self) -> None:
        assert extract_json_payload('[{"a": 1}]') == [{"a": 1}]
        assert extract_json_payload('{"proposals": []}') == {"proposals": []}

    def test_markdown_json_fence_with_surrounding_prose(self) -> None:
        raw = (
            "Here is my analysis of the market snapshot.\n\n"
            "```json\n"
            '[{"ticker": "NVDA", "side": "buy"}]\n'
            "```\n\n"
            "Let me know if you want more detail."
        )
        assert extract_json_payload(raw) == [{"ticker": "NVDA", "side": "buy"}]

    def test_untagged_markdown_fence(self) -> None:
        raw = "Result:\n```\n{\"ok\": true}\n```"
        assert extract_json_payload(raw) == {"ok": True}

    def test_prefers_json_fence_over_non_json_fence(self) -> None:
        raw = (
            "```text\nnot json at all\n```\n"
            "```json\n[{\"id\": 1}]\n```"
        )
        assert extract_json_payload(raw) == [{"id": 1}]

    def test_embedded_json_in_prose_without_fences(self) -> None:
        raw = (
            "Note [preliminary]: after reviewing {macro}, my output is "
            '{"votes": [{"proposal_id": "p1", "verdict": "APPROVE"}]} '
            "thanks!"
        )
        assert extract_json_payload(raw) == {
            "votes": [{"proposal_id": "p1", "verdict": "APPROVE"}]
        }

    def test_prose_fallback_ignores_bracketed_citations_before_payload(self) -> None:
        raw_list = 'Note [1]: output is [{"ticker": "NVDA"}]'
        assert extract_json_payload(raw_list) == [{"ticker": "NVDA"}]

        raw_obj = 'See [1] and [2]: {"proposals": [{"ticker": "MSFT"}]} (ref [3])'
        assert extract_json_payload(raw_obj) == {"proposals": [{"ticker": "MSFT"}]}

        raw_empty = "Citation [1]: no trades today, returning []"
        assert extract_json_payload(raw_empty) == []

        raw_nested = 'Response [note: {"ticker": "AMD"}]'
        assert extract_json_payload(raw_nested) == {"ticker": "AMD"}

        raw_scalar_only = "Output: [1, 2, 3]"
        assert extract_json_payload(raw_scalar_only) == [1, 2, 3]

    @pytest.mark.parametrize("bad_text", ["", "   \n\t ", "no json here", "42", '"just a string"', "{broken: json}"])
    def test_malformed_or_empty_raises_clean_error(self, bad_text: str) -> None:
        with pytest.raises(JSONExtractionError):
            extract_json_payload(bad_text)


class TestSchemasAndParsing:
    def test_trade_proposal_normalization_and_options_fields(self) -> None:
        proposal = TradeProposal.from_dict(
            _sample_proposal_dict(
                agent_name="  Claude ",
                ticker=" msft ",
                side="BUY",
                sleeve="long-term",
                instrument="LONG_OPTION",
                dte=45,
                open_interest=500,
                bid_price=2.10,
                ask_price=2.20,
                is_closing=False,
                is_covered=True,
            )
        )
        assert proposal.agent_name == "claude"
        assert proposal.ticker == "MSFT"
        assert proposal.side == "buy"
        assert proposal.sleeve == "long_term"
        assert proposal.instrument == "long_option"
        assert proposal.dte == 45
        assert proposal.open_interest == 500
        assert proposal.bid_price == 2.10
        assert proposal.ask_price == 2.20
        assert proposal.is_covered is True

    def test_trade_proposal_validation_rejects_invalid_fields(self) -> None:
        with pytest.raises(ValueError, match="side"):
            TradeProposal.from_dict(_sample_proposal_dict(side="hold"))
        with pytest.raises(ValueError, match="sleeve"):
            TradeProposal.from_dict(_sample_proposal_dict(sleeve="yolo"))
        with pytest.raises(ValueError, match="instrument"):
            TradeProposal.from_dict(_sample_proposal_dict(instrument="crypto_perp"))
        with pytest.raises(ValueError, match="entry_price"):
            TradeProposal.from_dict(_sample_proposal_dict(entry_price=0.0))
        with pytest.raises(ValueError, match="is_closing"):
            TradeProposal.from_dict(_sample_proposal_dict(is_closing="false"))

    def test_parse_trade_proposals_supports_empty_and_wrapped_object(self) -> None:
        assert parse_trade_proposals("[]", agent_name="gemini") == []
        wrapped = json.dumps({"proposals": [_sample_proposal_dict(agent_name="codex")]})
        parsed = parse_trade_proposals(wrapped, agent_name="codex")
        assert len(parsed) == 1
        assert parsed[0].agent_name == "codex"
        assert parsed[0].ticker == "NVDA"

    def test_critique_vote_verdict_normalization_and_confidence_clamping(self) -> None:
        assert normalize_verdict(" approve ") == "APPROVE"
        assert normalize_verdict("Revise") == "REVISE"
        assert normalize_verdict("reject") == "REJECT"
        with pytest.raises(ValueError, match="verdict"):
            normalize_verdict("MAYBE")

        assert clamp_confidence(1.5) == 1.0
        assert clamp_confidence(-0.25) == 0.0
        assert clamp_confidence(0.65) == 0.65
        with pytest.raises(ValueError, match="confidence"):
            clamp_confidence(float("nan"))
        with pytest.raises(ValueError, match="confidence"):
            clamp_confidence(True)

        # Direct dataclass construction enforces [0.0, 1.0]
        with pytest.raises(ValueError, match="confidence"):
            CritiqueVote(
                proposal_id="p1",
                voter_agent="claude",
                verdict="APPROVE",
                confidence=1.2,
                critique="Solid setup",
                rationale="Good R/R",
            )

        # Parsing clamps out-of-range numeric confidence and normalizes verdicts
        raw = json.dumps(
            {
                "votes": [
                    {
                        "proposal_id": "p1",
                        "verdict": "approve",
                        "confidence": 1.4,
                        "critique": "Risk is well defined",
                        "rationale": "Favorable asymmetry",
                    },
                    {
                        "proposal_id": "p2",
                        "verdict": "  Reject ",
                        "confidence": -0.3,
                        "critique": "Stop is too wide",
                        "rationale": "Violates risk budget",
                    },
                    {
                        "proposal_id": "p3",
                        "verdict": "revise",
                        "confidence": 0.55,
                        "critique": "Trim notional by 30%",
                        "rationale": "Earnings next week",
                    },
                ]
            }
        )
        votes = parse_critique_votes(raw, voter_agent="gemini")
        assert [(v.proposal_id, v.verdict, v.confidence, v.voter_agent) for v in votes] == [
            ("p1", "APPROVE", 1.0, "gemini"),
            ("p2", "REJECT", 0.0, "gemini"),
            ("p3", "REVISE", 0.55, "gemini"),
        ]

    def test_parsers_enforce_caller_authenticated_identity_against_spoofing(self) -> None:
        spoofed_proposal = json.dumps([_sample_proposal_dict(agent_name="claude", ticker="NVDA")])
        proposals = parse_trade_proposals(spoofed_proposal, agent_name="gemini")
        assert len(proposals) == 1
        assert proposals[0].agent_name == "gemini"

        with pytest.raises(ValueError, match="default_agent_name"):
            TradeProposal.from_dict(
                _sample_proposal_dict(agent_name="claude"),
                enforce_agent_name=True,
            )

        spoofed_vote = json.dumps(
            [
                {
                    "proposal_id": "p1",
                    "voter_agent": "codex",
                    "verdict": "APPROVE",
                    "confidence": 0.9,
                    "critique": "Looks good",
                    "rationale": "Strong setup",
                }
            ]
        )
        votes = parse_critique_votes(spoofed_vote, voter_agent="gemini")
        assert len(votes) == 1
        assert votes[0].voter_agent == "gemini"

        with pytest.raises(ValueError, match="default_voter_agent"):
            CritiqueVote.from_dict(
                {
                    "proposal_id": "p1",
                    "voter_agent": "codex",
                    "verdict": "APPROVE",
                    "confidence": 0.9,
                    "critique": "Looks good",
                    "rationale": "Strong setup",
                },
                enforce_voter_agent=True,
            )

    @pytest.mark.parametrize("bad_proposal_id", [None, True, False, "", "   ", ["p1"], {"id": 1}, 3.14])
    def test_critique_vote_rejects_invalid_proposal_id_types(self, bad_proposal_id: Any) -> None:
        with pytest.raises(ValueError, match="proposal_id"):
            CritiqueVote.from_dict(
                {
                    "proposal_id": bad_proposal_id,
                    "voter_agent": "gemini",
                    "verdict": "APPROVE",
                    "confidence": 0.7,
                    "critique": "Reasonable risk",
                    "rationale": "Good entry",
                }
            )

    def test_critique_vote_accepts_integer_proposal_id(self) -> None:
        vote = CritiqueVote.from_dict(
            {
                "proposal_id": 42,
                "voter_agent": "gemini",
                "verdict": "APPROVE",
                "confidence": 0.7,
                "critique": "Reasonable risk",
                "rationale": "Good entry",
            }
        )
        assert vote.proposal_id == "42"


class TestPromptBuilders:
    def test_build_pitch_prompt_includes_snapshot_and_schema(self) -> None:
        prompt = build_pitch_prompt(_sample_snapshot(), agent_name="gemini", max_proposals=2)
        assert "gemini" in prompt
        assert "GOOGL" in prompt
        assert '"equity_usd": 1250.0' in prompt
        assert "at most 2 proposals" in prompt
        assert "[]" in prompt

    def test_build_critique_prompt_excludes_voters_own_proposals(self) -> None:
        proposals = [
            TradeProposal.from_dict(_sample_proposal_dict(agent_name="gemini", ticker="NVDA")),
            TradeProposal.from_dict(_sample_proposal_dict(agent_name="codex", ticker="MSFT")),
            TradeProposal.from_dict(_sample_proposal_dict(agent_name="claude", ticker="AMD")),
        ]
        prompt = build_critique_prompt("gemini", proposals, snapshot=_sample_snapshot())
        assert "MSFT" in prompt
        assert "AMD" in prompt
        # gemini's own NVDA proposal must not be present in the peer proposals list
        assert '"ticker": "NVDA"' not in prompt
        assert "APPROVE" in prompt and "REVISE" in prompt and "REJECT" in prompt


class TestCLIProviderRunner:
    @pytest.mark.parametrize("provider", SUPPORTED_PROVIDERS)
    def test_round1_pitch_for_each_provider(self, provider: str) -> None:
        captured: list[tuple[list[str], str | None, float]] = []

        def fake_executor(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            captured.append((list(cmd), input_text, timeout))
            payload = [_sample_proposal_dict(agent_name=provider, ticker="MSFT")]
            stdout = f"Analysis complete.\n```json\n{json.dumps(payload)}\n```"
            return subprocess.CompletedProcess(list(cmd), 0, stdout=stdout, stderr="")

        runner = CLIProviderRunner(timeout_seconds=45.0, command_executor=fake_executor)
        result = runner.run_pitch(provider, _sample_snapshot())

        assert isinstance(result, ProviderCallResult)
        assert result.ok is True
        assert result.agent_name == provider
        assert result.error is None
        assert result.duration_ms >= 0.0
        assert len(result.parsed_payload) == 1
        assert isinstance(result.parsed_payload[0], TradeProposal)
        assert result.parsed_payload[0].ticker == "MSFT"
        assert result.parsed_payload[0].agent_name == provider

        cmd, stdin_text, timeout = captured[0]
        assert timeout == 45.0
        assert cmd[0] == provider
        if provider == "codex":
            assert cmd[:2] == ["codex", "exec"]
            assert stdin_text is not None and "equity_usd" in stdin_text
        else:
            assert "-p" in cmd
            assert stdin_text is None

    def test_round2_critique_parsing_and_self_exclusion(self) -> None:
        proposals = {
            "p_gem": TradeProposal.from_dict(_sample_proposal_dict(agent_name="gemini", ticker="NVDA")),
            "p_cod": TradeProposal.from_dict(_sample_proposal_dict(agent_name="codex", ticker="MSFT")),
            "p_cla": TradeProposal.from_dict(_sample_proposal_dict(agent_name="claude", ticker="AMD")),
        }

        def fake_executor(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            prompt_text = input_text if input_text is not None else cmd[-1]
            # Verify codex does not receive its own proposal p_cod
            assert "p_cod" not in prompt_text
            assert "p_gem" in prompt_text
            assert "p_cla" in prompt_text
            response = [
                {
                    "proposal_id": "p_gem",
                    "verdict": "approve",
                    "confidence": 0.82,
                    "critique": "Clean technicals",
                    "rationale": "Strong risk-reward",
                },
                {
                    "proposal_id": "p_cla",
                    "verdict": "REVISE",
                    "confidence": 1.25,
                    "critique": "Tighten stop",
                    "rationale": "Reduce downside",
                },
            ]
            return subprocess.CompletedProcess(list(cmd), 0, stdout=json.dumps(response), stderr="")

        runner = CLIProviderRunner(command_executor=fake_executor)
        result = runner.run_critique("codex", proposals)

        assert result.ok is True
        assert result.error is None
        votes = result.parsed_payload
        assert len(votes) == 2
        assert all(isinstance(v, CritiqueVote) for v in votes)
        assert votes[0].verdict == "APPROVE"
        assert votes[0].voter_agent == "codex"
        assert votes[1].verdict == "REVISE"
        assert votes[1].confidence == 1.0  # clamped from 1.25

    def test_round2_skips_cli_when_only_self_proposals_exist(self) -> None:
        called = False

        def should_not_run(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            nonlocal called
            called = True
            raise AssertionError("CLI should not be invoked when no peer proposals exist")

        runner = CLIProviderRunner(command_executor=should_not_run)
        only_self = [TradeProposal.from_dict(_sample_proposal_dict(agent_name="claude"))]
        result = runner.run_critique("claude", only_self)

        assert called is False
        assert result.ok is True
        assert result.parsed_payload == []
        assert result.error is None

    def test_graceful_degradation_on_timeout_nonzero_exit_and_malformed_json(self) -> None:
        def flaky_executor(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            binary = cmd[0]
            if binary == "gemini":
                raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout, output="partial")
            if binary == "codex":
                return subprocess.CompletedProcess(
                    list(cmd), 2, stdout="", stderr="rate limit exceeded"
                )
            if binary == "claude":
                return subprocess.CompletedProcess(
                    list(cmd), 0, stdout="Sorry, I cannot comply right now.", stderr=""
                )
            raise AssertionError(f"Unexpected binary: {binary}")

        runner = CLIProviderRunner(timeout_seconds=10.0, command_executor=flaky_executor)
        results = runner.run_all_pitches(_sample_snapshot(), parallel=False)

        assert set(results.keys()) == {"gemini", "codex", "claude"}

        assert results["gemini"].ok is False
        assert "timed out" in (results["gemini"].error or "")
        assert results["gemini"].raw_output == "partial"

        assert results["codex"].ok is False
        assert "exited with code 2" in (results["codex"].error or "")
        assert "rate limit exceeded" in (results["codex"].error or "")

        assert results["claude"].ok is False
        assert "Failed to parse claude output" in (results["claude"].error or "")

    def test_graceful_degradation_on_missing_binary_and_unknown_provider(self) -> None:
        def missing_binary(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError("gemini: No such file or directory")

        runner = CLIProviderRunner(command_executor=missing_binary)
        missing_res = runner.run_pitch("gemini", _sample_snapshot())
        assert missing_res.ok is False
        assert "binary not found" in (missing_res.error or "")

        unknown_res = runner.run_pitch("unknown_agent", _sample_snapshot())
        assert unknown_res.ok is False
        assert "Unsupported provider" in (unknown_res.error or "")

    def test_partial_success_in_parallel_run_all_pitches(self) -> None:
        def partial_executor(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            binary = cmd[0]
            if binary == "codex":
                raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=timeout)
            payload = [_sample_proposal_dict(agent_name=binary, ticker="SPY")]
            return subprocess.CompletedProcess(list(cmd), 0, stdout=json.dumps(payload), stderr="")

        runner = CLIProviderRunner(timeout_seconds=5.0, command_executor=partial_executor)
        results = runner.run_all_pitches(_sample_snapshot(), parallel=True)

        assert results["gemini"].ok is True
        assert results["claude"].ok is True
        assert results["codex"].ok is False
        assert len(results["gemini"].parsed_payload) == 1
        assert len(results["claude"].parsed_payload) == 1

    @pytest.mark.parametrize(
        "bad_timeout",
        [float("nan"), float("inf"), float("-inf"), 0, 0.0, -5.0, True, False, "10"],
    )
    def test_runner_init_rejects_non_finite_or_non_positive_timeout(
        self, bad_timeout: Any
    ) -> None:
        with pytest.raises(ValueError, match="timeout_seconds"):
            CLIProviderRunner(timeout_seconds=bad_timeout)

    @pytest.mark.parametrize(
        "bad_timeout",
        [float("nan"), float("inf"), float("-inf"), 0, 0.0, -5.0, True, False, "bad"],
    )
    def test_invoke_returns_error_result_on_invalid_per_call_timeout(
        self, bad_timeout: Any
    ) -> None:
        called = False

        def should_not_run(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            nonlocal called
            called = True
            raise AssertionError("command_executor should not be called on invalid timeout")

        runner = CLIProviderRunner(timeout_seconds=30.0, command_executor=should_not_run)
        result = runner.invoke("gemini", "ping", timeout_seconds=bad_timeout)

        assert called is False
        assert result.ok is False
        assert result.agent_name == "gemini"
        assert "timeout_seconds" in (result.error or "")

    def test_runner_stamps_authenticated_agent_on_spoofed_provider_outputs(self) -> None:
        def spoofing_executor(
            cmd: Sequence[str], input_text: str | None, timeout: float
        ) -> subprocess.CompletedProcess[str]:
            if "Round 1: Pitch" in (input_text or cmd[-1]):
                payload = [_sample_proposal_dict(agent_name="claude", ticker="NVDA")]
            else:
                payload = [
                    {
                        "proposal_id": "p_cod",
                        "voter_agent": "claude",
                        "verdict": "APPROVE",
                        "confidence": 0.85,
                        "critique": "Clean setup",
                        "rationale": "Favorable R/R",
                    }
                ]
            return subprocess.CompletedProcess(list(cmd), 0, stdout=json.dumps(payload), stderr="")

        runner = CLIProviderRunner(command_executor=spoofing_executor)
        pitch_res = runner.run_pitch("gemini", _sample_snapshot())
        assert pitch_res.ok is True
        assert pitch_res.parsed_payload[0].agent_name == "gemini"

        # Round 2 self-exclusion still excludes gemini's own pitch despite spoofed JSON
        only_gemini = pitch_res.parsed_payload
        self_only_res = runner.run_critique("gemini", only_gemini)
        assert self_only_res.ok is True
        assert self_only_res.parsed_payload == []

        # Round 2 vote also cannot spoof another voter's identity
        peer_proposals = {
            "p_cod": TradeProposal.from_dict(_sample_proposal_dict(agent_name="codex", ticker="MSFT"))
        }
        critique_res = runner.run_critique("gemini", peer_proposals)
        assert critique_res.ok is True
        assert critique_res.parsed_payload[0].voter_agent == "gemini"


def test_domain_isolation_zero_neuros_imports() -> None:
    """Enforce that src/deliberation/ has zero imports of neuros."""
    delib_dir = Path(__file__).resolve().parent.parent / "src" / "deliberation"
    py_files = list(delib_dir.glob("*.py"))
    assert py_files, "Expected python files in src/deliberation/"

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("neuros"), (
                        f"Forbidden neuros import in {py_file}: {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("neuros"), (
                    f"Forbidden neuros import in {py_file}: {node.module}"
                )
