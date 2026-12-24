import logging

from music.presentation.telegram.music_lyrics_candidates import (
    find_verified_genius_lyric_candidates,
)


class _LyricsService:
    def __init__(self, result):
        self.result = result
        self.cache = None

    def search(self, *_args, **_kwargs):
        return self.result


def _find(service):
    return find_verified_genius_lyric_candidates(
        service,
        "remembered lyric",
        type("Session", (), {"clues": ["remembered lyric"], "session_id": "test"})(),
        format_music_clues_context=lambda _clues: "",
        logger=logging.getLogger("test.music.lyrics.candidates"),
    )


def test_malformed_candidate_payloads_are_ignored_without_aborting_search():
    service = _LyricsService(
        {
            "candidates": [
                None,
                "not a mapping",
                {"artist": "Artist", "title": "Bad score", "_match_score": "invalid"},
                {
                    "artist": "Artist",
                    "title": "NaN score",
                    "_match_score": float("nan"),
                },
                {
                    "artist": "Artist",
                    "title": "Infinite score",
                    "_match_score": float("inf"),
                },
                {
                    "artist": "Artist",
                    "title": "No lyrics",
                    "_match_score": 0.99,
                    "_verified_lyrics": " ",
                },
                {
                    "artist": "Artist",
                    "title": "Verified Track",
                    "_match_score": 0.95,
                    "_verified_lyrics": "verified lyric text",
                    "url": "https://genius.test/verified",
                },
            ]
        }
    )

    candidates = _find(service)

    assert len(candidates) == 1
    assert candidates[0][0:3] == ("Artist", "Verified Track", "GENIUS")


def test_non_collection_candidate_payload_is_treated_as_empty():
    assert _find(_LyricsService({"candidates": None})) == []
    assert _find(_LyricsService({"candidates": "invalid"})) == []
