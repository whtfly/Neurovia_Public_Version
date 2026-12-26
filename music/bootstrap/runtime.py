"""Music subsystem runtime composition root."""

import logging
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from functools import lru_cache

import config
import yt_dlp
from core.task_supervisor import TaskSupervisor
from music.application.candidate_ranking import (
    CandidateIdentityDependencies,
    CandidateIdentityMatcher,
)
from music.domain.models.search_deadline import SearchDeadline as SearchDeadline
from music.domain.results.provider_outcome import (
    ProviderOutcome as TypedProviderOutcome,
)
from music.infrastructure.audio_downloader import AudioDownloader
from music.infrastructure.provider_runtime import (
    DOWNLOAD_SLOT_WAIT_TIMEOUT,
    DOWNLOAD_TIMEOUT_SECONDS,
    PROVIDER_SEARCH_GRACE,
    PROVIDER_SEARCH_TIMEOUT,
    PROVIDER_SLOT_WAIT_TIMEOUT as PROVIDER_SLOT_WAIT_TIMEOUT,
    _DOWNLOAD_SEMAPHORE,
    _SOUNDCLOUD_RATE_LIMITER,
    _SOUNDCLOUD_SEARCH_SEMAPHORE,
    _YOUTUBE_METADATA_SEMAPHORE,
    _YOUTUBE_RATE_LIMITER,
    _YOUTUBE_SEARCH_SEMAPHORE,
    _ProviderRateLimiter as _ProviderRateLimiter,
    _YtDlpLogger as _YtDlpLogger,
)
from music.bootstrap.music_service_helpers import (
    clean_provider_query_part,
    normalise_provider_track_identity,
)
from music.bootstrap.music_service_provider_facade import MusicServiceProviderFacade
from music.bootstrap.music_service_search_facade import MusicServiceSearchFacade
from music.bootstrap.music_service_media_facade import MusicServiceMediaFacade
from music.domain.results.provider_outcome import ProviderOutcome
from music.application.music_ranking import assess_music_candidate
from music.domain.identity_matching import evaluate_candidate_identity
from music.domain.text_normalization import normalize_match_text, transliterate_words
from music.infrastructure.cache.single_flight import SingleFlightGroup
from music.infrastructure.cache.sqlite_music_cache import SQLiteMusicCache

YT_DLP_MODULE = yt_dlp

logger = logging.getLogger("music.provider")


def _wait_for_provider_futures(*args, **kwargs):
    """Keep a stable dependency identity while honoring runtime wait patch points."""
    return wait(*args, **kwargs)


