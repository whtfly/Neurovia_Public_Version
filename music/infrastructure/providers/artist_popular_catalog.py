"""Получение популярных треков исполнителя из iTunes и YouTube Music."""

import logging
import re
import threading
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Callable

import requests

from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderStatus
from music.domain.text_normalization import normalize_text, transliterate_words
from music.infrastructure.cache.single_flight import (
    SingleFlightCancelled,
    SingleFlightGroup,
    SingleFlightTimeout,
)
from music.infrastructure.providers.itunes_catalog import ITunesCatalog
from music.ports.artist_popular_catalog import ArtistPopularCatalog


logger = logging.getLogger("music.artist_popular")

DEFAULT_CACHE_TTL = 24 * 60 * 60
PARTIAL_CACHE_TTL_SECONDS = 15 * 60
SPARSE_CACHE_TTL_SECONDS = 60
MAX_CACHE_ENTRIES = 1000
TRACK_LIMIT = 10
ARTIST_CACHE_NAMESPACE = "artist-popular-v7"
YTMUSIC_REQUEST_TIMEOUT = (3.05, 10.0)


@dataclass(frozen=True)
class PopularArtistTrack:
    """Normalized track metadata returned by the artist catalog."""

    title: str
    artist: str
    duration_seconds: int | None = None


