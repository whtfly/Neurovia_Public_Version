import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from music.domain.models.search_deadline import SearchDeadline
from music.infrastructure.cache.single_flight import (
    SingleFlightCancelled,
    SingleFlightGroup,
    SingleFlightTimeout,
)


def test_ten_concurrent_identical_calls_execute_operation_once():
    group = SingleFlightGroup[str, object]()
    entered = threading.Event()
    release = threading.Event()
    calls = 0
    calls_lock = threading.Lock()
    expected = object()

    def operation():
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        assert release.wait(timeout=2)
        return expected

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(group.do, "same", operation) for _ in range(10)]
        assert entered.wait(timeout=2)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with group._lock:
                active = group._inflight.get("same")
                joined = active.waiters if active is not None else 0
            if joined == 10:
                break
            time.sleep(0.005)
        assert joined == 10
        release.set()
        assert all(future.result(timeout=3) is expected for future in futures)

    assert calls == 1


def test_failed_operation_is_not_cached_and_next_call_retries():
    group = SingleFlightGroup[str, int]()
    calls = 0

    def operation():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("provider unavailable")
        return 42

    with pytest.raises(OSError, match="provider unavailable"):
        group.do("key", operation)

    assert group.do("key", operation) == 42
    assert calls == 2


def test_follower_cancellation_does_not_cancel_shared_operation():
    group = SingleFlightGroup[str, str]()
    entered = threading.Event()
    release = threading.Event()
    cancel_follower = threading.Event()

    def operation():
        entered.set()
        assert release.wait(timeout=2)
        return "shared result"

    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(group.do, "key", operation)
        assert entered.wait(timeout=2)
        follower = executor.submit(
            group.do,
            "key",
            lambda: "must not run",
            cancel_event=cancel_follower,
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with group._lock:
                call = group._inflight.get("key")
                joined = call.waiters if call is not None else 0
            if joined == 2:
                break
            time.sleep(0.005)
        assert joined == 2
        cancel_follower.set()
        with pytest.raises(SingleFlightCancelled):
            follower.result(timeout=1)
        release.set()
        assert leader.result(timeout=2) == "shared result"


def test_follower_deadline_does_not_cancel_leader():
    group = SingleFlightGroup[str, str]()
    entered = threading.Event()
    release = threading.Event()

    def operation():
        entered.set()
        assert release.wait(timeout=2)
        return "done"

    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(group.do, "key", operation)
        assert entered.wait(timeout=2)
        with pytest.raises(SingleFlightTimeout):
            group.do(
                "key",
                lambda: "must not run",
                deadline=SearchDeadline.after(0.03),
            )
        release.set()
        assert leader.result(timeout=2) == "done"


def test_different_keys_do_not_coalesce():
    group = SingleFlightGroup[str, str]()
    assert group.do("first", lambda: "one") == "one"
    assert group.do("second", lambda: "two") == "two"


def test_cancelled_leader_does_not_cancel_shared_operation_for_follower():
    group = SingleFlightGroup[str, str]()
    entered = threading.Event()
    release = threading.Event()
    cancel_leader = threading.Event()

    def operation():
        entered.set()
        assert release.wait(timeout=2)
        return "shared result"

    with ThreadPoolExecutor(max_workers=2) as executor:
        leader = executor.submit(
            group.do,
            "key",
            operation,
            cancel_event=cancel_leader,
        )
        assert entered.wait(timeout=2)
        follower = executor.submit(
            group.do,
            "key",
            lambda: "must not run",
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with group._lock:
                call = group._inflight.get("key")
                joined = call.waiters if call is not None else 0
            if joined == 2:
                break
            time.sleep(0.005)
        assert joined == 2
        cancel_leader.set()
        release.set()
        with pytest.raises(SingleFlightCancelled):
            leader.result(timeout=2)
        assert follower.result(timeout=2) == "shared result"


def test_leader_deadline_rejects_result_completed_after_deadline():
    group = SingleFlightGroup[str, str]()

    def operation():
        time.sleep(0.04)
        return "late result"

    with pytest.raises(SingleFlightTimeout):
        group.do(
            "key",
            operation,
            deadline=SearchDeadline.after(0.01),
        )


def test_leader_deadline_rejects_late_operation_error_as_timeout():
    group = SingleFlightGroup[str, str]()

    def operation():
        time.sleep(0.04)
        raise OSError("late provider error")

    with pytest.raises(SingleFlightTimeout):
        group.do(
            "key",
            operation,
            deadline=SearchDeadline.after(0.01),
        )


@pytest.mark.parametrize(
    "poll_interval",
    [True, 0, -1, float("nan"), float("inf"), "0.1", 10**1000, 1e100],
)
def test_single_flight_rejects_invalid_poll_interval(poll_interval):
    with pytest.raises(ValueError, match="finite and positive"):
        SingleFlightGroup(poll_interval=poll_interval)
