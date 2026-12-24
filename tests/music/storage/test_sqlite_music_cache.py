import json
import sqlite3
import threading

from music.infrastructure.cache.sqlite_music_cache import SQLiteMusicCache


def test_cache_initializes_versioned_schema_and_persists_search_results(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.set_search(
        "combined",
        "Artist Song",
        5,
        [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
    )
    cache.close()

    with sqlite3.connect(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        rows = connection.execute("SELECT COUNT(*) FROM music_search_cache").fetchone()[
            0
        ]

    assert version == 4
    assert rows == 1


def test_search_results_survive_cache_recreation(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    tracks = [
        {
            "track_id": "video-1",
            "title": "Song",
            "artist": "Artist",
            "url": "https://youtube.com/watch?v=video-1",
            "source": "YouTube",
            "view_count": 123,
            "like_count": 12,
            "ranking_score": 0.9,
        }
    ]

    cache.set_search("combined", "Artist Song", 5, tracks)
    assert cache.get_search("combined", "artist song", 5) == tracks
    cache.close()

    reopened = SQLiteMusicCache(path)
    try:
        assert reopened.get_search("combined", "ARTIST SONG", 5) == tracks
    finally:
        reopened.close()


def test_track_metadata_is_persisted_for_reuse(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    track = {
        "track_id": "video-2",
        "title": "Rare Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=video-2",
        "source": "YouTube",
        "channel": "Artist - Topic",
        "channel_id": "channel-2",
        "view_count": 42,
        "like_count": 4,
        "upload_date": "20261101",
        "originality_score": 1.0,
    }

    try:
        cache.set_search("combined", "rare song", 5, [track])
        metadata = cache.get_track_metadata(
            "YouTube",
            track_id="video-2",
        )
    finally:
        cache.close()

    assert metadata is not None
    assert metadata["view_count"] == 42
    assert metadata["channel"] == "Artist - Topic"
    assert metadata["channel_id"] == "channel-2"
    assert metadata["originality_score"] == 1.0


def test_cache_stores_query_digest_not_raw_lyric_text(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    private_lyric = "private lyric words that should not be stored"
    try:
        cache.set_search(
            "combined",
            private_lyric,
            5,
            [
                {
                    "title": "Song",
                    "artist": "Artist",
                    "url": "https://example.com/song",
                    "source": "YouTube",
                }
            ],
        )
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        stored_query = connection.execute(
            "SELECT query FROM music_search_cache"
        ).fetchone()[0]

    assert private_lyric not in stored_query
    assert len(stored_query) == 64


def test_cache_expires_search_results(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as module

    now = [1000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
            ttl_seconds=5,
        )
        assert cache.get_search("combined", "Artist Song", 5) is not None

        now[0] = 1006.0
        assert cache.get_search("combined", "Artist Song", 5) is None
    finally:
        cache.close()


def test_track_metadata_expires_and_is_deleted(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as module

    now = [10_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    track = {
        "track_id": "old-track",
        "title": "Old Song",
        "artist": "Artist",
        "url": "https://youtube.com/watch?v=old-track",
        "source": "YouTube",
        "view_count": 10,
    }

    try:
        cache.set_search("combined", "old song", 5, [track])
        now[0] += 8 * 24 * 60 * 60
        assert (
            cache.get_track_metadata(
                "YouTube",
                track_id="old-track",
            )
            is None
        )
        with sqlite3.connect(path) as connection:
            count_before_maintenance = connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata"
            ).fetchone()[0]
        assert count_before_maintenance == 1
        assert cache.maintenance() is True
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata"
        ).fetchone()[0]
    assert count == 0


def test_track_catalog_is_bounded_to_configured_record_count(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path, max_track_records=2)
    tracks = [
        {
            "track_id": f"video-{index}",
            "title": f"Song {index}",
            "artist": "Artist",
            "url": f"https://youtube.com/watch?v={index}",
            "source": "YouTube",
        }
        for index in range(3)
    ]

    try:
        cache.set_search("combined", "artist songs", 5, tracks)
        # Record-count and database-size pruning now run in explicit maintenance,
        # not on the latency-sensitive search write path.
        cache.maintenance()
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_track_metadata"
        ).fetchone()[0]
    assert count <= 2


def test_in_memory_lru_never_exceeds_its_byte_budget(tmp_path):
    cache = SQLiteMusicCache(
        tmp_path / "music.sqlite3",
        max_memory_bytes=1024,
    )
    try:
        for index in range(5):
            cache.set_search(
                "combined",
                f"artist song {index}",
                5,
                [
                    {
                        "title": "Song " + ("x" * 400),
                        "artist": "Artist",
                        "url": f"https://example.com/{index}",
                        "source": "YouTube",
                    }
                ],
            )
        assert cache._memory_size <= cache.max_memory_bytes
    finally:
        cache.close()


def test_artist_top_ten_cache_persists_with_normalized_query_and_ttl(
    tmp_path, monkeypatch
):
    import music.infrastructure.cache.sqlite_music_cache as module

    now = [20_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_artist_popular(
            "  Ёлка   ",
            "Ёлка",
            [
                {"title": "Город обмана", "artist": "Ёлка"},
                {"title": "Прованс", "artist": "Ёлка"},
            ],
            ttl_seconds=10,
        )
        cached = cache.get_artist_popular("ёлка")
        assert cached == {
            "artist": "Ёлка",
            "tracks": [
                {"title": "Город обмана", "artist": "Ёлка"},
                {"title": "Прованс", "artist": "Ёлка"},
            ],
        }
        cache.close()

        reopened = SQLiteMusicCache(path)
        try:
            assert reopened.get_artist_popular("ЁЛКА") == cached
            now[0] += 11
            assert reopened.get_artist_popular("ёлка") is None
        finally:
            reopened.close()
    finally:
        # close() is idempotent for the in-memory portion.
        cache.close()


def test_artist_top_ten_cache_persists_known_track_duration(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_artist_popular(
            "Artist",
            "Artist",
            [
                {
                    "title": "Timed Song",
                    "artist": "Artist",
                    "duration_seconds": 225,
                }
            ],
        )
        assert cache.get_artist_popular("artist") == {
            "artist": "Artist",
            "tracks": [
                {
                    "title": "Timed Song",
                    "artist": "Artist",
                    "duration_seconds": 225,
                }
            ],
        }
    finally:
        cache.close()


def test_artist_top_ten_cache_is_bounded_to_configured_artist_count(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        for index in range(4):
            cache.set_artist_popular(
                f"Artist {index}",
                f"Artist {index}",
                [{"title": f"Song {index}", "artist": f"Artist {index}"}],
                max_artists=2,
            )
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM artist_popular_cache"
        ).fetchone()[0]
    assert count <= 2


def test_telegram_file_id_cache_is_scoped_by_provider_track_and_quality(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        assert cache.set_telegram_file_id("YouTube", "track-1", "best", "file-id-1")
        assert cache.get_telegram_file_id("YouTube", "track-1", "best") == "file-id-1"
        assert cache.get_telegram_file_id("SoundCloud", "track-1", "best") is None
        assert cache.get_telegram_file_id("YouTube", "track-1", "medium") is None
        assert cache.get_telegram_file_id("YouTube", "track-2", "best") is None
        assert cache.delete_telegram_file_id("YouTube", "track-1", "best")
        assert cache.get_telegram_file_id("YouTube", "track-1", "best") is None
        assert cache.set_telegram_file_id("YouTube", "track-1", "best", "file-id-2")
        assert cache.get_telegram_file_id("YouTube", "track-1", "best") == "file-id-2"
    finally:
        cache.close()


def test_telegram_file_id_cache_preserves_case_sensitive_track_identity(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_telegram_file_id("YouTube", "AbC123", "best", "upper-id")
        cache.set_telegram_file_id("YouTube", "abc123", "best", "lower-id")
        assert cache.get_telegram_file_id("YouTube", "AbC123", "best") == "upper-id"
        assert cache.get_telegram_file_id("YouTube", "abc123", "best") == "lower-id"
    finally:
        cache.close()


def test_telegram_file_id_cache_rejects_empty_values(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        assert not cache.set_telegram_file_id("YouTube", "track-1", "best", "")
        assert cache.get_telegram_file_id("YouTube", "track-1", "best") is None
    finally:
        cache.close()


def test_schema_v1_migrates_to_v4_without_losing_search_cache(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.set_search(
        "combined",
        "Artist Song",
        5,
        [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
    )
    cache.close()

    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE artist_popular_cache")
        connection.execute("PRAGMA user_version=1")
        connection.commit()

    migrated = SQLiteMusicCache(path)
    try:
        assert migrated.get_search("combined", "Artist Song", 5) == [
            {"title": "Song", "artist": "Artist", "source": "YouTube"}
        ]
        migrated.set_artist_popular(
            "Artist",
            "Artist",
            [{"title": "Song", "artist": "Artist"}],
        )
        assert migrated.get_artist_popular("artist") is not None
    finally:
        migrated.close()

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4


def test_existing_schema_v2_is_opened_without_losing_top_ten_cache(tmp_path):
    path = tmp_path / "music.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE artist_popular_cache (
                normalized_artist TEXT PRIMARY KEY,
                artist TEXT NOT NULL,
                tracks_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO artist_popular_cache (
                normalized_artist, artist, tracks_json, created_at, expires_at
            ) VALUES ('artist', 'Artist', '[]', 1, 9999999999)
            """
        )
        connection.execute("PRAGMA user_version=2")
        connection.commit()

    cache = SQLiteMusicCache(path)
    try:
        assert cache.get_search("combined", "missing", 5) is None
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert (
            connection.execute(
                "SELECT artist FROM artist_popular_cache WHERE normalized_artist='artist'"
            ).fetchone()[0]
            == "Artist"
        )


def test_unknown_future_schema_version_is_rejected(tmp_path):
    path = tmp_path / "music.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version=5")
        connection.commit()

    try:
        SQLiteMusicCache(path)
    except RuntimeError as exc:
        assert str(exc) == "Unsupported music cache schema version: 5"
    else:
        raise AssertionError("A future schema version must be rejected")


def test_lrclib_lyrics_are_persisted_and_retrieved_by_track_id_with_ttl(
    tmp_path, monkeypatch
):
    import music.infrastructure.cache.sqlite_music_cache as module

    now = [50_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    record = {
        "id": 123,
        "trackName": "Nightcall",
        "artistName": "Kavinsky",
        "plainLyrics": "First verse\\n\\nChorus",
        "syncedLyrics": None,
        "instrumental": False,
    }

    try:
        cache.set_lyrics_record(123, record, ttl_seconds=10)
        assert cache.get_lyrics_record("123") == {
            **record,
            "track_id": "123",
            "source": "LRCLIB",
        }
        cache.close()

        reopened = SQLiteMusicCache(path)
        try:
            assert (
                reopened.get_lyrics_record(123)["plainLyrics"]
                == "First verse\\n\\nChorus"
            )
            now[0] += 11
            assert reopened.get_lyrics_record(123) is None
        finally:
            reopened.close()
    finally:
        cache.close()


def test_genius_lyrics_keep_provider_identity_in_shared_cache(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    record = {
        "id": "g123",
        "trackName": "Verified Song",
        "artistName": "Artist",
        "plainLyrics": "Verified verse",
        "provider": "GENIUS",
        "source_url": "https://genius.com/example",
    }

    try:
        cache.set_lyrics_record("g123", record)
        cached = cache.get_lyrics_record("g123")
        assert cached["provider"] == "GENIUS"
        assert cached["source"] == "GENIUS"
        assert cached["source_url"] == "https://genius.com/example"
    finally:
        cache.close()


def test_lrclib_lyrics_do_not_pollute_video_track_metadata(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_lyrics_record(
            321,
            {
                "id": 321,
                "trackName": "Song",
                "artistName": "Artist",
                "plainLyrics": "Verse",
            },
        )
        assert cache.get_track_metadata("LRCLIB", track_id="321") is None
    finally:
        cache.close()


def test_get_search_rejects_non_dict_items_in_cached_payload(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_search("combined", "Artist Song", 5, [{"title": "Song"}])
        key = cache._key("combined", "Artist Song", 5)
        cache._memory.clear()
        cache._memory_size = 0
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE music_search_cache SET payload = ? WHERE cache_key = ?",
                ('["corrupt-item"]', key),
            )
            connection.commit()
        assert cache.get_search("combined", "Artist Song", 5) is None
    finally:
        cache.close()


def test_genius_lyrics_record_does_not_create_track_metadata(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_lyrics_record(
            "g123",
            {
                "id": "g123",
                "provider": "GENIUS",
                "trackName": "Song",
                "artistName": "Artist",
                "plainLyrics": "Verse",
            },
        )

        assert cache.get_lyrics_record("g123")["provider"] == "GENIUS"
        with sqlite3.connect(cache.path) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata"
            ).fetchone()[0]
        assert count == 0
    finally:
        cache.close()


def test_delete_lyrics_record_invalidates_memory_and_sqlite(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_lyrics_record("123", {"id": 123, "plainLyrics": "Verse"})
        assert cache.get_lyrics_record("123") is not None
        cache.delete_lyrics_record("123")
        assert cache.get_lyrics_record("123") is None
    finally:
        cache.close()


def test_delete_lyrics_record_serializes_with_concurrent_set(tmp_path, monkeypatch):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    delete_waiting = threading.Event()
    allow_delete = threading.Event()
    errors = []

    class ControlledWriteLock:
        def __init__(self):
            self._lock = threading.Lock()

        def __enter__(self):
            if threading.current_thread().name == "lyrics-delete":
                delete_waiting.set()
                if not allow_delete.wait(timeout=5):
                    raise TimeoutError("test did not release lyrics deletion")
            self._lock.acquire()
            return self

        def __exit__(self, *_args):
            self._lock.release()

    try:
        cache.set_lyrics_record(
            "123",
            {"id": 123, "plainLyrics": "Old verse"},
        )
        monkeypatch.setattr(cache, "_write_lock", ControlledWriteLock())

        def delete_record():
            try:
                cache.delete_lyrics_record("123")
            except Exception as exc:
                errors.append(exc)

        def replace_record():
            try:
                cache.set_lyrics_record(
                    "123",
                    {"id": 123, "plainLyrics": "New verse"},
                )
            except Exception as exc:
                errors.append(exc)

        delete_thread = threading.Thread(
            target=delete_record,
            name="lyrics-delete",
        )
        writer_thread = threading.Thread(
            target=replace_record,
            name="lyrics-writer",
        )
        delete_thread.start()
        assert delete_waiting.wait(timeout=5)

        writer_thread.start()
        writer_thread.join(timeout=5)
        assert not writer_thread.is_alive()

        allow_delete.set()
        delete_thread.join(timeout=5)
        assert not delete_thread.is_alive()
        assert errors == []
        assert cache.get_lyrics_record("123") is None

        with sqlite3.connect(cache.path) as connection:
            row_count = connection.execute(
                "SELECT COUNT(*) FROM music_search_cache WHERE cache_key = ?",
                (cache._key("lrclib_lyrics", "123", 1),),
            ).fetchone()[0]
        assert row_count == 0
    finally:
        allow_delete.set()
        cache.close()


def test_upsert_tracks_skips_genius_and_entries_without_identity(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_search(
            "combined",
            "query",
            5,
            [
                {
                    "source": "GENIUS",
                    "track_id": "genius-id",
                    "url": "https://genius.com/song",
                    "title": "Song",
                    "artist": "Artist",
                },
                {
                    "source": "YouTube",
                    "title": "Missing identity",
                    "artist": "Artist",
                },
            ],
        )
        with sqlite3.connect(cache.path) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata"
            ).fetchone()[0]
        assert count == 0
    finally:
        cache.close()


def test_schema_v2_migration_removes_legacy_empty_genius_metadata(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    cache.close()

    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            INSERT INTO music_track_metadata (
                track_key, provider, title, artist, updated_at
            ) VALUES ('legacy-genius', 'GENIUS', 'Без названия', '', 1)
            """
        )
        connection.execute("PRAGMA user_version=2")
        connection.commit()

    migrated = SQLiteMusicCache(path)
    migrated.close()

    with sqlite3.connect(path) as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM music_track_metadata WHERE track_key='legacy-genius'"
            ).fetchone()[0]
            == 0
        )
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4


def test_search_write_does_not_run_expensive_pruning(tmp_path, monkeypatch):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")

    def fail_if_pruned(*_args, **_kwargs):
        raise AssertionError("pruning must not run in set_search")

    monkeypatch.setattr(cache, "_prune", fail_if_pruned)
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
        )
        assert cache.get_search("combined", "Artist Song", 5) is not None
    finally:
        cache.close()


def test_expired_search_entries_are_removed_by_maintenance(tmp_path, monkeypatch):
    import music.infrastructure.cache.sqlite_music_cache as module

    now = [1_000.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [{"title": "Song", "artist": "Artist", "source": "YouTube"}],
            ttl_seconds=5,
        )
        now[0] = 1_006.0
        assert cache.get_search("combined", "Artist Song", 5) is None

        with sqlite3.connect(path) as connection:
            before = connection.execute(
                "SELECT COUNT(*) FROM music_search_cache"
            ).fetchone()[0]
        assert before == 1

        assert cache.maintenance() is True

        with sqlite3.connect(path) as connection:
            after = connection.execute(
                "SELECT COUNT(*) FROM music_search_cache"
            ).fetchone()[0]
        assert after == 0
    finally:
        cache.close()


def test_empty_provider_result_is_not_cached_as_not_found(tmp_path):
    path = tmp_path / "music.sqlite3"
    cache = SQLiteMusicCache(path)
    try:
        cache.set_search("youtube", "missing track", 5, [])
        assert cache.get_search("youtube", "missing track", 5) is None
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM music_search_cache"
        ).fetchone()[0]
    assert count == 0


def test_disk_read_does_not_overwrite_newer_memory_write(tmp_path, monkeypatch):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    old_result = [{"title": "Old Song", "source": "YouTube"}]
    new_result = [{"title": "New Song", "source": "YouTube"}]
    cache.set_search("combined", "same query", 5, old_result)
    key = cache._key("combined", "same query", 5)
    with cache._lock:
        cached = cache._memory.pop(key)
        cache._memory_size -= cached[2]

    remember = cache._remember

    def remember_with_interleaving(key, payload, expires_at, **kwargs):
        if kwargs.get("preserve_existing"):
            cache.set_search("combined", "same query", 5, new_result)
        return remember(key, payload, expires_at, **kwargs)

    monkeypatch.setattr(cache, "_remember", remember_with_interleaving)
    try:
        assert cache.get_search("combined", "same query", 5) == new_result
        assert cache.get_search("combined", "same query", 5) == new_result
    finally:
        cache.close()


def test_concurrent_set_search_keeps_ram_and_sqlite_in_write_order(
    tmp_path, monkeypatch
):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    first_inside_remember = threading.Event()
    release_first = threading.Event()
    second_attempting_lock = threading.Event()
    original_remember = cache._remember
    first_call = True
    call_lock = threading.Lock()
    errors = []

    def remember_with_barrier(key, payload, expires_at, **kwargs):
        nonlocal first_call
        with call_lock:
            should_pause = first_call
            first_call = False
        original_remember(key, payload, expires_at, **kwargs)
        if should_pause:
            first_inside_remember.set()
            if not release_first.wait(timeout=5):
                raise TimeoutError("test did not release first cache writer")

    class ObservedWriteLock:
        def __init__(self):
            self._lock = threading.Lock()

        def __enter__(self):
            if threading.current_thread().name == "second-writer":
                second_attempting_lock.set()
            self._lock.acquire()
            return self

        def __exit__(self, *_args):
            self._lock.release()

    monkeypatch.setattr(cache, "_remember", remember_with_barrier)
    monkeypatch.setattr(cache, "_write_lock", ObservedWriteLock())

    def write_first():
        try:
            cache.set_search(
                "combined",
                "same query",
                5,
                [{"title": "First", "source": "YouTube"}],
            )
        except Exception as exc:
            errors.append(exc)

    def write_second():
        try:
            cache.set_search(
                "combined",
                "same query",
                5,
                [{"title": "Second", "source": "YouTube"}],
            )
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=write_first)
    second = threading.Thread(target=write_second, name="second-writer")
    first.start()
    try:
        assert first_inside_remember.wait(timeout=5)
        second.start()
        assert second_attempting_lock.wait(timeout=5)
    finally:
        release_first.set()
        first.join(timeout=5)
        if second.ident is not None:
            second.join(timeout=5)

    try:
        assert not first.is_alive()
        assert not second.is_alive()
        assert errors == []
        expected = [{"title": "Second", "source": "YouTube"}]
        assert cache.get_search("combined", "same query", 5) == expected

        with sqlite3.connect(cache.path) as connection:
            payload = connection.execute(
                "SELECT payload FROM music_search_cache WHERE cache_key = ?",
                (cache._key("combined", "same query", 5),),
            ).fetchone()[0]
        assert json.loads(payload) == expected
    finally:
        cache.close()


def test_search_write_failure_keeps_result_available_in_memory(tmp_path, monkeypatch):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    expected = [{"title": "RAM Only", "source": "YouTube"}]

    def fail_connect():
        raise sqlite3.OperationalError("disk unavailable")

    monkeypatch.setattr(cache, "_connect", fail_connect)
    try:
        cache.set_search("combined", "offline query", 5, expected)
        assert cache.get_search("combined", "offline query", 5) == expected
    finally:
        cache.close()


def test_search_cache_drops_non_finite_numeric_metadata(tmp_path):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    try:
        cache.set_search(
            "combined",
            "Artist Song",
            5,
            [
                {
                    "title": "Song",
                    "source": "YouTube",
                    "duration": float("inf"),
                    "ranking_score": float("nan"),
                    "raw_metadata": {
                        "valid": 3,
                        "invalid": float("inf"),
                    },
                }
            ],
        )

        result = cache.get_search("combined", "Artist Song", 5)

        assert result == [
            {
                "title": "Song",
                "source": "YouTube",
                "raw_metadata": {"valid": 3},
            }
        ]
    finally:
        cache.close()


def test_disk_read_cannot_restore_lyrics_deleted_after_its_initial_select(
    tmp_path, monkeypatch
):
    cache = SQLiteMusicCache(tmp_path / "music.sqlite3")
    read_waiting = threading.Event()
    allow_read_to_continue = threading.Event()
    results = []
    errors = []
    cache.set_lyrics_record(
        "race-track",
        {"id": "race-track", "plainLyrics": "Old lyrics"},
    )
    with cache._lock:
        key = cache._key("lrclib_lyrics", "race-track", 1)
        cached = cache._memory.pop(key)
        cache._memory_size -= cached[2]

    original_remember = cache._remember

    def pause_disk_read_remember(cache_key, payload, expires_at, **kwargs):
        if kwargs.get("preserve_existing"):
            read_waiting.set()
            if not allow_read_to_continue.wait(timeout=3):
                raise TimeoutError("test did not release cache reader")
        return original_remember(cache_key, payload, expires_at, **kwargs)

    monkeypatch.setattr(cache, "_remember", pause_disk_read_remember)

    def read_record():
        try:
            results.append(cache.get_lyrics_record("race-track"))
        except Exception as exc:
            errors.append(exc)

    reader = threading.Thread(target=read_record, name="lyrics-reader")
    reader.start()
    assert read_waiting.wait(timeout=1)

    cache.delete_lyrics_record("race-track")
    allow_read_to_continue.set()
    reader.join(timeout=2)

    try:
        assert not reader.is_alive()
        assert errors == []
        assert results == [None]
        assert cache.get_lyrics_record("race-track") is None
        with cache._lock:
            assert key not in cache._memory
    finally:
        allow_read_to_continue.set()
        cache.close()


def test_oversized_disk_write_evicts_previous_memory_value(tmp_path):
    cache = SQLiteMusicCache(
        tmp_path / "music.sqlite3",
        max_memory_bytes=1024,
    )
    old_result = [{"title": "Old result", "source": "YouTube"}]
    new_result = [
        {
            "title": "New result " + ("x" * 2048),
            "source": "YouTube",
        }
    ]

    try:
        cache.set_search("combined", "same query", 5, old_result)
        assert cache.get_search("combined", "same query", 5) == old_result

        cache.set_search("combined", "same query", 5, new_result)

        assert cache.get_search("combined", "same query", 5) == new_result
        key = cache._key("combined", "same query", 5)
        with cache._lock:
            assert key not in cache._memory
    finally:
        cache.close()


def test_maintenance_bounds_artist_and_telegram_file_cache_tables(tmp_path):
    path = tmp_path / "music.sqlite3"
    max_db_bytes = 2 * 1024 * 1024
    cache = SQLiteMusicCache(path, max_db_bytes=max_db_bytes)
    now = 50_000.0

    with sqlite3.connect(path) as connection:
        connection.executemany(
            """
            INSERT INTO music_telegram_file_cache (
                cache_key, provider, track_identity, quality, file_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    f"{index:064x}",
                    "YouTube",
                    f"{index:064x}",
                    "best",
                    "ф" * 4096,
                    now + index,
                )
                for index in range(600)
            ],
        )
        connection.executemany(
            """
            INSERT INTO artist_popular_cache (
                normalized_artist, artist, tracks_json, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            [
                (
                    f"artist-{index}",
                    f"Artist {index}",
                    "т" * 10_000,
                    now + index,
                    now + 86_400,
                )
                for index in range(50)
            ],
        )
        connection.commit()

    try:
        assert cache.maintenance() is True
    finally:
        cache.close()

    with sqlite3.connect(path) as connection:
        popular_bytes = connection.execute(
            """
            SELECT COALESCE(SUM(
                length(CAST(artist AS BLOB))
                + length(CAST(tracks_json AS BLOB)) + 128
            ), 0)
            FROM artist_popular_cache
            """
        ).fetchone()[0]
        telegram_file_bytes = connection.execute(
            """
            SELECT COALESCE(SUM(
                length(CAST(provider AS BLOB))
                + length(CAST(track_identity AS BLOB))
                + length(CAST(quality AS BLOB))
                + length(CAST(file_id AS BLOB)) + 128
            ), 0)
            FROM music_telegram_file_cache
            """
        ).fetchone()[0]

    assert popular_bytes + telegram_file_bytes <= int(max_db_bytes * 0.9)