class ArtistPopularNotFound(LookupError):
    """Raised when the provider cannot supply usable popular tracks."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class PopularArtistResult:
    """Artist name and immutable list of normalized popular tracks."""

    artist: str
    tracks: tuple[PopularArtistTrack, ...]


class ArtistPopularTracksService(ArtistPopularCatalog):
    """Изолированный адаптер над публичными музыкальными каталогами."""

    def __init__(
        self,
        cache_ttl: int = DEFAULT_CACHE_TTL,
        client_factory: Callable | None = None,
        cache=None,
        itunes_catalog: ITunesCatalog | None = None,
    ) -> None:
        self.cache_ttl = max(0, int(cache_ttl))
        self._client_factory = client_factory
        self._cache = cache
        self._itunes_catalog = (
            itunes_catalog
            if itunes_catalog is not None
            else ITunesCatalog()
            if client_factory is None
            else None
        )
        self._single_flight: SingleFlightGroup[str, PopularArtistResult] = (
            SingleFlightGroup()
        )

    @staticmethod
    def _ensure_lookup_active(
        deadline: SearchDeadline | None,
        cancel_event: threading.Event | None,
    ) -> None:
        """Stop before another provider stage when its owner cancelled or expired."""
        if cancel_event is not None and cancel_event.is_set():
            raise SingleFlightCancelled("Artist lookup was cancelled")
        if deadline is not None and deadline.expired(now=time.monotonic()):
            raise SingleFlightTimeout("Artist lookup deadline expired")

    def _create_client(
        self,
        *,
        deadline: SearchDeadline | None = None,
        cancel_event: threading.Event | None = None,
    ):
        factory = self._client_factory
        if factory is None:
            from ytmusicapi import YTMusic

            self._ensure_lookup_active(deadline, cancel_event)
            session = requests.Session()
            original_request = session.request

            def request_with_budget(method, url, **kwargs):
                """Apply the active provider-stage budget to one HTTP request."""
                active_deadline = deadline
                self._ensure_lookup_active(active_deadline, cancel_event)
                if active_deadline is None:
                    kwargs["timeout"] = YTMUSIC_REQUEST_TIMEOUT
                else:
                    remaining = active_deadline.remaining_seconds(now=time.monotonic())
                    if remaining <= 0:
                        raise SingleFlightTimeout(
                            "Artist lookup deadline expired before HTTP request"
                        )
                    connect_timeout = min(
                        YTMUSIC_REQUEST_TIMEOUT[0],
                        remaining * 0.25,
                    )
                    read_timeout = min(
                        YTMUSIC_REQUEST_TIMEOUT[1],
                        max(0.001, remaining - connect_timeout),
                    )
                    kwargs["timeout"] = (connect_timeout, read_timeout)
                response = original_request(method, url, **kwargs)
                self._ensure_lookup_active(active_deadline, None)
                return response

            session.request = request_with_budget
            try:
                client = YTMusic(requests_session=session)
            except Exception:
                try:
                    session.close()
                except Exception:
                    logger.debug(
                        "Не удалось закрыть HTTP-сессию после ошибки создания YTMusic.",
                        exc_info=True,
                    )
                raise
            return client, session
        self._ensure_lookup_active(deadline, cancel_event)
        return factory(), None

    @staticmethod
    def _artist_name(item: dict) -> str:
        return str(item.get("artist") or item.get("title") or "").strip()

    @staticmethod
    def _artist_match_score(expected: str, actual: str) -> float:
        """Compare artist names across punctuation, case and Cyrillic transliteration."""
        expected_normalized = normalize_text(expected)
        actual_normalized = normalize_text(actual)
        if not expected_normalized or not actual_normalized:
            return 0.0

        expected_variants = {
            expected_normalized,
            transliterate_words(expected_normalized),
        }
        actual_variants = {
            actual_normalized,
            transliterate_words(actual_normalized),
        }
        score = max(
            SequenceMatcher(None, left, right).ratio()
            for left in expected_variants
            for right in actual_variants
        )
        allowed_artist_suffixes = {
            "official",
            "topic",
            "vevo",
            "records",
            "recordings",
            "music",
        }
        for left in expected_variants:
            left_tokens = set(left.split())
            if not left_tokens:
                continue
            for right in actual_variants:
                right_tokens = set(right.split())
                extra_tokens = right_tokens - left_tokens
                if (
                    left_tokens <= right_tokens
                    and extra_tokens <= allowed_artist_suffixes
                ):
                    score = max(score, 0.9)
        return score

    @classmethod
    def _artist_matches(cls, expected: str, actual: str) -> bool:
        """Require a strong artist identity match before using catalog data."""
        return cls._artist_match_score(expected, actual) >= 0.84

    @classmethod
    def _track_artist_matches(cls, track: dict, expected_artist: str) -> bool:
        """Accept tracks only when provider artist metadata includes the requested artist."""
        artists = track.get("artists") or []
        if not isinstance(artists, (list, tuple)):
            artists = []
        names = [
            str(item.get("name") or "").strip()
            for item in artists
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if not names and track.get("artist"):
            names = [str(track["artist"]).strip()]
        # Missing credits cannot establish that a recording belongs to this artist.
        return bool(names) and any(
            cls._artist_matches(expected_artist, name) for name in names
        )

    @staticmethod
    def _is_alternative_version(title: str) -> bool:
        """Reject remixes, covers, live recordings and clearly labelled alternate editions."""
        normalized = normalize_text(title)
        markers = (
            "remix",
            "re mix",
            "hardtekk",
            "nightcore",
            "sped up",
            "speed up",
            "slowed",
            "slowed reverb",
            "bootleg",
            "mashup",
            "mash up",
            "8d",
            "bass boosted",
            "reverb edit",
            "live at",
            "live from",
            "live in",
            "live version",
            "live recording",
            "live session",
            "cover by",
            "cover of",
            "cover version",
        )
        padded = f" {normalized} "
        if any(f" {marker} " in padded for marker in markers):
            return True

        # Common alternate recording labels are often supplied as suffixes or
        # parentheticals. Restrict these labels to the title ending so ordinary
        # titles such as "Live Forever" are not discarded.
        alternate_suffixes = (
            r"acoustic",
            r"a\s+cappella",
            r"cover(?:\s+version)?",
            r"demo",
            r"edit",
            r"extended",
            r"instrumental",
            r"karaoke",
            r"live",
            r"piano",
            r"remaster(?:ed)?",
            r"stripped",
            r"unplugged",
        )
        suffix_pattern = "|".join(alternate_suffixes)
        if re.search(
            rf"(?:\s[-–—:]\s|\s)\(?\s*(?:{suffix_pattern})"
            rf"(?:\s+version)?\s*\)?$",
            title,
            flags=re.IGNORECASE,
        ):
            return True

        # "Cover" is also an ordinary word in legitimate titles (for example,
        # "Cover Me"). Treat it as a version label only at the end of a title.
        return normalized == "cover" or normalized.endswith(" cover")

    @staticmethod
    def _track_artist(track: dict, fallback: str) -> str:
        artists = track.get("artists") or []
        if not isinstance(artists, (list, tuple)):
            artists = []
        names = [
            str(item.get("name") or "").strip()
            for item in artists
            if isinstance(item, dict)
        ]
        if not names and track.get("artist"):
            names = [str(track["artist"]).strip()]
        return ", ".join(name for name in names if name) or fallback

    @staticmethod
    def _duration_seconds(track: dict) -> int | None:
        value = track.get("duration_seconds")
        if value is None:
            value = track.get("duration")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                seconds = int(value)
            except (OverflowError, ValueError):
                return None
            return seconds if seconds > 0 else None
        if isinstance(value, str):
            parts = value.strip().split(":")
            if parts and all(part.isdigit() for part in parts):
                seconds = 0
                try:
                    for part in parts:
                        seconds = seconds * 60 + int(part)
                except (ValueError, OverflowError):
                    return None
                return seconds if seconds > 0 else None
        return None

    @staticmethod
    def _extract_tracks(
        client,
        artist_info: dict,
        artist_name: str,
        *,
        deadline: SearchDeadline | None = None,
        session=None,
    ):
        songs = artist_info.get("songs") or {}
        if not isinstance(songs, dict):
            raise ArtistPopularNotFound(
                f"У исполнителя «{artist_name}» получен некорректный список популярных треков.",
                reason="empty_api_response",
            )
        profile_tracks = songs.get("results") or []
        if not isinstance(profile_tracks, list):
            profile_tracks = []

        normalized = []
        seen = set()
        rejected_invalid = 0
        rejected_artist = 0
        rejected_version = 0
        duplicates = 0

        def add_tracks(items: list) -> None:
            nonlocal rejected_invalid, rejected_artist, rejected_version, duplicates
            for item in items:
                if len(normalized) >= TRACK_LIMIT:
                    break
                if not isinstance(item, dict):
                    rejected_invalid += 1
                    continue
                title = str(item.get("title") or "").strip()
                if not title:
                    rejected_invalid += 1
                    continue
                if not ArtistPopularTracksService._track_artist_matches(
                    item, artist_name
                ):
                    rejected_artist += 1
                    continue
                if ArtistPopularTracksService._is_alternative_version(title):
                    rejected_version += 1
                    continue
                artist = ArtistPopularTracksService._track_artist(item, artist_name)
                duration = ArtistPopularTracksService._duration_seconds(item)
                if duration is not None and duration > 900:
                    rejected_invalid += 1
                    continue
                key = (normalize_text(title), normalize_text(artist))
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                normalized.append(
                    PopularArtistTrack(
                        title=title,
                        artist=artist,
                        duration_seconds=duration,
                    )
                )

        # Profile results are already ranked for this artist. Validate them
        # first and avoid the slower browse-playlist request when they fill Top 10.
        add_tracks(profile_tracks)
        playlist_tracks: list = []
        playlist_error: Exception | None = None
        browse_id = songs.get("browseId")
        if browse_id and len(normalized) < TRACK_LIMIT:
            playlist_deadline = deadline.child(2.5) if deadline is not None else None
            try:
                ArtistPopularTracksService._ensure_lookup_active(
                    playlist_deadline,
                    None,
                )
                playlist = client.get_playlist(
                    browse_id,
                    limit=TRACK_LIMIT - len(normalized),
                )
                ArtistPopularTracksService._ensure_lookup_active(
                    playlist_deadline,
                    None,
                )
            except SingleFlightCancelled:
                raise
            except SingleFlightTimeout as exc:
                if not normalized:
                    raise
                playlist_error = exc
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][PLAYLIST_BUDGET_EXPIRED] "
                    "artist_len=%s profile_tracks=%s",
                    len(artist_name),
                    len(normalized),
                )
            except Exception as exc:
                playlist_error = exc
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][PLAYLIST_FALLBACK] artist_len=%s "
                    "profile_tracks=%s error=%s",
                    len(artist_name),
                    len(normalized),
                    type(exc).__name__,
                )
            else:
                if isinstance(playlist, dict) and isinstance(
                    playlist.get("tracks"), list
                ):
                    playlist_tracks = playlist["tracks"]
                    add_tracks(playlist_tracks)

        logger.info(
            "[MUSIC][ARTIST_POPULAR][TRACKS_NORMALIZED] artist_len=%s "
            "profile_count=%s playlist_count=%s selected=%s invalid=%s "
            "artist_mismatch=%s alternative_version=%s duplicates=%s",
            len(artist_name),
            len(profile_tracks),
            len(playlist_tracks),
            len(normalized),
            rejected_invalid,
            rejected_artist,
            rejected_version,
            duplicates,
        )
        if not normalized:
            if playlist_error is not None:
                raise playlist_error
            raise ArtistPopularNotFound(
                f"У исполнителя «{artist_name}» получены только пустые или некорректные записи.",
                reason=(
                    "empty_api_response"
                    if not profile_tracks and not playlist_tracks
                    else "filtered"
                ),
            )
        return tuple(normalized)

    @classmethod
    def _normalize_cached_tracks(
        cls,
        raw_tracks,
        expected_artist: str,
    ) -> tuple[PopularArtistTrack, ...]:
        """Apply provider-equivalent validation to persisted Top-10 records."""
        if not isinstance(raw_tracks, (list, tuple)):
            return ()
        normalized = []
        seen = set()
        for item in raw_tracks:
            if len(normalized) >= TRACK_LIMIT:
                break
            if not isinstance(item, dict):
                continue
            raw_title = item.get("title")
            raw_artist = item.get("artist")
            if not isinstance(raw_title, str):
                continue
            if raw_artist is not None and not isinstance(raw_artist, str):
                continue
            title = raw_title.strip()
            if not title or cls._is_alternative_version(title):
                continue
            duration = cls._duration_seconds(item)
            if duration is not None and duration > 900:
                continue
            artist = (raw_artist or expected_artist).strip()
            if not artist or not cls._artist_matches(expected_artist, artist):
                continue
            key = (normalize_text(title), normalize_text(artist))
            if key in seen:
                continue
            seen.add(key)
            normalized.append(
                PopularArtistTrack(
                    title=title,
                    artist=artist,
                    duration_seconds=cls._duration_seconds(item),
                )
            )
        return tuple(normalized)

    def get_popular_tracks(
        self,
        query: str,
        *,
        deadline: SearchDeadline | None = None,
        cancel_event: threading.Event | None = None,
    ) -> PopularArtistResult:
        """Read persistent cache or share one provider lookup among concurrent callers."""
        query = " ".join(str(query or "").split())
        if not query:
            raise ValueError("Укажи имя исполнителя.")

        operation_deadline = deadline or SearchDeadline.after(15.0)
        self._ensure_lookup_active(operation_deadline, cancel_event)
        cache_key = normalize_text(query)
        cache_query = f"{ARTIST_CACHE_NAMESPACE} {query}"
        partial_fallback = None
        if self._cache is not None and self.cache_ttl > 0:
            try:
                cached = self._cache.get_artist_popular(
                    cache_query,
                    ttl_seconds=self.cache_ttl,
                )
            except Exception as exc:
                cached = None
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][CACHE_UNAVAILABLE] "
                    "operation=read error_type=%s",
                    type(exc).__name__,
                )
            if cached is not None and not isinstance(cached, dict):
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][CACHE_REJECTED] "
                    "query_len=%s reason=invalid_payload",
                    len(query),
                )
                cached = None
            if cached is not None:
                cached_artist = str(cached.get("artist") or query).strip()
                if not self._artist_matches(query, cached_artist):
                    logger.warning(
                        "[MUSIC][ARTIST_POPULAR][CACHE_REJECTED] query_len=%s reason=artist_mismatch",
                        len(query),
                    )
                    clear = getattr(self._cache, "clear_artist_popular", None)
                    if callable(clear):
                        try:
                            clear(cache_query)
                        except Exception as exc:
                            logger.warning(
                                "[MUSIC][ARTIST_POPULAR][CACHE_UNAVAILABLE] "
                                "operation=clear error_type=%s",
                                type(exc).__name__,
                            )
                    cached = None
                raw_cached_tracks = (cached or {}).get("tracks") or []
                cached_tracks = self._normalize_cached_tracks(
                    raw_cached_tracks,
                    cached_artist,
                )
                if cached_tracks and cached is not None:
                    self._ensure_lookup_active(operation_deadline, cancel_event)
                    cached_result = PopularArtistResult(
                        artist=cached_artist,
                        tracks=cached_tracks,
                    )
                    if len(cached_tracks) >= TRACK_LIMIT:
                        logger.info(
                            "[MUSIC][ARTIST_POPULAR][CACHE_HIT] query_len=%s tracks=%s",
                            len(query),
                            len(cached_tracks),
                        )
                        return cached_result
                    if len(cached_tracks) >= 5:
                        try:
                            fresh_partial = self._cache.get_artist_popular(
                                cache_query,
                                ttl_seconds=min(
                                    self.cache_ttl,
                                    PARTIAL_CACHE_TTL_SECONDS,
                                ),
                            )
                        except Exception as exc:
                            fresh_partial = None
                            logger.warning(
                                "[MUSIC][ARTIST_POPULAR][CACHE_UNAVAILABLE] "
                                "operation=partial_read error_type=%s",
                                type(exc).__name__,
                            )
                        if isinstance(fresh_partial, dict):
                            fresh_artist = str(
                                fresh_partial.get("artist") or cached_artist
                            ).strip()
                            fresh_tracks = self._normalize_cached_tracks(
                                fresh_partial.get("tracks") or [],
                                fresh_artist,
                            )
                            if (
                                len(fresh_tracks) >= 5
                                and self._artist_matches(query, fresh_artist)
                            ):
                                logger.info(
                                    "[MUSIC][ARTIST_POPULAR][CACHE_PARTIAL_HIT] "
                                    "query_len=%s tracks=%s ttl=%s",
                                    len(query),
                                    len(fresh_tracks),
                                    PARTIAL_CACHE_TTL_SECONDS,
                                )
                                return PopularArtistResult(
                                    artist=fresh_artist,
                                    tracks=fresh_tracks,
                                )
                    partial_fallback = cached_result
                    logger.info(
                        "[MUSIC][ARTIST_POPULAR][CACHE_PARTIAL_STALE] "
                        "query_len=%s tracks=%s target=%s action=refresh",
                        len(query),
                        len(cached_tracks),
                        TRACK_LIMIT,
                    )

        def fetch_and_cache() -> PopularArtistResult:
            # SingleFlight has already checked this caller before electing its
            # leader. From this point the operation belongs to all current waiters.
            self._ensure_lookup_active(operation_deadline, None)
            result = self._fetch_popular_tracks(
                query,
                deadline=operation_deadline,
            )
            # Once a SingleFlight leader starts provider I/O, its caller
            # cancellation must not abort work shared with other waiters.
            self._ensure_lookup_active(operation_deadline, None)

            if (
                self._cache is not None
                and self.cache_ttl > 0
                and result.tracks
            ):
                try:
                    cache_target = cache_query
                    if len(result.tracks) >= TRACK_LIMIT:
                        cache_ttl = self.cache_ttl
                    elif len(result.tracks) >= 5:
                        cache_ttl = min(
                            self.cache_ttl,
                            PARTIAL_CACHE_TTL_SECONDS,
                        )
                    else:
                        cache_ttl = min(
                            self.cache_ttl,
                            SPARSE_CACHE_TTL_SECONDS,
                        )
                    self._cache.set_artist_popular(
                        cache_target,
                        result.artist,
                        [
                            {
                                "title": track.title,
                                "artist": track.artist,
                                "duration_seconds": track.duration_seconds,
                            }
                            for track in result.tracks[:TRACK_LIMIT]
                        ],
                        ttl_seconds=cache_ttl,
                        max_artists=MAX_CACHE_ENTRIES,
                    )
                except Exception as exc:
                    logger.warning(
                        "[MUSIC][ARTIST_POPULAR][CACHE_UNAVAILABLE] "
                        "operation=write error_type=%s",
                        type(exc).__name__,
                    )
            self._ensure_lookup_active(operation_deadline, None)
            return result

        try:
            return self._single_flight.do(
                cache_key,
                fetch_and_cache,
                deadline=operation_deadline,
                cancel_event=cancel_event,
            )
        except SingleFlightCancelled:
            raise
        except Exception as exc:
            # Persistent fallback belongs to each caller, not to the
            # SingleFlight leader: concurrent callers may have different
            # usable partial cache entries for the same artist.
            self._ensure_lookup_active(operation_deadline, cancel_event)
            if partial_fallback is not None:
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][PARTIAL_FALLBACK] query_len=%s "
                    "tracks=%s error_type=%s reason=%s",
                    len(query),
                    len(partial_fallback.tracks),
                    type(exc).__name__,
                    getattr(exc, "reason", "unexpected_error"),
                )
                return partial_fallback
            logger.warning(
                "[MUSIC][ARTIST_POPULAR][FETCH_FAILED] query_len=%s "
                "error_type=%s reason=%s",
                len(query),
                type(exc).__name__,
                getattr(exc, "reason", "unexpected_error"),
            )
            raise

    def _fetch_itunes_tracks(
        self,
        canonical_artist: str,
        *,
        deadline: SearchDeadline | None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[PopularArtistTrack, ...]:
        """Return up to ten iTunes songs with an exact canonical artist credit."""
        catalog = self._itunes_catalog
        if catalog is None:
            return ()
        self._ensure_lookup_active(deadline, cancel_event)
        lookup_deadline = (
            deadline.child(2.5) if deadline is not None else SearchDeadline.after(2.5)
        )
        outcome = catalog.search(canonical_artist, limit=50, deadline=lookup_deadline)
        self._ensure_lookup_active(deadline, cancel_event)
        if outcome.status not in {ProviderStatus.OK, ProviderStatus.PARTIAL}:
            logger.warning(
                "[MUSIC][ARTIST_POPULAR][ITUNES_FALLBACK] status=%s error=%s",
                outcome.status.value,
                outcome.error_type or "none",
            )
            return ()

        tracks: list[PopularArtistTrack] = []
        seen: set[tuple[str, str]] = set()
        expected_artist = canonical_artist.strip().casefold()
        for candidate in outcome.items:
            candidate_artist = str(candidate.artist or "").strip()
            if candidate_artist.casefold() != expected_artist:
                continue
            if self._is_alternative_version(candidate.title):
                continue
            duration = candidate.duration_seconds
            if duration is not None and duration > 900:
                continue
            key = (normalize_text(candidate.title), normalize_text(candidate_artist))
            if key in seen:
                continue
            seen.add(key)
            tracks.append(
                PopularArtistTrack(
                    title=candidate.title,
                    artist=candidate_artist,
                    duration_seconds=int(duration) if duration is not None else None,
                )
            )
            if len(tracks) >= TRACK_LIMIT:
                break
        return tuple(tracks)

    def _fetch_popular_tracks(
        self,
        query: str,
        *,
        deadline: SearchDeadline | None = None,
        cancel_event: threading.Event | None = None,
    ) -> PopularArtistResult:
        """Prefer the artist's YouTube Music songs chart; use strict iTunes fallback."""
        self._ensure_lookup_active(deadline, cancel_event)
        youtube_tracks: tuple[PopularArtistTrack, ...] = ()
        canonical_artist = query
        youtube_error: Exception | None = None
        client = None
        session = None
        try:
            client, session = self._create_client(
                deadline=deadline,
                cancel_event=cancel_event,
            )
            artists = client.search(query, filter="artists", limit=5)
            self._ensure_lookup_active(deadline, None)
            candidates = [
                item
                for item in (artists or [])
                if isinstance(item, dict) and str(item.get("browseId") or "").strip()
            ]
            if not candidates:
                raise ArtistPopularNotFound(
                    f"Не найден исполнитель: {query}",
                    reason="no_artist_candidates",
                )
            scored_candidates = [
                (self._artist_match_score(query, self._artist_name(item)), item)
                for item in candidates
                if self._artist_name(item)
            ]
            if not scored_candidates:
                raise ArtistPopularNotFound(
                    f"Не найден исполнитель: {query}",
                    reason="no_artist_candidates",
                )
            best_score, artist_item = max(
                scored_candidates,
                key=lambda candidate: candidate[0],
            )
            if best_score < 0.84:
                raise ArtistPopularNotFound(
                    f"Не удалось подтвердить исполнителя: {query}",
                    reason="artist_mismatch",
                )
            artist_id = str(artist_item["browseId"])
            canonical_artist = self._artist_name(artist_item) or query

            self._ensure_lookup_active(deadline, None)
            artist_info = client.get_artist(artist_id)
            self._ensure_lookup_active(deadline, None)
            if not isinstance(artist_info, dict):
                raise ArtistPopularNotFound(
                    "YouTube Music не вернул информацию об исполнителе.",
                    reason="empty_api_response",
                )
            profile_name = str(artist_info.get("name") or canonical_artist).strip()
            if not self._artist_matches(query, profile_name):
                raise ArtistPopularNotFound(
                    f"YouTube Music вернул профиль другого исполнителя вместо «{query}».",
                    reason="artist_profile_mismatch",
                )
            canonical_artist = profile_name
            youtube_tracks = self._extract_tracks(
                client,
                artist_info,
                canonical_artist,
                deadline=deadline,
                session=session,
            )
            self._ensure_lookup_active(deadline, None)
        except SingleFlightCancelled:
            raise
        except Exception as exc:
            youtube_error = exc
            logger.warning(
                "[MUSIC][ARTIST_POPULAR][YTMUSIC_FALLBACK] query_len=%s "
                "error_type=%s reason=%s",
                len(query),
                type(exc).__name__,
                getattr(exc, "reason", "provider_error"),
            )
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    logger.warning(
                        "Не удалось закрыть HTTP-сессию YouTube Music.",
                        exc_info=True,
                    )

        if len(youtube_tracks) >= 5:
            logger.info(
                "[MUSIC][ARTIST_POPULAR][YTMUSIC_HIT] query_len=%s tracks=%s",
                len(query),
                len(youtube_tracks),
            )
            return PopularArtistResult(
                artist=canonical_artist,
                tracks=youtube_tracks[:TRACK_LIMIT],
            )

        self._ensure_lookup_active(deadline, cancel_event)
        try:
            itunes_tracks = self._fetch_itunes_tracks(
                canonical_artist,
                deadline=deadline,
                cancel_event=cancel_event,
            )
        except SingleFlightCancelled:
            raise
        except SingleFlightTimeout:
            if youtube_tracks:
                itunes_tracks = ()
            else:
                raise
        except Exception as exc:
            logger.warning(
                "[MUSIC][ARTIST_POPULAR][ITUNES_FALLBACK] query_len=%s error_type=%s",
                len(canonical_artist),
                type(exc).__name__,
            )
            itunes_tracks = ()

        combined = list(youtube_tracks)
        seen = {
            (normalize_text(track.title), normalize_text(track.artist))
            for track in combined
        }
        for track in itunes_tracks:
            key = (normalize_text(track.title), normalize_text(track.artist))
            if key not in seen and len(combined) < TRACK_LIMIT:
                seen.add(key)
                combined.append(track)
        if combined:
            logger.info(
                "[MUSIC][ARTIST_POPULAR][FALLBACK_RESULT] query_len=%s "
                "ytmusic=%s itunes=%s selected=%s",
                len(query),
                len(youtube_tracks),
                len(itunes_tracks),
                len(combined),
            )
            return PopularArtistResult(
                artist=canonical_artist,
                tracks=tuple(combined[:TRACK_LIMIT]),
            )
        if youtube_error is not None:
            raise youtube_error
        raise ArtistPopularNotFound(
            f"Не удалось получить популярные треки исполнителя «{canonical_artist}».",
            reason="empty_api_response",
        )

    def clear_cache(self, query: str | None = None) -> None:
        """Compatibility hook; persisted cache cleanup is owned by SQLite maintenance."""
        if self._cache is None:
            return
        clear = getattr(self._cache, "clear_artist_popular", None)
        if callable(clear):
            if query is not None and str(query).strip():
                normalized_query = str(query).strip()
                clear(f"{ARTIST_CACHE_NAMESPACE} {normalized_query}")
            else:
                clear(None)

