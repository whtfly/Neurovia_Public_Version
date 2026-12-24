import os
import time
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

from music.domain.verification import LyricVerificationResult
import music.application.lyrics_verification as verification_module
from music.bootstrap.lyrics_service import LyricsService


def test_verification_checks_later_candidates_after_a_strong_match():
    class Genius:
        def __init__(self):
            self.lookups = []

        def search_song(self, title, artist):
            self.lookups.append((title, artist))
            return SimpleNamespace(lyrics="убей меня выкинь тело")

    genius = Genius()
    candidates = [
        {"artist": "Artist A", "title": "Track A"},
        {"artist": "Artist B", "title": "Track B"},
    ]

    verified = LyricsService()._verify_lyric_candidates(
        genius,
        candidates,
        ["убей меня выкинь тело"],
        deadline=time.monotonic() + 10,
    )

    assert [item["title"] for item in verified] == ["Track A", "Track B"]
    assert genius.lookups == [("Track A", "Artist A"), ("Track B", "Artist B")]


def test_ai_verification_is_used_only_for_borderline_candidates_with_time(
    monkeypatch,
):
    monkeypatch.setattr(
        verification_module,
        "verify_lyric_fragment",
        lambda *_args: LyricVerificationResult(0.70, False, 1, 2),
    )
    calls = []
    service = LyricsService(client=object())
    service._batch_ai_verify_lyrics = lambda _clues, candidates, *, deadline=None: (
        calls.append((candidates, deadline)) or {1}
    )

    verified = service._verify_lyric_candidates(
        SimpleNamespace(
            search_song=lambda *_args: SimpleNamespace(lyrics="some lyric text")
        ),
        [{"artist": "Artist", "title": "Track"}],
        ["alpha beta"],
        deadline=time.monotonic() + 5,
    )

    assert len(calls) == 1
    assert len(verified) == 1
    assert verified[0]["_verification_status"] == "confirmed"


def test_ai_verification_is_skipped_when_less_than_minimum_time_remains(
    monkeypatch,
):
    monkeypatch.setattr(
        verification_module,
        "verify_lyric_fragment",
        lambda *_args: LyricVerificationResult(0.70, False, 1, 2),
    )
    calls = []
    service = LyricsService(client=object())
    service._batch_ai_verify_lyrics = lambda *_args, **_kwargs: (
        calls.append(True) or {1}
    )

    verified = service._verify_lyric_candidates(
        SimpleNamespace(
            search_song=lambda *_args: SimpleNamespace(lyrics="some lyric text")
        ),
        [{"artist": "Artist", "title": "Track"}],
        ["alpha beta"],
        deadline=time.monotonic() + 2,
    )

    assert calls == []
    assert verified == []
