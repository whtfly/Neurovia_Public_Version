"""Port for the short-lived Telegram music interaction mode state."""

from __future__ import annotations

from collections.abc import Hashable
from typing import Any, Protocol


class PendingMusicState(Protocol):
    """Minimal mapping-like state used by Telegram music workflows."""

    def get(self, key: Hashable, default: Any = None) -> Any:
        """Return the active mode for a key without creating one."""
        ...

    def set(self, key: Hashable, mode: str) -> Any:
        """Set the active interaction mode for a scoped user."""
        ...

    def pop(self, key: Hashable, default: Any = None) -> Any:
        """Remove a pending mode and return its previous value."""
        ...
