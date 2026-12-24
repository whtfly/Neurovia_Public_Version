"""Shared test isolation for filesystem-backed runtime state."""

import pytest

import config
from services import groq_usage, runtime_metrics


@pytest.fixture(autouse=True)
def isolate_runtime_paths(monkeypatch, tmp_path_factory):
    """Redirect every default runtime data path away from the project tree."""
    root = tmp_path_factory.mktemp("neurovia-runtime")
    paths = {
        "DATABASE_PATH": root / "neurovia.sqlite3",
        "MUSIC_CACHE_DB_PATH": root / "music_cache.sqlite3",
        "LOG_DIR": root / "logs",
        "TEMP_DIR": root / "temp",
    }
    for name, path in paths.items():
        monkeypatch.setattr(config, name, path)

    # Only directory-valued settings are created as directories. SQLite files
    # must remain absent until sqlite3.connect() creates them.
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    config.TEMP_DIR.mkdir(parents=True, exist_ok=True)

    with runtime_metrics._instance_lock:
        runtime_metrics._instance = None
    monkeypatch.setattr(groq_usage, "_quota_manager", None)
    try:
        yield
    finally:
        with runtime_metrics._instance_lock:
            runtime_metrics._instance = None


SMOKE_TEST_MODULES = frozenset(
    {
        "tests/music/application/test_audio_discovery.py",
        "tests/music/domain/test_provider_outcome.py",
        "tests/music/presentation/test_music_audio_search.py",
        "tests/music/presentation/test_music_session_manager.py",
        "tests/music/presentation/test_music_download_workflow.py",
        "tests/music/test_legacy_module_aliases.py",
        "tests/music/test_music_architecture_boundaries.py",
        "tests/architecture/test_architecture_boundaries.py",
    }
)


def pytest_collection_modifyitems(items):
    """Mark a small critical-path subset for fast local regression checks."""
    for item in items:
        module_path = item.nodeid.split("::", maxsplit=1)[0]
        if module_path in SMOKE_TEST_MODULES:
            item.add_marker(pytest.mark.smoke)
