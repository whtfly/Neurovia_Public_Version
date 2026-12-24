"""Port for public music metadata catalogues."""

from __future__ import annotations

from typing import Protocol

from music.domain.models.track_identity import TrackCandidate
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome


class TrackCatalog(Protocol):
    """Search structured artist/title metadata without owning resolution policy."""

    @property
    def provider_name(self) -> str:
        """Return the stable provider identifier."""

    def search(
        self,
        query: str,
        *,
        limit: int,
        deadline: SearchDeadline,
    ) -> ProviderOutcome[TrackCandidate]:
        """Return candidates or an explicit empty/degraded provider outcome."""
