"""In-memory usage tracking — Section 7.2's "usage tracking"/"token
accounting"/"cost estimation". In-memory only: no database is wired yet
(Stage F/persistence), so this does not survive a restart. That is an
honest, stated limitation, not a design goal.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone


@dataclass
class UsageRecord:
    model: str
    provider_name: str
    success: bool
    retryable_failure: bool
    latency_ms: float
    tokens: int
    recorded_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class UsageTracker:
    """Totals cover every call since startup; `all()` returns only the
    latest `max_records`, so memory stays bounded."""

    def __init__(self, max_records: int = 5_000) -> None:
        self._records: deque[UsageRecord] = deque(maxlen=max_records)
        self._calls: Counter[str] = Counter()
        self._successes: Counter[str] = Counter()
        self._tokens: Counter[str] = Counter()

    def record(self, record: UsageRecord) -> None:
        self._records.append(record)
        self._calls[record.model] += 1
        self._successes[record.model] += record.success
        self._tokens[record.model] += record.tokens

    def all(self) -> list[UsageRecord]:
        return list(self._records)

    def total_tokens(self, model: str | None = None) -> int:
        return self._tokens.total() if model is None else self._tokens[model]

    def success_rate(self, model: str | None = None) -> float | None:
        calls = self._calls.total() if model is None else self._calls[model]
        if not calls:
            return None
        return (self._successes.total() if model is None else self._successes[model]) / calls
