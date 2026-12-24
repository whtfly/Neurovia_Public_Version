"""Monotonic deadline shared by one search stage and its provider calls."""

import math
import time
from dataclasses import dataclass


def _finite_seconds(value: float, name: str) -> float:
    """Normalize a finite numeric duration or monotonic timestamp."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    try:
        normalized = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number") from exc
    if not math.isfinite(normalized):
        raise ValueError(f"{name} must be a finite number")
    return normalized


@dataclass(frozen=True, slots=True)
class SearchDeadline:
    """Absolute monotonic deadline safe to pass across worker boundaries."""

    expires_at: float

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "expires_at",
            _finite_seconds(self.expires_at, "expires_at"),
        )

    @classmethod
    def after(
        cls, timeout_seconds: float, *, now: float | None = None
    ) -> "SearchDeadline":
        """Create a deadline from a positive duration."""
        duration = _finite_seconds(timeout_seconds, "timeout_seconds")
        if duration <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        current = time.monotonic() if now is None else _finite_seconds(now, "now")
        expires_at = current + duration
        if not math.isfinite(expires_at):
            raise ValueError("deadline expiration must be finite")
        return cls(expires_at)

    def remaining_seconds(self, *, now: float | None = None) -> float:
        """Return non-negative time remaining."""
        current = time.monotonic() if now is None else _finite_seconds(now, "now")
        remaining = self.expires_at - current
        if not math.isfinite(remaining):
            raise ValueError("remaining deadline duration must be finite")
        return max(0.0, remaining)

    def expired(self, *, now: float | None = None) -> bool:
        """Whether the deadline has elapsed."""
        return self.remaining_seconds(now=now) <= 0

    def child(
        self, timeout_seconds: float, *, now: float | None = None
    ) -> "SearchDeadline":
        """Create a provider deadline capped by the stage deadline."""
        duration = _finite_seconds(timeout_seconds, "timeout_seconds")
        if duration <= 0:
            raise ValueError("timeout_seconds must be finite and positive")
        current = time.monotonic() if now is None else _finite_seconds(now, "now")
        child_expiration = current + duration
        if not math.isfinite(child_expiration):
            raise ValueError("deadline expiration must be finite")
        return SearchDeadline(min(self.expires_at, child_expiration))
