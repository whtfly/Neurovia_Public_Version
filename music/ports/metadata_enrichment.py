"""Port for bounded artist metadata lookup in lyrics catalogs."""

from __future__ import annotations

import threading
from typing import Any, Protocol


class TrackArtistLookupPort(Protocol):
    """Find catalog records for a canonical title without owning provider I/O."""

    def lookup_artist_candidates(
        self,
        canonical_title: str,
        *,
        query_hint: str = "",
        limit: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Return title, artist, duration and optional lyrics for candidate records."""
        ...
