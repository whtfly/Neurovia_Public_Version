"""Structural contracts for the lyrics composition root."""

from music.application.lyrics_candidate_lookup import LyricsCandidateLookupMixin
from music.application.lyrics_genius_search import LyricsGeniusSearchMixin
from music.application.lyrics_lrclib_search import LyricsLRCLIBSearchMixin
from music.application.lyrics_record_lookup import LyricsRecordLookupMixin
from music.application.lyrics_verification import LyricsVerificationMixin
from music.bootstrap import lyrics_service as lyrics_module
from music.bootstrap.lyrics_service import LyricsService
from music.infrastructure.providers.genius_record_store import LyricsRecordStoreMixin


def test_lyrics_service_composes_focused_orchestration_mixins():
    assert issubclass(LyricsService, LyricsGeniusSearchMixin)
    assert issubclass(LyricsService, LyricsRecordLookupMixin)
    assert issubclass(LyricsService, LyricsLRCLIBSearchMixin)
    assert issubclass(LyricsService, LyricsCandidateLookupMixin)
    assert issubclass(LyricsService, LyricsRecordStoreMixin)
    assert issubclass(LyricsService, LyricsVerificationMixin)
    assert callable(getattr(LyricsService, "_result_cache_key", None))
    assert callable(getattr(LyricsService, "_lrclib_search_outcome", None))


def test_lyrics_composition_is_owned_by_music_bootstrap():
    assert LyricsService.__module__ == "music.bootstrap.lyrics_service"
    assert hasattr(lyrics_module, "config")


def test_lyrics_service_exposes_the_legacy_public_methods():
    service = LyricsService()
    for name in (
        "find_lyrics_record",
        "find_lyrics_candidates",
        "get_lyrics_record",
        "search",
        "search_outcome",
        "_verify_lyric_candidates",
        "_ai_verify_lyrics",
    ):
        assert callable(getattr(service, name)), name
