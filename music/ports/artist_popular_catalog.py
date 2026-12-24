"""Port for retrieving normalized popular tracks for an artist."""

from __future__ import annotations

import threading
from typing import Protocol

from music.domain.models.search_deadline import SearchDeadline


class PopularArtistTrack(Protocol):
    """Normalized track metadata consumed by the Telegram presentation."""

    title: str
    artist: str
    duration_seconds: int | None


class PopularArtistResult(Protocol):
    """Artist catalog result exposed to application/presentation callers."""

    artist: str
    tracks: tuple[PopularArtistTrack, ...]


class ArtistPopularCatalog(Protocol):
    """Capability for retrieving an artist's popular tracks."""

    def get_popular_tracks(
        self,
        query: str,
        *,
        deadline: SearchDeadline | None = None,
        cancel_event: threading.Event | None = None,
    ) -> PopularArtistResult:
        """Return validated tracks while honoring the caller's deadline and cancellation."""
        ...