CANDIDATE_SEARCH_TIMEOUT = 15.5
CANDIDATE_SEARCH_PRIMARY_TIMEOUT = 7
class MusicService(
    MusicServiceProviderFacade,
    MusicServiceSearchFacade,
    MusicServiceMediaFacade,
):
    """Поиск, скачивание и распознавание музыки."""

    # Compatibility dependencies consumed by CandidateSearch. Timeout properties
    # intentionally resolve module globals dynamically for legacy monkeypatches.
    @property
    def CANDIDATE_SEARCH_TIMEOUT(self) -> float:
        """Return the current candidate-search timeout for compatibility callers."""
        return CANDIDATE_SEARCH_TIMEOUT

    @property
    def CANDIDATE_SEARCH_PRIMARY_TIMEOUT(self) -> float:
        """Return the primary candidate-search timeout for compatibility callers."""
        return CANDIDATE_SEARCH_PRIMARY_TIMEOUT

    SearchDeadline = SearchDeadline
    ProviderOutcome = ProviderOutcome
    TypedProviderOutcome = TypedProviderOutcome
    assess_music_candidate = staticmethod(assess_music_candidate)

    def __init__(self, task_supervisor: TaskSupervisor | None = None):
        self._task_supervisor = task_supervisor or TaskSupervisor()
        self._single_flight = SingleFlightGroup()
        # Orchestrators may wait for leaf provider work, so each execution tier
        # owns a separate pool. No pool submits work back into itself.
        self._orchestration_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="music-orchestration",
        )
        self._provider_io_executor = ThreadPoolExecutor(
            max_workers=8,
            thread_name_prefix="music-provider-io",
        )
        self._metadata_executor = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="music-metadata",
        )
        # Legacy attributes remain aliases for integrations and existing callers.
        self._search_executor = self._orchestration_executor
        self._candidate_executor = self._provider_io_executor
        self._discovery_provider_executor = self._metadata_executor
        # Candidate admission matches the leaf I/O capacity and releases on every
        # Future terminal state, including submit rejection and cancellation.
        self._candidate_task_slots = threading.BoundedSemaphore(8)
        # Instance aliases preserve existing patch.object/monkeypatch integrations.
        self._youtube_metadata_semaphore = _YOUTUBE_METADATA_SEMAPHORE
        self._youtube_search_semaphore = _YOUTUBE_SEARCH_SEMAPHORE
        self._soundcloud_search_semaphore = _SOUNDCLOUD_SEARCH_SEMAPHORE
        self._download_semaphore = _DOWNLOAD_SEMAPHORE
        self._youtube_rate_limiter = _YOUTUBE_RATE_LIMITER
        self._soundcloud_rate_limiter = _SOUNDCLOUD_RATE_LIMITER
        self._music_cache = None
        if getattr(config, "MUSIC_CACHE_ENABLED", True):
            try:
                self._music_cache = SQLiteMusicCache(
                    config.MUSIC_CACHE_DB_PATH,
                    max_db_bytes=config.MUSIC_CACHE_MAX_BYTES,
                    max_memory_bytes=config.MUSIC_CACHE_MEMORY_BYTES,
                    max_track_records=config.MUSIC_CACHE_MAX_TRACKS,
                    default_ttl_seconds=config.MUSIC_SEARCH_CACHE_TTL_SECONDS,
                )
            except Exception:
                logger.exception(
                    "Music SQLite cache is unavailable; continuing without disk cache."
                )
        # Lyrics catalog lookup is shared with artist enrichment; it owns no
        # persistent provider session and reuses the music cache/rate gates.
        from music.bootstrap.lyrics_service import LyricsService

        self._lyrics_lookup_service = LyricsService(cache=self._music_cache)

        # Compose stateless search components once. Their dependencies are bound
        # to this service instance and reused by every request; per-request state
        # remains in the call arguments and provider execution context.
        from music.bootstrap.music_service_factories import (
            build_candidate_ranking,
            build_candidate_search,
            build_music_search,
            build_yt_dlp_provider,
        )

        self._candidate_identity_matcher_component = self._candidate_identity_matcher()
        self._candidate_ranking_component = build_candidate_ranking(self)
        self._music_search_component = build_music_search(self)
        self._yt_dlp_provider_component = build_yt_dlp_provider(self)
        self._candidate_search_component = build_candidate_search(self)

    @property
    def _assess_music_candidate(self):
        """Resolve the assessment function dynamically for legacy monkeypatches."""
        return assess_music_candidate

    @property
    def _provider_wait(self):
        """Return the stable, dynamically patchable provider wait dependency."""
        return _wait_for_provider_futures

    @property
    def _audio_downloader_class(self):
        """Expose the current download adapter to the media compatibility facade."""
        return AudioDownloader

    @property
    def _download_slot_wait_timeout(self) -> float:
        """Resolve download admission timeout dynamically for legacy patch paths."""
        return DOWNLOAD_SLOT_WAIT_TIMEOUT

    @property
    def _download_timeout_seconds(self) -> float:
        """Resolve download deadline dynamically for legacy patch paths."""
        return DOWNLOAD_TIMEOUT_SECONDS

    @property
    def _provider_search_timeout(self) -> float:
        """Resolve provider timeout dynamically for legacy module patch paths."""
        return PROVIDER_SEARCH_TIMEOUT

    @property
    def _provider_search_grace(self) -> float:
        """Resolve provider grace dynamically for legacy module patch paths."""
        return PROVIDER_SEARCH_GRACE

    @staticmethod
    @lru_cache(maxsize=1)
    def _candidate_identity_matcher() -> CandidateIdentityMatcher:
        """Return the process-wide stateless identity matcher."""
        return CandidateIdentityMatcher(
            CandidateIdentityDependencies(
                assess_music_candidate=assess_music_candidate,
                clean_provider_query_part=clean_provider_query_part,
                normalize_match_text=normalize_match_text,
                transliterate_words=transliterate_words,
                normalise_provider_track_identity=normalise_provider_track_identity,
                evaluate_candidate_identity=evaluate_candidate_identity,
            )
        )

    @staticmethod
    def _filter_relevant_candidates(
        tracks: list[dict],
        expected: dict[str, str] | None,
    ) -> list[dict]:
        return MusicService._candidate_identity_matcher().filter_relevant_candidates(
            tracks, expected
        )

    @staticmethod
    def _candidate_significant_title_word_count(candidate: dict) -> int:
        return MusicService._candidate_identity_matcher().candidate_significant_title_word_count(
            candidate
        )

    @staticmethod
    def _candidate_title_overlap(track: dict, candidate: dict) -> float:
        return MusicService._candidate_identity_matcher().candidate_title_overlap(
            track, candidate
        )

    @staticmethod
    def _candidate_artist_in_title(artist: str, title: str) -> bool:
        return MusicService._candidate_identity_matcher().candidate_artist_in_title(
            artist, title
        )

    @staticmethod
    def _candidate_has_explicit_artist_mismatch(
        track: dict,
        expected_artist: str,
    ) -> bool:
        return MusicService._candidate_identity_matcher().candidate_has_explicit_artist_mismatch(
            track, expected_artist
        )

    @staticmethod
    def _candidate_title_matches(track: dict, candidate: dict) -> bool:
        return MusicService._candidate_identity_matcher().candidate_title_matches(
            track, candidate
        )

    @staticmethod
    def _is_allowed_music_url(url: str) -> bool:
        """Compatibility facade for supported provider URL validation."""
        return AudioDownloader._is_allowed_music_url(url)
