"""Media download and shutdown operations for MusicService."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable


logger = logging.getLogger("music.provider")


def download(
    service,
    url: str,
    output_path: str | Path,
    *,
    downloader_class,
    download_slot_wait_timeout: float,
    download_timeout_seconds: float,
    cancel_event: threading.Event | None = None,
    attempt_id: int | None = None,
    on_failure: Callable[[str], None] | None = None,
    title: str | None = None,
    artist: str | None = None,
) -> str | None:
    """Run a bounded provider download using service-owned admission controls."""
    return downloader_class(
        service._download_semaphore,
        service._acquire_provider_slot,
        service._build_ydl_options,
        download_slot_wait_timeout=download_slot_wait_timeout,
        download_timeout_seconds=download_timeout_seconds,
    ).download(
        url,
        output_path,
        cancel_event=cancel_event,
        attempt_id=attempt_id,
        on_failure=on_failure,
        title=title,
        artist=artist,
    )


def maintenance_cache(service) -> bool:
    """Run deferred SQLite music-cache maintenance."""
    cache = getattr(service, "_music_cache", None)
    return True if cache is None else cache.maintenance()


def shutdown(
    service,
    *,
    wait: bool,
    wait_timeout: float = 5.0,
) -> bool:
    """Drain supervised work before stopping executors and closing SQLite."""
    supervisor = getattr(service, "_task_supervisor", None)
    workers_stopped = False
    executors = (
        getattr(service, "_orchestration_executor", None),
        getattr(service, "_provider_io_executor", None),
        getattr(service, "_metadata_executor", None),
    )
    if all(executor is None for executor in executors):
        executors = (
            getattr(service, "_search_executor", None),
            getattr(service, "_candidate_executor", None),
            getattr(service, "_discovery_provider_executor", None),
        )

    if supervisor is not None:
        supervisor.begin_shutdown(wait_timeout if wait else 0.0)
        if wait:
            workers_stopped = supervisor.wait_for_shutdown()
        else:
            workers_stopped = supervisor.pending_count == 0

    # A graceful timeout must not close leaf pools while an orchestration task
    # may still submit nested provider work. Keep both executors and cache alive
    # so the caller can release the blocked operation and retry shutdown.
    if supervisor is not None and wait and not workers_stopped:
        logger.warning(
            "MusicService shutdown incomplete; executor pools and cache remain "
            "open while background operations are still active."
        )
        return False

    seen = set()
    for executor in executors:
        if executor is None or id(executor) in seen:
            continue
        seen.add(id(executor))
        executor.shutdown(
            wait=wait,
            cancel_futures=True,
        )

    if not workers_stopped:
        logger.warning(
            "MusicService shutdown incomplete; cache remains open while "
            "background operations are still active."
        )
        return False

    cache = getattr(service, "_music_cache", None)
    if cache is not None:
        cache.close()
    return True
