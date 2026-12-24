import threading

import pytest
from concurrent.futures import Future, ThreadPoolExecutor, wait as real_wait

from core.task_supervisor import TaskSupervisor


def test_supervisor_cancels_queued_futures_and_waits_for_running_work():
    started = threading.Event()
    release = threading.Event()
    supervisor = TaskSupervisor()
    executor = ThreadPoolExecutor(max_workers=1)

    def blocking_task():
        started.set()
        release.wait(timeout=2)

    running = supervisor.track(executor.submit(blocking_task))
    assert started.wait(timeout=1)
    queued = supervisor.track(executor.submit(lambda: "must not run"))

    supervisor.begin_shutdown(timeout=1)

    assert queued.cancelled()
    assert not running.done()
    release.set()

    assert supervisor.wait_for_shutdown()
    assert supervisor.pending_count == 0
    executor.shutdown(wait=True)


def test_supervisor_reports_running_work_after_shared_deadline():
    started = threading.Event()
    release = threading.Event()
    supervisor = TaskSupervisor()
    executor = ThreadPoolExecutor(max_workers=1)

    def blocking_task():
        started.set()
        release.wait(timeout=2)

    future = supervisor.track(executor.submit(blocking_task))
    assert started.wait(timeout=1)

    assert not supervisor.shutdown(timeout=0.01)
    assert supervisor.pending_count == 1

    release.set()
    future.result(timeout=1)
    assert supervisor.pending_count == 0
    executor.shutdown(wait=True)


def test_supervisor_is_idempotent_and_cancels_late_submissions():
    supervisor = TaskSupervisor()
    supervisor.begin_shutdown(timeout=1)
    supervisor.begin_shutdown(timeout=10)

    future = supervisor.track(Future())
    assert future.cancelled()
    assert supervisor.wait_for_shutdown()


def test_supervisor_does_not_submit_work_after_shutdown():
    supervisor = TaskSupervisor()
    executor = ThreadPoolExecutor(max_workers=1)
    ran = threading.Event()
    supervisor.begin_shutdown(timeout=1)

    future = supervisor.submit(executor, ran.set)

    assert future.cancelled()
    assert not ran.is_set()
    assert supervisor.wait_for_shutdown()
    executor.shutdown(wait=True)


def test_supervisor_wait_resnapshots_futures_tracked_during_shutdown(monkeypatch):
    import core.task_supervisor as module

    first = Future()
    second = Future()
    assert first.set_running_or_notify_cancel()
    assert second.set_running_or_notify_cancel()

    supervisor = TaskSupervisor()
    supervisor.track(first)
    supervisor.begin_shutdown(timeout=1)

    first_wait_started = threading.Event()
    release_first_wait = threading.Event()
    second_wait_started = threading.Event()
    calls = 0

    def controlled_wait(futures, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            assert set(futures) == {first}
            first_wait_started.set()
            assert release_first_wait.wait(timeout=1)
        else:
            assert set(futures) == {second}
            second_wait_started.set()
        return real_wait(futures, timeout=timeout)

    monkeypatch.setattr(module, "wait", controlled_wait)
    results = []
    waiter = threading.Thread(
        target=lambda: results.append(supervisor.wait_for_shutdown()),
        daemon=True,
    )
    waiter.start()
    assert first_wait_started.wait(timeout=1)

    # This Future is already running, so track() cannot cancel it. The waiter
    # must include it in a fresh snapshot after the first Future completes.
    supervisor.track(second)
    first.set_result(None)
    release_first_wait.set()

    assert second_wait_started.wait(timeout=1)
    assert waiter.is_alive()
    second.set_result(None)
    waiter.join(timeout=1)

    assert results == [True]
    assert supervisor.pending_count == 0


@pytest.mark.parametrize(
    "timeout",
    [True, -1, float("nan"), float("inf"), "1", 10**1000, 1e100],
)
def test_supervisor_rejects_invalid_shutdown_timeout(timeout):
    supervisor = TaskSupervisor()

    with pytest.raises(ValueError, match="finite and non-negative"):
        supervisor.begin_shutdown(timeout)

    assert supervisor.pending_count == 0
