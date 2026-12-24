import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, local

from music.infrastructure.providers.artist_popular_catalog import (
    ArtistPopularTracksService,
    PopularArtistResult,
    PopularArtistTrack,
)
from music.domain.models.track_identity import TrackCandidate
from music.domain.results.provider_outcome import ProviderOutcome
from music.infrastructure.cache.single_flight import SingleFlightTimeout
from music.infrastructure.cache.sqlite_music_cache import SQLiteMusicCache


class FakeClient:
    def __init__(self):
        self.search_calls = []
        self.playlist_calls = []

    def search(self, query, filter, limit):
        self.search_calls.append((query, filter, limit))
        self.artist_name = query
        return [
            {
                "browseId": "artist-channel-id",
                "artist": query,
            }
        ]

    def get_artist(self, artist_id):
        assert artist_id == "artist-channel-id"
        return {
            "name": self.artist_name,
            "songs": {
                "browseId": "popular-songs-playlist",
                "results": [],
            },
        }

    def get_playlist(self, browse_id, limit):
        self.playlist_calls.append((browse_id, limit))
        return {
            "tracks": [
                {
                    "title": f"Song {index}",
                    "artists": [{"name": self.artist_name}],
                }
                for index in range(1, 13)
            ]
        }


def test_get_popular_tracks_returns_top_ten_and_caches_result(tmp_path):
    client = FakeClient()
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Example Artist")
        cached = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert result == cached
    assert isinstance(result, PopularArtistResult)
    assert result.artist == "Example Artist"
    assert len(result.tracks) == 10
    assert result.tracks[0] == PopularArtistTrack("Song 1", "Example Artist")
    assert result.tracks[-1].title == "Song 10"
    assert client.search_calls == [("Example Artist", "artists", 5)]
    assert client.playlist_calls == [("popular-songs-playlist", 10)]


def test_artist_top_ten_cache_survives_service_and_database_recreation(tmp_path):
    path = tmp_path / "music.sqlite3"
    client = FakeClient()
    first_cache = SQLiteMusicCache(path)
    first_service = ArtistPopularTracksService(
        client_factory=lambda: client,
        cache=first_cache,
    )
    try:
        expected = first_service.get_popular_tracks("Example Artist")
    finally:
        first_cache.close()

    second_cache = SQLiteMusicCache(path)
    second_service = ArtistPopularTracksService(
        client_factory=lambda: client,
        cache=second_cache,
    )
    try:
        actual = second_service.get_popular_tracks("  EXAMPLE   ARTIST ")
    finally:
        second_cache.close()

    assert actual == expected
    assert len(client.search_calls) == 1


def test_get_popular_tracks_rejects_empty_query():
    service = ArtistPopularTracksService(client_factory=lambda: FakeClient())

    try:
        service.get_popular_tracks("   ")
    except ValueError as exc:
        assert "имя исполнителя" in str(exc)
    else:
        raise AssertionError("Expected ValueError for an empty artist query")


def test_get_popular_tracks_reports_missing_artist():
    class EmptyClient(FakeClient):
        def search(self, query, filter, limit):
            return []

    service = ArtistPopularTracksService(client_factory=EmptyClient)

    try:
        service.get_popular_tracks("Unknown")
    except LookupError as exc:
        assert "Unknown" in str(exc)
    else:
        raise AssertionError("Expected LookupError for an unknown artist")


