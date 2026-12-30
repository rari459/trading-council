"""Bounded produce -> review -> revise loop capability.

Extracted after both Trading Council (``trading-council/neuros.yaml``) and
Interview Helper (``interview-helper/neuros.yaml``) declared
``limits.max_review_rounds: 2``.

Uses only NeurOs SDK primitives (``agent`` and ``approval``), so every round
benefits from SHA-256 input-hash caching (0-token skip), local/DBOS
checkpointing, and Paperclip inbox escalation on exhaustion.
"""

from __future__ import annotations

from typing import Any, Callable

from workflows._neuros_compat import neuros


def bounded_review_loop(
    name: str,
    *,
    producer_fn: Callable[..., Any],
    reviewer_fn: Callable[..., Any],
    producer_inputs: dict[str, Any] | None = None,
    reviewer_inputs: dict[str, Any] | None = None,
    max_rounds: int = 2,
    producer_schema: dict | None = None,
    reviewer_schema: dict | None = None,
    escalate_on_exhaustion: bool = False,
    cache: bool = True,
) -> dict[str, Any]:
    """Run a bounded produce -> review loop for at most ``max_rounds`` iterations.

    Each round:
      1. Calls ``neuros.agent(f"{name}:produce:{round_num}", ...)`` with
         ``producer_inputs`` plus ``round`` and ``feedback`` (``None`` on round 1).
      2. Calls ``neuros.agent(f"{name}:review:{round_num}", ...)`` with
         ``reviewer_inputs`` plus ``round`` and ``draft``.
      3. Stops immediately when ``review.get("approved")`` is truthy.

    If all ``max_rounds`` complete without approval:
      - When ``escalate_on_exhaustion=True``, pauses via ``neuros.approval()``
        so a human can review in the Paperclip inbox.  If approved, returns
        ``status="escalated_approved"``.
      - Otherwise returns ``status="exhausted"`` with the latest draft and full
        review history.
    """
    if max_rounds < 1:
        raise ValueError(f"max_rounds must be >= 1, got {max_rounds}")

    base_producer_inputs = dict(producer_inputs or {})
    base_reviewer_inputs = dict(reviewer_inputs or {})

    feedback: str | None = None
    draft: Any = None
    reviews: list[dict[str, Any]] = []

    for round_num in range(1, max_rounds + 1):
        p_inputs = {
            **base_producer_inputs,
            "round": round_num,
            "feedback": feedback,
        }
        draft = neuros.agent(
            f"{name}:produce:{round_num}",
            fn=producer_fn,
            inputs=p_inputs,
            role=f"{name}:producer",
            schema=producer_schema,
            cache=cache,
        )

        r_inputs = {
            **base_reviewer_inputs,
            "round": round_num,
            "draft": draft,
        }
        review = neuros.agent(
            f"{name}:review:{round_num}",
            fn=reviewer_fn,
            inputs=r_inputs,
            role=f"{name}:reviewer",
            schema=reviewer_schema,
            cache=cache,
        )
        if not isinstance(review, dict) or "approved" not in review:
            raise ValueError(
                f"Reviewer for '{name}' round {round_num} must return a dict with 'approved' key."
            )

        reviews.append({"round": round_num, **review})

        if review["approved"]:
            return {
                "status": "approved",
                "rounds": round_num,
                "output": draft,
                "reviews": reviews,
            }

        feedback = str(review.get("feedback") or "")

    if escalate_on_exhaustion:
        neuros.approval(
            f"{name}:review-exhausted",
            summary=(
                f"Bounded review loop '{name}' exhausted {max_rounds} rounds "
                f"without reviewer approval."
            ),
            details={
                "name": name,
                "max_rounds": max_rounds,
                "last_feedback": feedback,
                "reviews": reviews,
            },
        )
        return {
            "status": "escalated_approved",
            "rounds": max_rounds,
            "output": draft,
            "reviews": reviews,
        }

    return {
        "status": "exhausted",
        "rounds": max_rounds,
        "output": draft,
        "reviews": reviews,
    }
