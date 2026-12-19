"""Reusable NeurOs workflow capabilities shared by 2+ projects.

Per AGENTS.md and docs/DESIGN_DELTA_V0_2.md:
- No domain code lives here.
- Capabilities are extracted only after 2+ projects (e.g. Trading Council and
  Interview Helper) share the pattern.
"""

from .review_loop import bounded_review_loop

__all__ = ["bounded_review_loop"]
