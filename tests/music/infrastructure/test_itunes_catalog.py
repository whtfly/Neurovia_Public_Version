from music.domain.models.search_deadline import SearchDeadline
from music.domain.models.track_identity import CanonicalTrack, TrackCandidate
from music.domain.results.provider_outcome import ProviderStatus
from music.infrastructure.providers.itunes_catalog import ITunesCatalog


def _raise_if_called():
    raise AssertionError("network called")


class _Response:
    def __init__(self, payload, *, headers=None, content=None):
        self._payload = payload
        self.headers = headers or {}
        self.content = content

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_itunes_catalog_normalizes_and_deduplicates_song_metadata():
    calls = []

    def get(url, *, params, timeout):
        calls.append((url, params, timeout))
        return _Response(
            {
                "results": [
                    {
                        "artistName": " Artist ",
                        "trackName": " Track ",
                        "trackId": 123,
                        "collectionName": "Album",
                        "trackTimeMillis": 183000,
                        "trackExplicitness": "explicit",
                        "trackViewUrl": "https://music.example/track/123",
                    },
                    {
                        "artistName": "Artist",
                        "trackName": "Track",
                        "trackId": 123,
                    },
                    {"artistName": "", "trackName": "Missing artist"},
                    None,
                ]
            }
        )

    result = ITunesCatalog(get=get).search(
        "Artist Track",
        limit=100,
        deadline=SearchDeadline.after(5),
    )

    assert result.status is ProviderStatus.PARTIAL
    assert len(result.items) == 1
    assert result.items[0] == TrackCandidate(
        artist="Artist",
        title="Track",
        provider="itunes",
        provider_track_id="123",
        album="Album",
        duration_seconds=183,
        explicit=True,
        url="https://music.example/track/123",
    )
    assert calls[0][1]["limit"] == 25
    assert calls[0][2][0] + calls[0][2][1] <= 2.5


def test_itunes_catalog_returns_empty_for_invalid_payload_and_oversized_response():
    oversized = ITunesCatalog(
        get=lambda *_args, **_kwargs: _Response(
            {"results": []},
            headers={"Content-Length": "1000001"},
        )
    )
    invalid = ITunesCatalog(
        get=lambda *_args, **_kwargs: _Response({"results": "not-a-list"})
    )
    oversized_without_header = ITunesCatalog(
        get=lambda *_args, **_kwargs: _Response(
            {},
            content=b"x" * 1_000_001,
        )
    )

    assert (
        oversized.search(
            "artist song", limit=5, deadline=SearchDeadline.after(5)
        ).status
        is ProviderStatus.ERROR
    )
    assert (
        invalid.search("artist song", limit=5, deadline=SearchDeadline.after(5)).status
        is ProviderStatus.ERROR
    )
    assert (
        oversized_without_header.search(
            "artist song", limit=5, deadline=SearchDeadline.after(5)
        ).status
        is ProviderStatus.ERROR
    )


def test_itunes_catalog_skips_empty_query_and_expired_deadline():
    catalog = ITunesCatalog(
        get=lambda *_args, **_kwargs: _raise_if_called(),
    )

    assert (
        catalog.search("", limit=5, deadline=SearchDeadline.after(5)).status
        is ProviderStatus.EMPTY
    )
    assert (
        catalog.search(
            "artist song",
            limit=5,
            deadline=SearchDeadline.after(1, now=0).child(1, now=0),
        ).status
        is ProviderStatus.TIMEOUT
    )


def test_track_identity_models_reject_incomplete_or_invalid_identity():
    candidate = TrackCandidate(" Artist ", " Track ", "ITUNES")
    canonical = CanonicalTrack("Artist", "Track", 0.95, isrc=" usabc123 ")

    assert candidate.provider == "itunes"
    assert canonical.isrc == "USABC123"

    try:
        CanonicalTrack("Artist", "Track", 1.1)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid confidence must be rejected")


def test_canonical_track_rejects_non_finite_confidence_and_cleans_duration():
    import math

    for confidence in (math.nan, math.inf, -math.inf):
        try:
            CanonicalTrack("Artist", "Track", confidence)
        except ValueError:
            pass
        else:
            raise AssertionError("non-finite confidence must be rejected")

    track = CanonicalTrack("Artist", "Track", 0.8, duration_seconds=math.nan)
    assert track.duration_seconds is None


def test_itunes_catalog_preserves_rate_limit_instead_of_reporting_empty():
    response = _Response({"results": []})
    response.status_code = 429

    outcome = ITunesCatalog(get=lambda *_args, **_kwargs: response).search(
        "artist song", limit=5, deadline=SearchDeadline.after(5)
    )

    assert outcome.status is ProviderStatus.RATE_LIMITED
    assert outcome.retryable
