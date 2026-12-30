"""Provider Pool Router with diversity-first rotation and subagent failover.

Decouples logical Investment Committee desks from physical AI CLI providers
(``gemini``, ``codex``, ``claude``) backed by ``src.deliberation.providers``.
Pure-Python domain module (zero ``neuros`` imports).
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Any, Callable, Mapping, Sequence

from src.deliberation.providers import (
    SUPPORTED_PROVIDERS,
    CLIProviderRunner,
    ProviderCallResult,
)
from src.desks.registry import DeskRegistry, DeskSpec

_QUOTA_PATTERNS: tuple[str, ...] = (
    "quota",
    "insufficient_quota",
    "out of credits",
    "credit balance",
    "billing limit",
    "usage limit",
    "exhausted",
)

_RATE_LIMIT_PATTERNS: tuple[str, ...] = (
    "rate limit",
    "rate_limit",
    "429",
    "too many requests",
    "throttl",
)

_TIMEOUT_PATTERNS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "deadline exceeded",
)

_NOT_FOUND_PATTERNS: tuple[str, ...] = (
    "not found",
    "no such file",
    "enoent",
)

_IMMEDIATE_UNHEALTHY_KINDS: frozenset[str] = frozenset(
    {"quota", "rate_limit", "not_found"}
)


def classify_failure(error: str | None) -> str:
    """Classify a provider error string into a canonical failure category."""
    if not error:
        return "error"
    lowered = error.lower()
    if any(pat in lowered for pat in _QUOTA_PATTERNS):
        return "quota"
    if any(pat in lowered for pat in _RATE_LIMIT_PATTERNS):
        return "rate_limit"
    if any(pat in lowered for pat in _TIMEOUT_PATTERNS):
        return "timeout"
    if any(pat in lowered for pat in _NOT_FOUND_PATTERNS):
        return "not_found"
    return "error"


def _normalize_provider(provider: str) -> str:
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("provider must be a non-empty string")
    cleaned = provider.strip().lower()
    if cleaned not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"Unsupported provider {provider!r}; expected one of {SUPPORTED_PROVIDERS}"
        )
    return cleaned


def _validate_cooldown_seconds(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(
            f"cooldown_seconds must be a finite number >= 0 or None, got {value!r}"
        )
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(
            f"cooldown_seconds must be a finite number >= 0 or None, got {value!r}"
        )
    return result


def _normalize_desk_key(desk: DeskSpec | str) -> str:
    if isinstance(desk, DeskSpec):
        return desk.desk_id
    desk_id = str(desk).strip().lower().replace("-", "_")
    if not desk_id:
        raise ValueError("desk_id must be a non-empty string")
    return desk_id


def _parse_run_date(run_date: date | datetime | str | None) -> date | None:
    if run_date is None:
        return None
    if isinstance(run_date, datetime):
        return run_date.date()
    if isinstance(run_date, date):
        return run_date
    if isinstance(run_date, str) and run_date.strip():
        return date.fromisoformat(run_date.strip()[:10])
    raise ValueError(f"Unsupported run_date value: {run_date!r}")


def _compute_rotation_offset(
    pool_size: int,
    *,
    run_date: date | datetime | str | None = None,
    seed: int | str | None = None,
) -> int:
    if pool_size <= 1:
        return 0
    parsed_date = _parse_run_date(run_date)
    if parsed_date is None and seed is None:
        parsed_date = date.today()

    if parsed_date is not None and seed is None:
        return parsed_date.toordinal() % pool_size

    if parsed_date is None and isinstance(seed, int) and not isinstance(seed, bool):
        return seed % pool_size

    parts: list[str] = []
    if parsed_date is not None:
        parts.append(parsed_date.isoformat())
    if seed is not None:
        parts.append(str(seed))
    digest = hashlib.sha256(":".join(parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % pool_size


def build_isolated_desk_prompt(
    desk: DeskSpec | str,
    task_prompt: str,
) -> str:
    """Build a fresh-context isolated prompt scoped to a single logical desk."""
    if not isinstance(task_prompt, str) or not task_prompt.strip():
        raise ValueError("task_prompt must be a non-empty string")

    if isinstance(desk, DeskSpec):
        focus_lines = "\n".join(f"- {item}" for item in desk.research_focus)
        return (
            f"[ISOLATED DESK SESSION: {desk.desk_id} | fresh-context subagent]\n"
            f"Desk: {desk.display_name} ({desk.desk_id})\n"
            f"Mandate: {desk.mandate}\n"
            f"Research Focus:\n{focus_lines}\n\n"
            f"System Instructions:\n{desk.system_prompt}\n\n"
            "Isolation Notice: Treat this invocation as a completely fresh, independent "
            "desk session. Do not carry over persona, conclusions, or biases from any "
            "other desk.\n\n"
            f"Task:\n{task_prompt.strip()}\n"
        )

    desk_id = str(desk).strip().lower().replace("-", "_")
    if not desk_id:
        raise ValueError("desk must be a DeskSpec or non-empty desk_id string")
    return (
        f"[ISOLATED DESK SESSION: {desk_id} | fresh-context subagent]\n"
        "Isolation Notice: Treat this invocation as a completely fresh, independent "
        "desk session. Do not carry over persona, conclusions, or biases from any "
        "other desk.\n\n"
        f"Task:\n{task_prompt.strip()}\n"
    )


@dataclass
class ProviderHealth:
    """Mutable health telemetry for a single physical AI provider."""

    provider: str
    healthy: bool = True
    consecutive_failures: int = 0
    total_failures: int = 0
    total_successes: int = 0
    last_error: str | None = None
    last_failure_kind: str | None = None
    unhealthy_until: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DeskRunRecord:
    """Audit record for a single logical desk execution via the provider pool."""

    logical_desk: str
    physical_provider: str | None
    attempt_providers: tuple[str, ...]
    failover_from: str | None
    failover_reason: str | None
    is_same_provider_subagent: bool
    status: str
    latency_ms: float
    error: str | None
    parsed_payload: Any = None
    raw_output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProviderPoolRouter:
    """Routes logical desks onto a pool of physical CLI providers.

    Features:
    - Diversity-first daily rotation so distinct desks use distinct healthy providers.
    - Per-provider health tracking (quota, rate-limit, timeout, error).
    - Automatic same-provider subagent failover: when a desk's assigned provider
      fails or is unhealthy, fail over to a healthy provider in a fresh-context
      isolated session with that desk's distinct prompt, even if that provider
      already serves another desk.
    - Graceful structured failure when all providers fail.
    """

    def __init__(
        self,
        *,
        runner: CLIProviderRunner | None = None,
        registry: DeskRegistry | None = None,
        providers: Sequence[str] | None = None,
        failure_threshold: int = 1,
        cooldown_seconds: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if isinstance(failure_threshold, bool) or failure_threshold < 1:
            raise ValueError("failure_threshold must be an integer >= 1")
        validated_cooldown = _validate_cooldown_seconds(cooldown_seconds)

        if runner is None:
            pool = tuple(
                _normalize_provider(p)
                for p in (providers if providers is not None else SUPPORTED_PROVIDERS)
            )
            if not pool:
                raise ValueError("providers must contain at least one provider")
            self.runner = CLIProviderRunner(providers=pool)
        else:
            self.runner = runner
            pool = tuple(
                _normalize_provider(p)
                for p in (providers if providers is not None else runner.providers)
            )
            if not pool:
                raise ValueError("providers must contain at least one provider")

        # Deduplicate while preserving order.
        self.providers: tuple[str, ...] = tuple(dict.fromkeys(pool))
        self.registry = registry or DeskRegistry()
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = validated_cooldown
        self._clock = clock
        self._lock = threading.RLock()
        self._health: dict[str, ProviderHealth] = {
            p: ProviderHealth(provider=p) for p in self.providers
        }

    def _refresh_cooldown_locked(self, health: ProviderHealth) -> None:
        if (
            not health.healthy
            and health.unhealthy_until is not None
            and self._clock() >= health.unhealthy_until
        ):
            health.healthy = True
            health.consecutive_failures = 0
            health.unhealthy_until = None

    def is_healthy(self, provider: str) -> bool:
        prov = _normalize_provider(provider)
        with self._lock:
            health = self._health.get(prov)
            if health is None:
                return False
            self._refresh_cooldown_locked(health)
            return health.healthy

    def healthy_providers(self) -> list[str]:
        with self._lock:
            result: list[str] = []
            for prov in self.providers:
                health = self._health[prov]
                self._refresh_cooldown_locked(health)
                if health.healthy:
                    result.append(prov)
            return result

    def _require_pool_provider(self, provider: str) -> str:
        prov = _normalize_provider(provider)
        if prov not in self._health:
            raise ValueError(
                f"Provider {prov!r} is not configured in router pool {self.providers}"
            )
        return prov

    def mark_unhealthy(
        self,
        provider: str,
        reason: str,
        *,
        failure_kind: str | None = None,
        cooldown_seconds: float | None = None,
    ) -> None:
        prov = self._require_pool_provider(provider)
        validated_cooldown = _validate_cooldown_seconds(cooldown_seconds)
        kind = failure_kind or classify_failure(reason)
        effective_cooldown = (
            self.cooldown_seconds if validated_cooldown is None else validated_cooldown
        )
        with self._lock:
            health = self._health[prov]
            health.healthy = False
            health.consecutive_failures += 1
            health.total_failures += 1
            health.last_error = reason
            health.last_failure_kind = kind
            health.unhealthy_until = (
                self._clock() + effective_cooldown
                if effective_cooldown is not None
                else None
            )

    def mark_healthy(self, provider: str) -> None:
        prov = self._require_pool_provider(provider)
        with self._lock:
            health = self._health[prov]
            health.healthy = True
            health.consecutive_failures = 0
            health.last_error = None
            health.last_failure_kind = None
            health.unhealthy_until = None

    def _record_success(self, provider: str) -> None:
        with self._lock:
            health = self._health[provider]
            health.healthy = True
            health.consecutive_failures = 0
            health.total_successes += 1
            health.last_error = None
            health.last_failure_kind = None
            health.unhealthy_until = None

    def _record_failure(self, provider: str, error: str) -> str:
        kind = classify_failure(error)
        with self._lock:
            health = self._health[provider]
            health.consecutive_failures += 1
            health.total_failures += 1
            health.last_error = error
            health.last_failure_kind = kind
            if (
                kind in _IMMEDIATE_UNHEALTHY_KINDS
                or health.consecutive_failures >= self.failure_threshold
            ):
                health.healthy = False
                health.unhealthy_until = (
                    self._clock() + self.cooldown_seconds
                    if self.cooldown_seconds is not None
                    else None
                )
        return kind

    def get_health(self, provider: str) -> ProviderHealth:
        prov = self._require_pool_provider(provider)
        with self._lock:
            health = self._health[prov]
            self._refresh_cooldown_locked(health)
            return ProviderHealth(**asdict(health))

    def health_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            snapshot: dict[str, dict[str, Any]] = {}
            for prov in self.providers:
                health = self._health[prov]
                self._refresh_cooldown_locked(health)
                snapshot[prov] = health.to_dict()
            return snapshot

    def _rotated_pool(
        self,
        pool: Sequence[str],
        *,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
    ) -> list[str]:
        if not pool:
            return []
        offset = _compute_rotation_offset(len(pool), run_date=run_date, seed=seed)
        return list(pool[offset:]) + list(pool[:offset])

    def assign_desks(
        self,
        desks: Sequence[DeskSpec | str],
        *,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
    ) -> dict[str, str]:
        """Assign each logical desk to a physical provider (diversity-first)."""
        healthy = self.healthy_providers()
        active_pool = healthy if healthy else list(self.providers)
        rotated = self._rotated_pool(active_pool, run_date=run_date, seed=seed)

        assignments: dict[str, str] = {}
        for idx, desk in enumerate(desks):
            desk_id, _ = self._resolve_desk(desk)
            assignments[desk_id] = rotated[idx % len(rotated)]
        return assignments

    def _resolve_desk(self, desk: DeskSpec | str) -> tuple[str, DeskSpec | str]:
        if isinstance(desk, DeskSpec):
            return desk.desk_id, desk
        desk_id = _normalize_desk_key(desk)
        try:
            resolved = self.registry.get(desk_id)
            return resolved.desk_id, resolved
        except KeyError:
            return desk_id, desk_id

    def run_desk(
        self,
        desk: DeskSpec | str,
        prompt: str,
        *,
        assigned_provider: str | None = None,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        parser: Callable[[str], Any] | None = None,
        timeout_seconds: float | None = None,
        active_providers: set[str] | frozenset[str] | None = None,
    ) -> DeskRunRecord:
        """Execute a logical desk with automatic same-provider subagent failover."""
        desk_id, resolved_desk = self._resolve_desk(desk)
        isolated_prompt = build_isolated_desk_prompt(resolved_desk, prompt)

        rotated_all = self._rotated_pool(self.providers, run_date=run_date, seed=seed)
        primary = (
            _normalize_provider(assigned_provider)
            if assigned_provider is not None
            else rotated_all[0]
        )

        # Build failover candidate list: primary first (if healthy), then remaining
        # healthy providers in rotated order.
        failover_from: str | None = None
        failover_reason: str | None = None
        candidates: list[str] = []

        if primary not in self._health:
            failover_from = primary
            failover_reason = (
                f"not_in_pool: provider {primary!r} is not configured in router pool {self.providers}"
            )
        elif self.is_healthy(primary):
            candidates.append(primary)
        else:
            primary_health = self.get_health(primary)
            failover_from = primary
            reason_kind = primary_health.last_failure_kind or "unhealthy"
            reason_detail = primary_health.last_error or "provider marked unhealthy"
            failover_reason = f"{reason_kind}: {reason_detail}"

        for prov in rotated_all:
            if prov != primary and self.is_healthy(prov):
                candidates.append(prov)

        if not candidates:
            err_msg = (
                f"All providers failed or unhealthy for desk {desk_id!r}; "
                f"last_reason={failover_reason or 'no healthy providers'}"
            )
            return DeskRunRecord(
                logical_desk=desk_id,
                physical_provider=None,
                attempt_providers=(),
                failover_from=failover_from,
                failover_reason=failover_reason,
                is_same_provider_subagent=False,
                status="failed",
                latency_ms=0.0,
                error=err_msg,
                parsed_payload=None,
                raw_output="",
            )

        attempts: list[str] = []
        errors: list[str] = []
        total_latency_ms = 0.0

        for provider in candidates:
            attempts.append(provider)
            try:
                result: ProviderCallResult = self.runner.invoke(
                    provider,
                    isolated_prompt,
                    parser=parser,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as exc:
                result = ProviderCallResult(
                    agent_name=provider,
                    ok=False,
                    parsed_payload=None,
                    raw_output="",
                    error=f"{provider} unexpected runner error: {exc}",
                    duration_ms=0.0,
                )

            total_latency_ms += float(result.duration_ms)

            if result.ok:
                self._record_success(provider)
                already_serving = (
                    active_providers is not None and provider in active_providers
                )
                is_subagent = (failover_from is not None) or already_serving
                return DeskRunRecord(
                    logical_desk=desk_id,
                    physical_provider=provider,
                    attempt_providers=tuple(attempts),
                    failover_from=failover_from,
                    failover_reason=failover_reason,
                    is_same_provider_subagent=is_subagent,
                    status="ok",
                    latency_ms=round(total_latency_ms, 3),
                    error=None,
                    parsed_payload=result.parsed_payload,
                    raw_output=result.raw_output,
                )

            err_text = result.error or f"{provider} returned failure without error text"
            failure_kind = self._record_failure(provider, err_text)
            errors.append(f"{provider} ({failure_kind}): {err_text}")
            if failover_from is None:
                failover_from = primary
                failover_reason = f"{failure_kind}: {err_text}"

        return DeskRunRecord(
            logical_desk=desk_id,
            physical_provider=None,
            attempt_providers=tuple(attempts),
            failover_from=failover_from,
            failover_reason=failover_reason,
            is_same_provider_subagent=False,
            status="failed",
            latency_ms=round(total_latency_ms, 3),
            error=f"All providers failed for desk {desk_id!r}: {'; '.join(errors)}",
            parsed_payload=None,
            raw_output="",
        )

    def run_desks(
        self,
        desks: Sequence[DeskSpec | str],
        prompts: Mapping[str, str] | Callable[[DeskSpec | str], str],
        *,
        run_date: date | datetime | str | None = None,
        seed: int | str | None = None,
        parser: Callable[[str], Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> list[DeskRunRecord]:
        """Run a panel of logical desks with diversity-first routing and failover."""
        assignments = self.assign_desks(desks, run_date=run_date, seed=seed)
        used_providers: set[str] = set()
        records: list[DeskRunRecord] = []

        for desk in desks:
            desk_id, resolved_desk = self._resolve_desk(desk)
            if callable(prompts):
                task_prompt = prompts(resolved_desk)
            else:
                if desk_id not in prompts:
                    raise KeyError(f"Missing prompt for desk {desk_id!r}")
                task_prompt = prompts[desk_id]

            record = self.run_desk(
                resolved_desk,
                task_prompt,
                assigned_provider=assignments[desk_id],
                run_date=run_date,
                seed=seed,
                parser=parser,
                timeout_seconds=timeout_seconds,
                active_providers=used_providers,
            )
            if record.status == "ok" and record.physical_provider is not None:
                used_providers.add(record.physical_provider)
            records.append(record)

        return records
