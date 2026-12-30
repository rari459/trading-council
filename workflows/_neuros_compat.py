"""Optional NeurOs SDK compatibility shim for standalone execution.

When the ``neuros`` package is installed (e.g. under NeurOs runtime or
``tests/test_workflows.py``), workflows use the real ``neuros`` SDK unchanged.
When ``neuros`` is not installed in the current Python environment (e.g.
standalone ``/opt/neuros/venv``), this module provides lightweight local
equivalents for ``workflow``, ``step``, ``agent``, ``approval``, and ``artifact``.
"""

from __future__ import annotations

from typing import Any, Callable

try:
    import neuros as _real_neuros
except ModuleNotFoundError:  # pragma: no cover - exercised when neuros is absent
    _real_neuros = None

try:
    from neuros.runtime import ApprovalRejected
except (ModuleNotFoundError, ImportError):  # pragma: no cover - exercised when neuros is absent

    class ApprovalRejected(Exception):
        """Fallback exception matching ``neuros.runtime.ApprovalRejected``."""

        def __init__(
            self,
            message: str = "Approval rejected",
            *,
            paperclip_issue_id: str | None = None,
        ) -> None:
            super().__init__(message)
            self.paperclip_issue_id = paperclip_issue_id


class _StandaloneNeuros:
    """Minimal local fallback matching the neuros SDK primitives used in workflows."""

    @staticmethod
    def workflow(
        name: str | None = None,
        project: str | None = None,
        token_budget: int | None = None,
        **_: Any,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            return fn

        return decorator

    @staticmethod
    def step(
        name: str,
        *,
        fn: Callable[..., Any],
        args: list[Any] | tuple[Any, ...] | None = None,
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        return fn(*(args or ()), **(kwargs or {}))

    @staticmethod
    def agent(
        name: str,
        *,
        fn: Callable[..., Any],
        inputs: dict[str, Any] | None = None,
        **_: Any,
    ) -> Any:
        result = fn(**(inputs or {}))
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], int):
            return result[0]
        return result

    @staticmethod
    def approval(
        name: str,
        *,
        summary: str = "",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "status": "pending",
            "summary": summary,
            "details": details or {},
        }

    @staticmethod
    def artifact(
        name: str,
        *,
        kind: str = "generic",
        content: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "kind": kind,
            "content": content,
            "metadata": metadata or {},
            "run_id": "standalone",
        }


neuros: Any = _real_neuros if _real_neuros is not None else _StandaloneNeuros()
