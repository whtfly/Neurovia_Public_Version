"""Provider-independent track identity models."""

from __future__ import annotations

from dataclasses import dataclass
import math


@dataclass(frozen=True, slots=True)
class TrackCandidate:
    """A provider's metadata claim about one recording or composition."""

    artist: str
    title: str
    provider: str
    provider_track_id: str | None = None
    album: str | None = None
    duration_seconds: float | None = None
    isrc: str | None = None
    explicit: bool | None = None
    url: str | None = None

    def __post_init__(self) -> None:
        """Reject incomplete identity claims and normalize optional strings."""
        artist = self.artist.strip()
        title = self.title.strip()
        provider = self.provider.strip().casefold()
        if not artist or not title or not provider:
            raise ValueError("Track candidate requires artist, title, and provider")
        object.__setattr__(self, "artist", artist)
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "provider", provider)
        for field_name in ("provider_track_id", "album", "isrc", "url"):
            value = getattr(self, field_name)
            if isinstance(value, str):
                object.__setattr__(self, field_name, value.strip() or None)
        if self.duration_seconds is not None:
            if (
                isinstance(self.duration_seconds, bool)
                or not isinstance(self.duration_seconds, (int, float))
                or not math.isfinite(self.duration_seconds)
                or self.duration_seconds <= 0
            ):
                object.__setattr__(self, "duration_seconds", None)


@dataclass(frozen=True, slots=True)
class CanonicalTrack:
    """Resolved provider-independent identity used by acquisition and caches."""

    artist: str
    title: str
    confidence: float
    isrc: str | None = None
    album: str | None = None
    duration_seconds: float | None = None
    explicit: bool | None = None
    provider_ids: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Enforce usable identity and a finite normalized confidence score."""
        artist = self.artist.strip()
        title = self.title.strip()
        if not artist or not title:
            raise ValueError("Canonical track requires artist and title")
        if (
            isinstance(self.confidence, bool)
            or not isinstance(self.confidence, (int, float))
            or not math.isfinite(self.confidence)
            or not 0.0 <= self.confidence <= 1.0
        ):
            raise ValueError("Track confidence must be finite and between 0 and 1")
        object.__setattr__(self, "artist", artist)
        object.__setattr__(self, "title", title)
        if self.duration_seconds is not None and (
            isinstance(self.duration_seconds, bool)
            or not isinstance(self.duration_seconds, (int, float))
            or not math.isfinite(self.duration_seconds)
            or self.duration_seconds <= 0
        ):
            object.__setattr__(self, "duration_seconds", None)
        if isinstance(self.isrc, str):
            object.__setattr__(self, "isrc", self.isrc.strip().upper() or None)
        object.__setattr__(
            self,
            "provider_ids",
            tuple(
                (str(provider).strip().casefold(), str(track_id).strip())
                for provider, track_id in self.provider_ids
                if str(provider).strip() and str(track_id).strip()
            ),
        )
