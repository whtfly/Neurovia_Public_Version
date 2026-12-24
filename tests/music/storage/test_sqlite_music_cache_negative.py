import sqlite3
from concurrent.futures import ThreadPoolExecutor

from music.domain.results.provider_outcome import ProviderStatus
from music.infrastructure.cache.sqlite_music_cache import SQLiteMusicCache


def test_v4_schema_migration_adds_missing_outcome_status_without_losing_rows(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.set_search(
        "provider",
        "Artist Song",
        5,
        [{"title": "Song", "artist": "Artist"}],
    )
    cache.close()

    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE music_search_cache DROP COLUMN outcome_status")
        connection.execute("PRAGMA user_version=4")
        connection.commit()

    migrated = SQLiteMusicCache(path)
    try:
        assert migrated.get_search("provider", "Artist Song", 5) == [
            {"title": "Song", "artist": "Artist"}
        ]
    finally:
        migrated.close()

    with sqlite3.connect(path) as connection:
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(music_search_cache)"
            ).fetchall()
        }
        status = connection.execute(
            "SELECT outcome_status FROM music_search_cache"
        ).fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]

    assert "outcome_status" in columns
    assert status == "ok"
    assert version == 4


def test_negative_cache_accepts_only_confirmed_empty_outcomes(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        assert not cache.set_negative_search(
            "audio", "unknown song", status=ProviderStatus.TIMEOUT
        )
        assert not cache.set_negative_search(
            "audio", "unknown song", status=ProviderStatus.ERROR
        )
        assert cache.get_search_outcome("audio", "unknown song") is None

        assert cache.set_negative_search(
            "audio",
            "unknown song",
            status=ProviderStatus.EMPTY,
            ttl_seconds=240,
        )
        outcome = cache.get_search_outcome("audio", "UNKNOWN SONG", 5)
    finally:
        cache.close()

    assert outcome is not None
    assert outcome.status is ProviderStatus.EMPTY


def test_raw_search_cache_key_is_independent_of_max_results(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    tracks = [{"title": f"Song {index}", "artist": "Artist"} for index in range(1, 11)]
    try:
        cache.set_search("provider", "Artist Songs", 3, tracks)
        assert len(cache.get_search("provider", "artist songs", 2)) == 2
        assert len(cache.get_search("provider", "ARTIST SONGS", 8)) == 8
        assert len(cache.get_search("provider", "Artist Songs", 10)) == 10
    finally:
        cache.close()


def test_maintenance_prunes_expired_ram_entries(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as cache_module

    now = [1000.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: now[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_search(
            "provider",
            "short lived",
            1,
            [{"title": "Song", "artist": "Artist"}],
            ttl_seconds=1,
        )
        assert cache._memory
        now[0] += 2
        assert cache.maintenance()
        assert not cache._memory
        assert cache._memory_size == 0
    finally:
        cache.close()


def test_artist_popular_lookup_honors_caller_ttl(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as cache_module

    now = [2000.0]
    monkeypatch.setattr(cache_module.time, "time", lambda: now[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_artist_popular(
            "Artist",
            "Artist",
            [{"title": "Song", "artist": "Artist"}],
            ttl_seconds=3600,
        )
        now[0] += 2
        assert cache.get_artist_popular("Artist", ttl_seconds=1) is None
    finally:
        cache.close()


def test_parallel_cache_writes_use_serializable_immediate_transactions(tmp_path):
    path = tmp_path / "music.sqlite3"
    first = SQLiteMusicCache(path)
    second = SQLiteMusicCache(path)

    def write(index):
        cache = first if index % 2 else second
        if index % 4 == 0:
            assert cache.maintenance()
        cache.set_search(
            "provider",
            f"query {index}",
            5,
            [{"title": f"Song {index}", "artist": "Artist"}],
        )
        cached = cache.get_search("provider", f"query {index}", 5)
        assert cached is not None

    try:
        with ThreadPoolExecutor(max_workers=10) as executor:
            list(executor.map(write, range(30)))
    finally:
        first.close()
        second.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_search_cache WHERE outcome_status='ok'"
        ).fetchone()[0]
    assert count == 30
