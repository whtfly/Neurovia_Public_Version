import threading

import pytest

from core.maintenance import PeriodicMaintenanceWorker


def test_periodic_maintenance_worker_runs_callback_until_stopped():
    calls = threading.Event()
    worker = PeriodicMaintenanceWorker(
        calls.set,
        interval_seconds=0.01,
        name="test-maintenance",
    )

    assert worker.start() is True
    assert calls.wait(1.0)
    assert worker.stop(timeout=1.0) is True


def test_periodic_maintenance_worker_start_is_idempotent():
    calls = threading.Event()
    worker = PeriodicMaintenanceWorker(
        lambda: calls.set(),
        interval_seconds=0.01,
    )

    assert worker.start() is True
    assert worker.start() is False
    assert calls.wait(1.0)
    assert worker.stop(timeout=1.0) is True


def test_periodic_maintenance_worker_reports_blocked_callback_on_stop():
    entered = threading.Event()
    release = threading.Event()
    worker = PeriodicMaintenanceWorker(
        lambda: (entered.set(), release.wait(1.0)),
        interval_seconds=0.01,
    )

    assert worker.start() is True
    assert entered.wait(1.0)
    assert worker.stop(timeout=0.01) is False
    release.set()
    assert worker.stop(timeout=1.0) is True


@pytest.mark.parametrize(
    "interval",
    [0, -1, -0.1, float("nan"), float("inf"), True, 10**1000, 1e100],
)
def test_periodic_maintenance_worker_rejects_invalid_interval(interval):
    with pytest.raises(ValueError, match="interval_seconds"):
        PeriodicMaintenanceWorker(lambda: None, interval_seconds=interval)


def test_periodic_maintenance_worker_continues_after_callback_exception(caplog):
    calls = []
    completed = threading.Event()

    def callback():
        calls.append(None)
        if len(calls) == 1:
            raise RuntimeError("transient failure")
        completed.set()

    worker = PeriodicMaintenanceWorker(callback, interval_seconds=0.01)

    assert worker.start() is True
    assert completed.wait(1.0)
    assert worker.stop(timeout=1.0) is True
    assert "maintenance.worker_failed" in caplog.text


@pytest.mark.parametrize(
    "timeout",
    [True, -1, float("nan"), float("inf"), "1", 10**1000, 1e100],
)
def test_periodic_maintenance_worker_rejects_invalid_stop_timeout(timeout):
    worker = PeriodicMaintenanceWorker(lambda: None)

    with pytest.raises(ValueError, match="finite non-negative number"):
        worker.stop(timeout=timeout)


def test_periodic_maintenance_cannot_restart_until_stop_finishes():
    worker = PeriodicMaintenanceWorker(lambda: None, interval_seconds=60)
    assert worker.start() is True
    thread = worker._thread
    assert thread is not None

    original_join = thread.join
    join_returned = threading.Event()
    release_stop = threading.Event()

    def delayed_join(timeout=None):
        original_join(timeout)
        join_returned.set()
        assert release_stop.wait(1)

    thread.join = delayed_join
    stop_result = []
    stopper = threading.Thread(
        target=lambda: stop_result.append(worker.stop(timeout=1)),
        daemon=True,
    )
    stopper.start()
    try:
        assert join_returned.wait(1)
        assert worker.start() is False
    finally:
        release_stop.set()
        stopper.join(1)

    assert stop_result == [True]
    assert worker.start() is True
    assert worker.stop(timeout=1) is True
