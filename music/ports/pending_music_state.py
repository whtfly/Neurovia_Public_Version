"""Port for the short-lived Telegram active input mode state."""

from __future__ import annotations

from collections.abc import Hashable, Mapping
from typing import Any, Protocol


class PendingMusicState(Protocol):
    """Contract for scoped active input modes."""

    def get(self, key: Hashable, default: Any = None) -> Any:
        """Return an active mode without creating one."""
        ...

    def set(
        self,
        key: Hashable,
        mode: str,
        *,
        ttl_seconds: float | None = None,
        sliding: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> Any:
        """Set a mode with per-entry expiry and routing metadata."""
        ...

    def peek_state(self, key: Hashable) -> Any:
        """Read mode metadata without extending its lifetime."""
        ...

    def consume_state(self, key: Hashable, *, expected_session_id: str | None = None) -> Any:
        """Atomically claim a mode once."""
        ...

    def pop(self, key: Hashable, default: Any = None) -> Any:
        """Remove a pending mode and return its name."""
        ...
