from types import SimpleNamespace

import pytest

from music.infrastructure.cache import sqlite_music_cache


class _FailingInitializationConnection:
    def __init__(self):
        self.in_transaction = False
        self.rolled_back = False
        self.closed = False

    def execute(self, statement):
        normalized = " ".join(statement.split()).upper()
        if normalized == "PRAGMA PAGE_SIZE":
            return SimpleNamespace(fetchone=lambda: (4096,))
        if normalized == "BEGIN IMMEDIATE":
            self.in_transaction = True
            return SimpleNamespace()
        if normalized == "PRAGMA USER_VERSION":
            return SimpleNamespace(fetchone=lambda: (0,))
        if normalized.startswith("CREATE TABLE"):
            raise RuntimeError("simulated migration failure")
        return SimpleNamespace(fetchall=lambda: [])

    def rollback(self):
        self.rolled_back = True
        self.in_transaction = False

    def close(self):
        self.closed = True


def test_initialize_rolls_back_failed_schema_migration(monkeypatch, tmp_path):
    connection = _FailingInitializationConnection()
    monkeypatch.setattr(
        sqlite_music_cache,
        "connect_database",
        lambda *_args, **_kwargs: connection,
    )
    cache = sqlite_music_cache.SQLiteMusicCache.__new__(
        sqlite_music_cache.SQLiteMusicCache
    )
    cache.path = tmp_path / "music.sqlite3"
    cache.max_db_bytes = 1024 * 1024

    with pytest.raises(RuntimeError, match="simulated migration failure"):
        cache._initialize()

    assert connection.rolled_back
    assert connection.closed