def test_artist_profile_tracks_fill_partial_playlist_to_top_ten():
    class PartialPlaylistClient(FakeClient):
        def get_artist(self, artist_id):
            return {
                "name": self.artist_name,
                "songs": {
                    "browseId": "popular-songs-playlist",
                    "results": [
                        {
                            "title": f"Profile Song {index}",
                            "artists": [{"name": self.artist_name}],
                        }
                        for index in range(1, 9)
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            self.playlist_calls.append((browse_id, limit))
            return {
                "tracks": [
                    {
                        "title": f"Playlist Song {index}",
                        "artists": [{"name": self.artist_name}],
                    }
                    for index in range(1, 7)
                ]
            }

    client = PartialPlaylistClient()
    result = ArtistPopularTracksService(
        client_factory=lambda: client
    ).get_popular_tracks("Example Artist")

    assert len(result.tracks) == 10
    assert [track.title for track in result.tracks] == [
        *(f"Profile Song {index}" for index in range(1, 9)),
        "Playlist Song 1",
        "Playlist Song 2",
    ]
    assert client.playlist_calls == [("popular-songs-playlist", 2)]


def test_get_popular_tracks_deduplicates_repeated_tracks():
    class DuplicateClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    {"title": "Same Song", "artists": [{"name": "Example Artist"}]},
                    {"title": "Same Song", "artists": [{"name": "Example Artist"}]},
                    {"title": "Other Song", "artists": [{"name": "Example Artist"}]},
                ]
            }

    service = ArtistPopularTracksService(client_factory=DuplicateClient)
    result = service.get_popular_tracks("Example Artist")

    assert [track.title for track in result.tracks] == ["Same Song", "Other Song"]


def test_concurrent_identical_queries_share_one_provider_lookup():
    entered = Event()
    release = Event()

    class BlockingClient(FakeClient):
        def search(self, query, filter, limit):
            entered.set()
            assert release.wait(timeout=2)
            return super().search(query, filter, limit)

    client = BlockingClient()
    service = ArtistPopularTracksService(client_factory=lambda: client)

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [
            executor.submit(
                service.get_popular_tracks,
                " EXAMPLE   ARTIST " if index % 2 else "Example Artist",
            )
            for index in range(10)
        ]
        assert entered.wait(timeout=2)
        deadline = time.monotonic() + 2
        joined = 0
        while time.monotonic() < deadline:
            with service._single_flight._lock:
                call = service._single_flight._inflight.get("example artist")
                joined = call.waiters if call is not None else 0
            if joined == 10:
                break
            time.sleep(0.005)
        assert joined == 10
        release.set()
        results = [future.result(timeout=3) for future in futures]

    assert all(result == results[0] for result in results)
    assert len(client.search_calls) == 1


def test_artist_lookup_degrades_gracefully_when_cache_read_and_write_fail():
    class BrokenCache:
        def get_artist_popular(self, *_args, **_kwargs):
            raise OSError("cache read unavailable")

        def set_artist_popular(self, *_args, **_kwargs):
            raise OSError("cache write unavailable")

    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=BrokenCache(),
    )

    result = service.get_popular_tracks("Example Artist")

    assert result.artist == "Example Artist"
    assert len(result.tracks) == 10
    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_artist_track_duration_ignores_non_finite_numbers():
    assert (
        ArtistPopularTracksService._duration_seconds({"duration_seconds": float("inf")})
        is None
    )
    assert (
        ArtistPopularTracksService._duration_seconds({"duration_seconds": float("nan")})
        is None
    )


def test_clear_cache_uses_the_artist_cache_namespace():
    class Cache:
        def __init__(self):
            self.cleared = []

        def clear_artist_popular(self, query=None):
            self.cleared.append(query)

    cache = Cache()
    service = ArtistPopularTracksService(cache=cache)

    service.clear_cache("Example Artist")
    service.clear_cache()

    assert cache.cleared == [
        "artist-popular-v6 Example Artist",
        None,
    ]


def test_zero_cache_ttl_does_not_store_results():
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=0,
        client_factory=lambda: client,
    )

    service.get_popular_tracks("Example Artist")
    service.get_popular_tracks("Example Artist")

    assert len(client.search_calls) == 2
    assert service._cache is None


