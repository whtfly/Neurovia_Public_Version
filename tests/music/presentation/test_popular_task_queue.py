import contextvars
import threading
from dataclasses import dataclass, field

import pytest

from music.infrastructure.task_queue import MusicTaskQueue


@dataclass(slots=True, eq=False)
class Session:
    cancel_event: threading.Event = field(default_factory=threading.Event)


def test_music_queue_preserves_submission_context():
    trace_id = contextvars.ContextVar("popular_trace_id", default=None)
    observed = []
    completed = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=1)
    trace_id.set("trace-test")
    accepted, reason, _position = queue.submit(
        100,
        Session(),
        lambda: (observed.append(trace_id.get()), completed.set()),
        name="context-test",
    )
    assert accepted and reason == "queued"
    assert completed.wait(timeout=1)
    assert queue.shutdown(wait_timeout=1)
    assert observed == ["trace-test"]


def test_music_queue_rejects_duplicate_pending_owner():
    started = threading.Event()
    release = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=2)
    owner_session = Session()
    other_session = Session()
    accepted, _reason, _position = queue.submit(
        101,
        owner_session,
        lambda: (started.set(), release.wait(timeout=2)),
        name="active-owner",
    )
    assert accepted and started.wait(timeout=1)
    accepted, _reason, _position = queue.submit(
        101, other_session, lambda: None, name="pending-owner"
    )
    assert accepted
    accepted, reason, _position = queue.submit(
        101, Session(), lambda: None, name="duplicate-owner"
    )
    assert not accepted and reason == "user_pending"
    release.set()
    assert queue.shutdown(wait_timeout=1)


def test_music_queue_cancels_pending_session_and_runs_cleanup():
    started = threading.Event()
    release = threading.Event()
    cleanup = threading.Event()
    pending_ran = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=2)
    active = Session()
    pending = Session()
    assert queue.submit(
        102,
        active,
        lambda: (started.set(), release.wait(timeout=2)),
        name="active",
    )[0]
    assert started.wait(timeout=1)
    assert queue.submit(
        103,
        pending,
        pending_ran.set,
        name="pending",
        on_finish=cleanup.set,
    )[0]
    pending.cancel_event.set()
    assert queue.cancel_session(pending) == 1
    assert cleanup.wait(timeout=1)
    release.set()
    assert queue.shutdown(wait_timeout=1)
    assert not pending_ran.is_set()


def test_music_queue_shutdown_discards_pending_tasks():
    started = threading.Event()
    release = threading.Event()
    pending_ran = threading.Event()
    queue = MusicTaskQueue(max_workers=1, max_pending=2)
    assert queue.submit(
        104,
        Session(),
        lambda: (started.set(), release.wait(timeout=2)),
        name="active",
    )[0]
    assert started.wait(timeout=1)
    assert queue.submit(105, Session(), pending_ran.set, name="pending")[0]
    queue.begin_shutdown()
    release.set()
    assert queue.wait_for_shutdown(1)
    assert not pending_ran.is_set()


@pytest.mark.parametrize(
    ("workers", "pending"),
    [(0, 1), (1, 0), (True, 1), (1, False), (-1, 1), (1, -1)],
)
def test_music_queue_rejects_invalid_capacity(workers, pending):
    with pytest.raises(ValueError):
        MusicTaskQueue(max_workers=workers, max_pending=pending)


@pytest.mark.parametrize(
    "wait_timeout",
    [True, -1, float("nan"), float("inf"), "1", 10**1000],
)
def test_music_queue_rejects_invalid_shutdown_timeout(wait_timeout):
    queue = MusicTaskQueue(max_workers=1, max_pending=1)

    with pytest.raises(ValueError, match="finite and non-negative"):
        queue.wait_for_shutdown(wait_timeout)
