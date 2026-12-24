from music.application.lyrics_candidate_lookup import LyricsCandidateLookupMixin
from music.application.lyrics_genius_candidate_search import LyricsGeniusCandidateSearchMixin


class _ArtistSearch(LyricsGeniusCandidateSearchMixin, LyricsCandidateLookupMixin):
    def __init__(self, responses):
        self._responses = iter(responses)

    def _call_genius(self, *_args, **_kwargs):
        return next(self._responses)


def test_candidate_rejects_non_mapping_provider_records():
    assert LyricsCandidateLookupMixin._candidate(None) is None
    assert LyricsCandidateLookupMixin._candidate("not-a-record") is None
    assert LyricsCandidateLookupMixin._candidate([]) is None


def test_artist_search_skips_malformed_artist_hits_and_song_records():
    search = _ArtistSearch(
        [
            {
                "sections": [
                    None,
                    {"type": "artist", "hits": None},
                    {
                        "type": "artist",
                        "hits": [
                            None,
                            {"result": []},
                            {"result": {"name": "Artist", "id": 7}},
                        ],
                    },
                ]
            },
            {"songs": [None, "bad-record", {"title": "Track", "artist": "Artist"}]},
        ]
    )

    artist, tracks = search._search_artist_tracks(object(), "Artist")

    assert artist == "Artist"
    assert tracks == [{"artist": "Artist", "title": "Track", "url": ""}]


def test_artist_search_returns_empty_when_genius_sections_are_malformed():
    search = _ArtistSearch([{"sections": None}])

    assert search._search_artist_tracks(object(), "Artist") == (None, [])
