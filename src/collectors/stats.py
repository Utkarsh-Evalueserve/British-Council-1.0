"""Shared counters for the run report."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CollectStats:
    """Counters for the run report."""
    queries_attempted: int = 0
    queries_ok: int = 0
    articles_found: int = 0
    articles_new: int = 0
    outside_lookback: int = 0
    robots_blocked: int = 0
    errors: int = 0
    error_messages: list[str] = field(default_factory=list)