def test_artist_cache_is_bounded(monkeypatch, tmp_path):
    import music.infrastructure.providers.artist_popular_catalog as service_module
    import music.infrastructure.cache.sqlite_music_cache as cache_module

    monkeypatch.setattr(service_module, "MAX_CACHE_ENTRIES", 2)
    clock = [100.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: clock[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: FakeClient(),
        cache=cache,
    )

    try:
        for artist in ("One", "Two", "Three"):
            clock[0] += 1
            service.get_popular_tracks(artist)

        assert cache.get_artist_popular("artist-popular-v6 One", ttl_seconds=60) is None
        assert (
            cache.get_artist_popular("artist-popular-v6 Two", ttl_seconds=60)
            is not None
        )
        assert (
            cache.get_artist_popular("artist-popular-v6 Three", ttl_seconds=60)
            is not None
        )
    finally:
        cache.close()


def test_artist_lookup_rejects_unrelated_provider_results():
    class UnrelatedClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            return [
                {"browseId": "wrong-id", "artist": "Бонд с кнопкой"},
                {"browseId": "another-wrong-id", "artist": "Пошлая Молли"},
            ]

    service = ArtistPopularTracksService(client_factory=UnrelatedClient)

    try:
        service.get_popular_tracks("Кишлак")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "artist_mismatch"
    else:
        raise AssertionError("An unrelated artist must not be returned")


def test_artist_lookup_selects_exact_artist_even_when_not_first():
    class MixedResultsClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            return [
                {"browseId": "wrong-id", "artist": "Бонд с кнопкой"},
                {"browseId": "kishlak-id", "artist": "Кишлак"},
            ]

        def get_artist(self, artist_id):
            assert artist_id == "kishlak-id"
            return {
                "name": "Кишлак",
                "songs": {
                    "browseId": "kishlak-playlist",
                    "results": [{"title": "Схема", "artists": [{"name": "Кишлак"}]}],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

    result = ArtistPopularTracksService(
        client_factory=MixedResultsClient
    ).get_popular_tracks("кишлак")

    assert result.artist == "Кишлак"
    assert result.tracks == (PopularArtistTrack("Схема", "Кишлак"),)


def test_artist_lookup_rejects_profile_mismatch():
    class MismatchedProfileClient(FakeClient):
        def search(self, query, filter, limit):
            return [{"browseId": "kishlak-id", "artist": "Кишлак"}]

        def get_artist(self, artist_id):
            return {
                "name": "Бонд с кнопкой",
                "songs": {"results": [{"title": "Wrong song"}]},
            }

    try:
        ArtistPopularTracksService(
            client_factory=MismatchedProfileClient
        ).get_popular_tracks("Кишлак")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "artist_profile_mismatch"
    else:
        raise AssertionError("A mismatched artist profile must be rejected")


def test_artist_lookup_filters_tracks_with_explicit_other_artist():
    class WrongTrackClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    {"title": "Wrong song", "artists": [{"name": "Бонд с кнопкой"}]},
                    {"title": "Correct song", "artists": [{"name": "Example Artist"}]},
                ]
            }

    result = ArtistPopularTracksService(
        client_factory=WrongTrackClient
    ).get_popular_tracks("Example Artist")

    assert result.tracks == (PopularArtistTrack("Correct song", "Example Artist"),)


def test_artist_lookup_normalizes_case_and_punctuation():
    class PunctuatedClient(FakeClient):
        def search(self, query, filter, limit):
            return [{"browseId": "kishlak-id", "artist": "Кишлак"}]

        def get_artist(self, artist_id):
            return {
                "name": "КИШЛАК",
                "songs": {
                    "browseId": "kishlak-playlist",
                    "results": [{"title": "Схема", "artists": [{"name": "Кишлак"}]}],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

    result = ArtistPopularTracksService(
        client_factory=PunctuatedClient
    ).get_popular_tracks("Кишлак!")

    assert result.artist == "КИШЛАК"
    assert result.tracks[0].title == "Схема"


def test_cached_artist_name_mismatch_is_rejected_and_refetched(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v6 Кишлак",
        "Бонд с кнопкой",
        [{"title": "Wrong song", "artist": "Бонд с кнопкой"}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Кишлак")
    finally:
        cache.close()

    assert result.artist == "Кишлак"
    assert result.tracks[0].artist == "Кишлак"
    assert client.search_calls == [("Кишлак", "artists", 5)]


def test_previous_partial_artist_cache_namespace_is_ignored(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v2 Example Artist",
        "Example Artist",
        [
            {"title": f"Stale Song {index}", "artist": "Example Artist"}
            for index in range(1, 7)
        ],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert len(result.tracks) == 10
    assert result.tracks[0].title == "Song 1"
    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_legacy_unversioned_artist_cache_is_ignored(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "Кишлак",
        "Кишлак",
        [{"title": "Legacy possibly wrong track", "artist": "Кишлак"}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Кишлак")
    finally:
        cache.close()

    assert result.tracks[0].title == "Song 1"
    assert client.search_calls == [("Кишлак", "artists", 5)]


def test_valid_artist_cache_is_used_without_provider_lookup(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v6 Кишлак",
        "Кишлак",
        [{"title": "Схема", "artist": "Кишлак"}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("КИШЛАК")
    finally:
        cache.close()

    assert result.artist == "КИШЛАК"
    assert len(result.tracks) == 10
    assert client.search_calls == [("КИШЛАК", "artists", 5)]


def test_artist_lookup_matches_cyrillic_query_to_latin_catalog_name():
    class LatinCatalogClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            return [
                {"browseId": "kishlak-id", "artist": "Kishlak"},
                {"browseId": "wrong-id", "artist": "Бонд с кнопкой"},
            ]

        def get_artist(self, artist_id):
            assert artist_id == "kishlak-id"
            return {
                "name": "Kishlak",
                "songs": {
                    "browseId": "kishlak-playlist",
                    "results": [{"title": "Схема", "artists": [{"name": "Kishlak"}]}],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

    result = ArtistPopularTracksService(
        client_factory=LatinCatalogClient
    ).get_popular_tracks("Кишлак")

    assert result.artist == "Kishlak"
    assert result.tracks == (PopularArtistTrack("Схема", "Kishlak"),)


def test_artist_cache_matches_cyrillic_and_latin_spellings(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v6 Кишлак",
        "Kishlak",
        [{"title": "Схема", "artist": "Kishlak", "duration_seconds": 225}],
        ttl_seconds=60,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=60,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("КИШЛАК")
    finally:
        cache.close()

    assert result.artist == "КИШЛАК"
    assert len(result.tracks) == 10
    assert client.search_calls == [("КИШЛАК", "artists", 5)]


def test_fresh_partial_top_ten_cache_is_reused_until_partial_ttl_expires(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v6 Example Artist",
        "Example Artist",
        [
            {"title": f"Cached Song {index}", "artist": "Example Artist"}
            for index in range(1, 7)
        ],
        ttl_seconds=3600,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=3600,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert len(result.tracks) == 6
    assert result.tracks[0].title == "Cached Song 1"
    assert client.search_calls == []


def test_fresh_partial_cache_is_returned_without_provider_refresh(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v6 Example Artist",
        "Example Artist",
        [
            {"title": f"Cached Song {index}", "artist": "Example Artist"}
            for index in range(1, 7)
        ],
        ttl_seconds=600,
    )

    class UnavailableClient(FakeClient):
        def search(self, query, filter, limit):
            raise AssertionError("fresh partial cache should avoid provider I/O")

    service = ArtistPopularTracksService(
        cache_ttl=3600,
        client_factory=UnavailableClient,
        cache=cache,
    )
    try:
        result = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert len(result.tracks) == 6
    assert result.tracks[0].title == "Cached Song 1"


def test_artist_tracks_preserve_duration_and_filter_broken_records():
    class DurationClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    None,
                    {"title": ""},
                    {
                        "title": "Timed track",
                        "artists": [{"name": "Example Artist"}],
                        "duration": "3:45",
                    },
                    {
                        "title": "No duration",
                        "artists": [{"name": "Example Artist"}],
                        "duration_seconds": 0,
                    },
                ]
            }

    result = ArtistPopularTracksService(
        client_factory=DurationClient
    ).get_popular_tracks("Example Artist")
    assert result.tracks == (
        PopularArtistTrack("Timed track", "Example Artist", 225),
        PopularArtistTrack("No duration", "Example Artist", None),
    )


def test_artist_empty_api_response_has_diagnostic_reason():
    class EmptyTracksClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {"tracks": []}

        def get_artist(self, artist_id):
            return {
                "name": "Example Artist",
                "songs": {"browseId": "playlist", "results": []},
            }

    try:
        ArtistPopularTracksService(client_factory=EmptyTracksClient).get_popular_tracks(
            "Example Artist"
        )
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "empty_api_response"
    else:
        raise AssertionError("Expected empty API response to be reported")


def test_artist_identity_does_not_accept_unrelated_name_extensions():
    assert not ArtistPopularTracksService._artist_matches(
        "Kishlak",
        "Kishlak Tribute",
    )


def test_artist_identity_allows_known_catalog_channel_suffixes():
    assert ArtistPopularTracksService._artist_matches(
        "Kishlak",
        "Kishlak Topic",
    )


def test_artist_lookup_reports_malformed_nested_song_payload():
    class MalformedSongsClient(FakeClient):
        def get_artist(self, artist_id):
            return {
                "name": "Example Artist",
                "songs": ["not", "a", "mapping"],
            }

    try:
        ArtistPopularTracksService(
            client_factory=MalformedSongsClient
        ).get_popular_tracks("Example Artist")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "empty_api_response"
    else:
        raise AssertionError(
            "Malformed song payload must be reported as an empty response"
        )


def test_artist_top_ten_prefers_profile_tracks_and_rejects_remixes():
    class VersionedClient(FakeClient):
        def get_artist(self, artist_id):
            return {
                "name": self.artist_name,
                "songs": {
                    "browseId": "popular-songs-playlist",
                    "results": [
                        {
                            "title": "Original Song",
                            "artists": [{"name": self.artist_name}],
                        },
                        {
                            "title": "Another Original",
                            "artists": [{"name": self.artist_name}],
                        },
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    {
                        "title": "Original Song HARDTEKK",
                        "artists": [{"name": self.artist_name}],
                    },
                    {
                        "title": "Original Song (Remix)",
                        "artists": [{"name": self.artist_name}],
                    },
                    {
                        "title": "Playlist Original",
                        "artists": [{"name": self.artist_name}],
                    },
                ]
            }

    result = ArtistPopularTracksService(
        client_factory=VersionedClient
    ).get_popular_tracks("Example Artist")

    assert [track.title for track in result.tracks] == [
        "Original Song",
        "Another Original",
        "Playlist Original",
    ]


def test_artist_top_ten_rejects_tracks_without_artist_credits():
    class MissingCreditsClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {"tracks": [{"title": "Uncredited upload"}]}

    try:
        ArtistPopularTracksService(
            client_factory=MissingCreditsClient
        ).get_popular_tracks("Example Artist")
    except LookupError as exc:
        assert getattr(exc, "reason", None) == "filtered"
    else:
        raise AssertionError("Uncredited uploads must not enter the artist Top-10")


def test_artist_top_ten_version_filter_preserves_ordinary_cover_titles():
    is_alternative = ArtistPopularTracksService._is_alternative_version

    assert not is_alternative("Cover Me")
    assert not is_alternative("Cover Story")
    assert is_alternative("Song - Cover")
    assert is_alternative("Song (Remix)")
    assert is_alternative("Song Speed Up")


def test_artist_top_ten_filters_common_alternative_recording_labels():
    is_alternative = ArtistPopularTracksService._is_alternative_version

    for title in (
        "Song (Live)",
        "Song - Acoustic",
        "Song (Instrumental)",
        "Song Karaoke",
        "Song (Remastered)",
        "Song - Unplugged",
    ):
        assert is_alternative(title), title

    # A version word at the start of an ordinary title is not a version label.
    assert not is_alternative("Live Forever")


def test_previous_artist_cache_namespace_is_ignored_after_version_filter_change(
    tmp_path,
):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    cache.set_artist_popular(
        "artist-popular-v4 Example Artist",
        "Example Artist",
        [
            {"title": "Song (Live)", "artist": "Example Artist"},
            *[
                {"title": f"Stale Song {index}", "artist": "Example Artist"}
                for index in range(2, 11)
            ],
        ],
        ttl_seconds=3600,
    )
    client = FakeClient()
    service = ArtistPopularTracksService(
        cache_ttl=3600,
        client_factory=lambda: client,
        cache=cache,
    )

    try:
        result = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert result.tracks[0].title == "Song 1"
    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_playlist_failure_without_profile_tracks_is_reported_as_provider_error():
    class UnavailablePlaylistClient(FakeClient):
        def get_artist(self, artist_id):
            return {
                "name": "Example Artist",
                "songs": {
                    "browseId": "popular-songs-playlist",
                    "results": [],
                },
            }

        def get_playlist(self, browse_id, limit):
            raise OSError("playlist endpoint unavailable")

    try:
        ArtistPopularTracksService(
            client_factory=UnavailablePlaylistClient
        ).get_popular_tracks("Example Artist")
    except OSError as exc:
        assert "playlist endpoint unavailable" in str(exc)
    else:
        raise AssertionError(
            "A provider failure without usable profile tracks must not "
            "be reported as not found"
        )


def test_full_profile_top_ten_skips_unnecessary_playlist_request():
    class FullProfileClient(FakeClient):
        def get_artist(self, artist_id):
            return {
                "name": self.artist_name,
                "songs": {
                    "browseId": "popular-songs-playlist",
                    "results": [
                        {
                            "title": f"Profile Song {index}",
                            "artists": [{"name": self.artist_name}],
                        }
                        for index in range(1, 11)
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            raise AssertionError("A full profile Top 10 must not request the playlist")

    client = FullProfileClient()
    result = ArtistPopularTracksService(
        client_factory=lambda: client
    ).get_popular_tracks("Example Artist")

    assert len(result.tracks) == 10
    assert [track.title for track in result.tracks] == [
        f"Profile Song {index}" for index in range(1, 11)
    ]


def test_artist_popular_cache_discards_malformed_tracks_and_duration(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    query = "artist-popular-v6 Example Artist"
    cache.set_artist_popular(
        query,
        "Example Artist",
        [{"title": "Original", "artist": "Example Artist"}],
    )
    connection = cache._connect()
    try:
        connection.execute(
            "UPDATE artist_popular_cache SET tracks_json = ? "
            "WHERE normalized_artist = ?",
            (
                '[null, "broken", {"title": "Valid Track", '
                '"artist": "Example Artist", "duration_seconds": "invalid"}, '
                '{"title": "", "artist": "Example Artist"}, '
                '{"title": {"unexpected": "object"}, "artist": "Example Artist"}, '
                '{"title": "Malformed artist", "artist": ["Example Artist"]}]',
                "artist-popular-v6 example artist",
            ),
        )
        connection.commit()
    finally:
        connection.close()

    try:
        cached = cache.get_artist_popular(query, ttl_seconds=3600)
    finally:
        cache.close()

    assert cached == {
        "artist": "Example Artist",
        "tracks": [
            {
                "title": "Valid Track",
                "artist": "Example Artist",
            }
        ],
    }


def test_artist_popular_cache_honors_requested_read_ttl(monkeypatch, tmp_path):
    import music.infrastructure.cache.sqlite_music_cache as cache_module

    clock = [1000.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: clock[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    query = "artist-popular-v6 Example Artist"
    cache.set_artist_popular(
        query,
        "Example Artist",
        [{"title": "Track", "artist": "Example Artist"}],
        ttl_seconds=3600,
    )

    clock[0] += 1
    try:
        # The requested TTL is exclusive at its exact age boundary.
        assert cache.get_artist_popular(query, ttl_seconds=1) is None
        assert cache.get_artist_popular(query, ttl_seconds=2) == {
            "artist": "Example Artist",
            "tracks": [
                {
                    "title": "Track",
                    "artist": "Example Artist",
                }
            ],
        }
    finally:
        cache.close()


def test_malformed_artist_cache_payloads_are_treated_as_misses():
    class MalformedCache:
        def __init__(self, payload):
            self.payload = payload

        def get_artist_popular(self, *_args, **_kwargs):
            return self.payload

        def set_artist_popular(self, *_args, **_kwargs):
            return None

        def clear_artist_popular(self, *_args, **_kwargs):
            return None

    malformed_payloads = [
        ["not", "a", "mapping"],
        {"artist": "Example Artist", "tracks": 123},
        {"artist": "Example Artist", "tracks": "not-a-track-list"},
    ]
    for payload in malformed_payloads:
        client = FakeClient()
        service = ArtistPopularTracksService(
            cache_ttl=60,
            client_factory=lambda client=client: client,
            cache=MalformedCache(payload),
        )

        result = service.get_popular_tracks("Example Artist")

        assert len(result.tracks) == 10
        assert client.search_calls == [("Example Artist", "artists", 5)]


def test_artist_track_with_non_iterable_artist_credits_is_rejected_safely():
    class MalformedCreditsClient(FakeClient):
        def get_playlist(self, browse_id, limit):
            return {
                "tracks": [
                    {"title": "Malformed credits", "artists": 123},
                    {
                        "title": "Valid track",
                        "artist": "Example Artist",
                        "artists": [{"name": "Example Artist"}],
                    },
                ]
            }

    result = ArtistPopularTracksService(
        client_factory=MalformedCreditsClient
    ).get_popular_tracks("Example Artist")

    assert result.tracks == (PopularArtistTrack("Valid track", "Example Artist"),)


def test_expired_partial_cache_is_fallback_when_provider_refresh_fails(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as cache_module
    from music.infrastructure.providers.artist_popular_catalog import PARTIAL_CACHE_TTL_SECONDS

    clock = [1000.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: clock[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    query = "artist-popular-v6 Example Artist"
    cache.set_artist_popular(
        query,
        "Example Artist",
        [
            {"title": f"Cached Song {index}", "artist": "Example Artist"}
            for index in range(1, 7)
        ],
        ttl_seconds=3600,
    )
    clock[0] += PARTIAL_CACHE_TTL_SECONDS + 1

    class UnavailableClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            raise OSError("provider unavailable")

    client = UnavailableClient()
    service = ArtistPopularTracksService(
        cache_ttl=3600,
        client_factory=lambda: client,
        cache=cache,
    )
    try:
        result = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert len(result.tracks) == 6
    assert result.tracks[0].title == "Cached Song 1"
    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_cached_top_ten_filters_duplicates_and_alternative_versions(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    query = "artist-popular-v6 Example Artist"
    cache.set_artist_popular(
        query,
        "Example Artist",
        [
            {"title": "Original", "artist": "Example Artist"},
            {"title": "Original", "artist": "Example Artist"},
            {"title": "Original Remix", "artist": "Example Artist"},
            {"title": "Other Artist Track", "artist": "Other Artist"},
            {"title": "Valid", "artist": "Example Artist"},
        ],
        ttl_seconds=3600,
    )

    class UnavailableClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            raise OSError("provider unavailable")

    client = UnavailableClient()
    service = ArtistPopularTracksService(
        cache_ttl=3600,
        client_factory=lambda: client,
        cache=cache,
    )
    try:
        result = service.get_popular_tracks("Example Artist")
    finally:
        cache.close()

    assert [track.title for track in result.tracks] == ["Original", "Valid"]


def test_cancelled_singleflight_leader_does_not_abort_shared_artist_lookup():
    from music.infrastructure.cache.single_flight import SingleFlightCancelled

    entered = Event()
    release = Event()
    leader_cancel = Event()

    class BlockingClient(FakeClient):
        def search(self, query, filter, limit):
            entered.set()
            assert release.wait(timeout=2)
            return super().search(query, filter, limit)

    client = BlockingClient()
    service = ArtistPopularTracksService(client_factory=lambda: client)

    def run_follower():
        return service.get_popular_tracks("Example Artist")

    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(
            service.get_popular_tracks,
            "Example Artist",
            cancel_event=leader_cancel,
        )
        assert entered.wait(timeout=1)
        follower = executor.submit(run_follower)

        deadline = time.monotonic() + 1
        joined = 0
        while time.monotonic() < deadline:
            with service._single_flight._lock:
                call = service._single_flight._inflight.get("example artist")
                joined = call.waiters if call is not None else 0
            if joined == 2:
                break
            time.sleep(0.005)
        assert joined == 2

        leader_cancel.set()
        release.set()
        try:
            leader.result(timeout=2)
        except SingleFlightCancelled:
            pass
        else:
            raise AssertionError("cancelled leader should stop waiting for its result")
        follower_result = follower.result(timeout=2)

    assert follower_result.artist == "Example Artist"
    assert len(follower_result.tracks) == 10
    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_artist_lookup_deadline_is_shared_across_provider_stages(monkeypatch):
    import music.infrastructure.providers.artist_popular_catalog as provider_module
    from music.domain.models.search_deadline import SearchDeadline
    from music.infrastructure.cache.single_flight import SingleFlightTimeout

    clock = [100.0]
    monkeypatch.setattr(provider_module.time, "monotonic", lambda: clock[0])

    class SlowSearchClient(FakeClient):
        def search(self, query, filter, limit):
            self.search_calls.append((query, filter, limit))
            clock[0] = 111.0
            return [{"browseId": "artist-channel-id", "artist": query}]

        def get_artist(self, artist_id):
            raise AssertionError("profile request must respect the expired deadline")

    client = SlowSearchClient()
    service = ArtistPopularTracksService(client_factory=lambda: client)

    try:
        service.get_popular_tracks(
            "Example Artist",
            deadline=SearchDeadline(110.0),
        )
    except SingleFlightTimeout:
        pass
    else:
        raise AssertionError("expired artist lookup should stop")

    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_singleflight_failure_uses_each_callers_own_partial_cache_fallback():
    provider_started = Event()
    release_provider = Event()
    leader_error = []

    partial_tracks = [
        {"title": "Cached Song", "artist": "Example Artist"},
    ]

    caller = local()

    class PerCallerCache:
        def get_artist_popular(self, query, *, ttl_seconds):
            if query.startswith("artist-popular-v6 "):
                if getattr(caller, "use_partial_cache", False):
                    return {
                        "artist": "Example Artist",
                        "tracks": partial_tracks,
                    }
            return None

    class FailingClient(FakeClient):
        def search(self, query, filter, limit):
            provider_started.set()
            assert release_provider.wait(timeout=2)
            raise OSError("provider unavailable")

    service = ArtistPopularTracksService(
        client_factory=FailingClient,
        cache=PerCallerCache(),
    )

    def run_leader():
        try:
            service.get_popular_tracks("Example Artist")
        except OSError as exc:
            leader_error.append(exc)
        else:
            raise AssertionError("leader should receive provider failure")

    def run_follower():
        caller.use_partial_cache = True
        return service.get_popular_tracks("Example Artist")

    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(run_leader)
        assert provider_started.wait(timeout=1)
        follower = executor.submit(run_follower)

        deadline = time.monotonic() + 1
        joined = 0
        while time.monotonic() < deadline:
            with service._single_flight._lock:
                call = service._single_flight._inflight.get("example artist")
                joined = call.waiters if call is not None else 0
            if joined == 2:
                break
            time.sleep(0.005)
        assert joined == 2
        release_provider.set()
        leader.result(timeout=2)
        follower_result = follower.result(timeout=2)

    assert len(leader_error) == 1
    assert [track.title for track in follower_result.tracks] == ["Cached Song"]


def test_fast_itunes_catalog_returns_top_ten_without_ytmusic():
    candidates = [
        TrackCandidate(
            artist="Example Artist",
            title=f"iTunes Song {index}",
            provider="itunes",
            duration_seconds=180 + index,
        )
        for index in range(1, 13)
    ]

    class FastCatalog:
        calls = []

        def search(self, query, *, limit, deadline):
            self.calls.append((query, limit, deadline.remaining_seconds()))
            return ProviderOutcome.ok("itunes", candidates)

    def unexpected_ytmusic_call():
        raise AssertionError(
            "YTMusic must not be called for a sufficient iTunes result"
        )

    catalog = FastCatalog()
    service = ArtistPopularTracksService(
        client_factory=unexpected_ytmusic_call,
        itunes_catalog=catalog,
    )

    result = service.get_popular_tracks("Example Artist")

    assert len(result.tracks) == 10
    assert result.tracks[0].title == "iTunes Song 1"
    assert result.tracks[-1].title == "iTunes Song 10"
    assert catalog.calls[0][0:2] == ("Example Artist", 25)
    assert 0 < catalog.calls[0][2] <= 2.5


def test_itunes_catalog_filters_artist_mismatch_versions_and_duplicates():
    candidates = [
        TrackCandidate("Example Artist", "Track 1", "itunes"),
        TrackCandidate("Example Artist", "Track 1", "itunes"),
        TrackCandidate("Other Artist", "Wrong Artist Track", "itunes"),
        TrackCandidate("Example Artist", "Track Remix", "itunes"),
        TrackCandidate("Example Artist", "Track Live", "itunes"),
        TrackCandidate("Example Artist", "Track Live at Wembley", "itunes"),
        TrackCandidate("Example Artist", "Track Cover", "itunes"),
        TrackCandidate("Example Artist", "Track Cover Version", "itunes"),
        *[
            TrackCandidate("Example Artist", f"Track {index}", "itunes")
            for index in range(2, 7)
        ],
    ]

    class Catalog:
        def search(self, _query, *, limit, deadline):
            return ProviderOutcome.ok("itunes", candidates)

    def unexpected_ytmusic_call():
        raise AssertionError("filtered iTunes results should still fill the fast tier")

    service = ArtistPopularTracksService(
        client_factory=unexpected_ytmusic_call,
        itunes_catalog=Catalog(),
    )

    result = service.get_popular_tracks("Example Artist")

    assert [track.title for track in result.tracks] == [
        "Track 1",
        "Track 2",
        "Track 3",
        "Track 4",
        "Track 5",
        "Track 6",
    ]


def test_profile_tracks_survive_playlist_child_timeout():
    class PartialProfileClient(FakeClient):
        def get_artist(self, artist_id):
            return {
                "name": self.artist_name,
                "songs": {
                    "browseId": "popular-songs-playlist",
                    "results": [
                        {
                            "title": f"Profile Song {index}",
                            "artists": [{"name": self.artist_name}],
                        }
                        for index in range(1, 4)
                    ],
                },
            }

        def get_playlist(self, browse_id, limit):
            self.playlist_calls.append((browse_id, limit))
            raise SingleFlightTimeout("playlist budget expired")

    class EmptyCatalog:
        def search(self, _query, *, limit, deadline):
            return ProviderOutcome.empty("itunes")

    client = PartialProfileClient()
    service = ArtistPopularTracksService(
        client_factory=lambda: client,
        itunes_catalog=EmptyCatalog(),
    )

    result = service.get_popular_tracks("Example Artist")

    assert [track.title for track in result.tracks] == [
        "Profile Song 1",
        "Profile Song 2",
        "Profile Song 3",
    ]
    assert client.playlist_calls == [("popular-songs-playlist", 7)]


def test_popular_artist_cache_ttls_match_full_and_partial_policy():
    from music.infrastructure.providers.artist_popular_catalog import DEFAULT_CACHE_TTL

    assert DEFAULT_CACHE_TTL == 24 * 60 * 60


def test_itunes_catalog_error_falls_back_to_ytmusic():
    class BrokenCatalog:
        def search(self, _query, *, limit, deadline):
            raise OSError("iTunes is unavailable")

    client = FakeClient()
    result = ArtistPopularTracksService(
        client_factory=lambda: client,
        itunes_catalog=BrokenCatalog(),
    ).get_popular_tracks("Example Artist")

    assert len(result.tracks) == 10
    assert client.search_calls == [("Example Artist", "artists", 5)]


def test_sparse_artist_result_is_cached_with_short_ttl(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as cache_module
    from music.infrastructure.providers.artist_popular_catalog import (
        PopularArtistResult,
        PopularArtistTrack,
        SPARSE_CACHE_TTL_SECONDS,
    )

    clock = [1000.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: clock[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")

    class SparseService(ArtistPopularTracksService):
        def _fetch_popular_tracks(self, query, *, deadline=None, cancel_event=None):
            return PopularArtistResult(
                artist=query,
                tracks=(
                    PopularArtistTrack("Song 1", query),
                    PopularArtistTrack("Song 2", query),
                    PopularArtistTrack("Song 3", query),
                ),
            )

    service = SparseService(cache_ttl=3600, cache=cache)
    query = "artist-popular-v6 Sparse Artist"
    try:
        result = service.get_popular_tracks("Sparse Artist")
        cached = cache.get_artist_popular(
            query,
            ttl_seconds=SPARSE_CACHE_TTL_SECONDS + 1,
        )
        clock[0] += SPARSE_CACHE_TTL_SECONDS + 1
        expired = cache.get_artist_popular(
            query,
            ttl_seconds=SPARSE_CACHE_TTL_SECONDS + 1,
        )
    finally:
        cache.close()

    assert len(result.tracks) == 3
    assert cached is not None and len(cached["tracks"]) == 3
    assert expired is None
