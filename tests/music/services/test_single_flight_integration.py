import threading
import time
from concurrent.futures import ThreadPoolExecutor

from music.infrastructure.cache.single_flight import SingleFlightGroup
from music.bootstrap.lyrics_service import LyricsService
from music.bootstrap.runtime import MusicService
from music.domain.results.provider_outcome import ProviderOutcome
from music.infrastructure.cache.sqlite_music_cache import SQLiteMusicCache


def _wait_for_joiners(group, key, expected):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        with group._lock:
            call = group._inflight.get(key)
            joined = call.waiters if call is not None else 0
        if joined == expected:
            return
        time.sleep(0.005)
    raise AssertionError(f"Expected {expected} joined callers, got {joined}")


def test_music_service_coalesces_ten_identical_searches_and_slices_per_caller():
    service = MusicService.__new__(MusicService)
    service._single_flight = SingleFlightGroup()
    service._split_artist_title = lambda _query: {
        "artist": "Artist",
        "title": "Song",
    }
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class Search:
        def search(
            self,
            query,
            *,
            max_results,
            cancel_event,
            expected,
            cache_max_results=None,
        ):
            calls.append(
                (query, max_results, cancel_event, expected, cache_max_results)
            )
            entered.set()
            assert release.wait(timeout=2)
            return [
                {"title": f"Song {index}", "artist": "Artist"} for index in range(10)
            ]

    service._music_search_component = Search()
    key = ("audio", "artist song", ("artist", "song"))
    limits = [2, 3, 4, 5, 6, 7, 8, 9, 10, 1]

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [
            executor.submit(service.search, "Artist Song", limit) for limit in limits
        ]
        assert entered.wait(timeout=2)
        _wait_for_joiners(service._single_flight, key, 10)
        release.set()
        results = [future.result(timeout=3) for future in futures]

    assert len(calls) == 1
    assert [len(result) for result in results] == limits
    assert calls[0][1] == 10
    assert calls[0][2] is None


def test_lyrics_find_record_coalesces_ten_identical_lookups():
    service = LyricsService()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def lookup(query, *, cancel_event, require_lyrics, genius_result, deadline):
        calls.append((query, require_lyrics, genius_result))
        entered.set()
        assert release.wait(timeout=2)
        return {"id": "record-1", "trackName": "Song"}

    service._find_lyrics_record_uncached = lookup
    key = ("lrclib-lookup", "artist song", False, ())

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [
            executor.submit(service.find_lyrics_record, "Artist Song")
            for _ in range(10)
        ]
        assert entered.wait(timeout=2)
        _wait_for_joiners(service._single_flight, key, 10)
        release.set()
        results = [future.result(timeout=3) for future in futures]

    assert len(calls) == 1
    assert all(result["id"] == "record-1" for result in results)


def test_genius_search_outcome_coalesces_identical_calls():
    service = LyricsService()
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def search(query, *, context, cancel_event, force_lyric_search, deadline):
        calls.append(query)
        entered.set()
        assert release.wait(timeout=2)
        return ProviderOutcome.from_items(
            "Genius",
            [{"artist": "Artist", "title": "Song", "url": "https://genius.com/song"}],
        )

    service._search_outcome_uncached = search
    key = (
        "genius",
        "artist song",
        service._result_cache_key("Artist Song", None),
    )

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [
            executor.submit(service.search_outcome, "Artist Song") for _ in range(10)
        ]
        assert entered.wait(timeout=2)
        _wait_for_joiners(service._single_flight, key, 10)
        release.set()
        results = [future.result(timeout=3) for future in futures]

    assert len(calls) == 1
    assert all(result.items[0]["title"] == "Song" for result in results)


def test_lrclib_negative_cache_stores_only_confirmed_not_found(monkeypatch, tmp_path):
    import music.bootstrap.lyrics_service as lyrics_module
    from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    service = LyricsService(cache=cache)
    calls = []

    def empty_search(params, *, request, cancel_event, deadline, logger):
        calls.append(dict(params))
        return ProviderOutcome("LRCLIB", ProviderStatus.EMPTY)

    monkeypatch.setattr(lyrics_module, "search_lrclib_outcome", empty_search)
    try:
        first = service._lrclib_search_outcome({"track_name": "Missing Song"})
        second = service._lrclib_search_outcome({"track_name": "Missing Song"})
    finally:
        cache.close()

    assert first.status is ProviderStatus.EMPTY
    assert second.status is ProviderStatus.EMPTY
    assert len(calls) == 1


def test_lrclib_partial_outcome_is_not_negative_cached(monkeypatch, tmp_path):
    import music.bootstrap.lyrics_service as lyrics_module
    from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    service = LyricsService(cache=cache)
    calls = []

    def partial_search(params, *, request, cancel_event, deadline, logger):
        calls.append(dict(params))
        return ProviderOutcome(
            "LRCLIB",
            ProviderStatus.PARTIAL,
            items=({"id": 1, "trackName": "Song"},),
        )

    monkeypatch.setattr(lyrics_module, "search_lrclib_outcome", partial_search)
    try:
        service._lrclib_search_outcome({"track_name": "Partial Song"})
        service._lrclib_search_outcome({"track_name": "Partial Song"})
    finally:
        cache.close()

    assert len(calls) == 2
