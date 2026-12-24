import config
import pytest

import threading

from music.bootstrap.runtime import MusicService


def test_four_orchestrators_can_wait_for_provider_and_metadata_work():
    service = MusicService()
    start = threading.Barrier(4)

    def orchestrate():
        start.wait(timeout=2)
        provider_futures = [
            service._submit_with_context(
                service._provider_io_executor,
                lambda: "provider",
            )
            for _ in range(2)
        ]
        metadata_future = service._submit_with_context(
            service._metadata_executor,
            lambda: "metadata",
        )
        return (
            [future.result(timeout=2) for future in provider_futures],
            metadata_future.result(timeout=2),
        )

    try:
        orchestration_futures = [
            service._submit_with_context(
                service._orchestration_executor,
                orchestrate,
            )
            for _ in range(4)
        ]
        results = [future.result(timeout=5) for future in orchestration_futures]
    finally:
        service.shutdown()

    assert results == [(["provider", "provider"], "metadata")] * 4


@pytest.fixture(autouse=True)
def disable_persistent_music_cache(monkeypatch):
    monkeypatch.setattr(config, "MUSIC_CACHE_ENABLED", False, raising=False)
