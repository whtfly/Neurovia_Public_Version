from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace

import pytest

from services.subscription_service import SubscriptionService


@pytest.fixture(autouse=True)
def stop_subscription_workers(monkeypatch):
    created = []
    original_init = SubscriptionService.__init__

    def tracked_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        created.append(self)

    monkeypatch.setattr(SubscriptionService, "__init__", tracked_init)
    yield
    for service in created:
        assert service.shutdown(wait_timeout=1.0)


class FakeBot:
    def __init__(self, members=None, error=None):
        self.members = list(members or [])
        self.error = error
        self.calls = []
        self.messages = []

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))

    def get_chat_member(self, chat_id, user_id):
        self.calls.append((chat_id, user_id))
        if self.error is not None:
            raise self.error
        return self.members.pop(0)


def test_subscription_statuses_and_restricted_membership():
    bot = FakeBot(
        [
            SimpleNamespace(status="creator"),
            SimpleNamespace(status="administrator"),
            SimpleNamespace(status="member"),
            SimpleNamespace(status="restricted", is_member=True),
            SimpleNamespace(status="restricted", is_member=False),
            SimpleNamespace(status="left"),
            SimpleNamespace(status="kicked"),
        ]
    )
    service = SubscriptionService(
        bot.get_chat_member, channel_id=-100123, channel_url="https://t.me/example"
    )

    assert [service.check(user_id, force=True) for user_id in range(1, 8)] == [
        "subscribed",
        "subscribed",
        "subscribed",
        "subscribed",
        "not_subscribed",
        "not_subscribed",
        "not_subscribed",
    ]
    assert bot.calls == [(-100123, user_id) for user_id in range(1, 8)]


def test_subscription_result_is_cached_and_force_check_refreshes():
    bot = FakeBot(
        [
            SimpleNamespace(status="left"),
            SimpleNamespace(status="member"),
        ]
    )
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )

    assert service.check(123) == "not_subscribed"
    assert service.check(123) == "not_subscribed"
    assert len(bot.calls) == 1
    assert bot.calls[0] == (-100123, 123)

    assert service.check(123, force=True) == "subscribed"
    assert len(bot.calls) == 2


def test_api_failure_is_unavailable_is_not_cached_and_logs_context(caplog):
    import logging

    bot = FakeBot(error=TimeoutError("Telegram API timeout"))
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )

    with caplog.at_level(logging.WARNING, logger="neurovia.subscription"):
        assert service.check(123) == "unavailable"
        assert service.check(123) == "unavailable"
        assert service.check(123, force=True) == "unavailable"

    assert len(bot.calls) == 2
    error_records = [
        record
        for record in caplog.records
        if "subscription.check_unavailable" in record.message
    ]
    assert len(error_records) == 2
    assert all("channel_id=-100123" in record.message for record in error_records)
    assert all("user_id=123" in record.message for record in error_records)
    assert all("error_type=TimeoutError" in record.message for record in error_records)
    assert all(record.exc_info is not None for record in error_records)


def test_empty_channel_id_disables_subscription_gate():
    bot = FakeBot()
    service = SubscriptionService(bot.get_chat_member, channel_id="", channel_url="")

    assert service.enabled is False
    assert service.check(123) == "subscribed"
    assert bot.calls == []


def test_concurrent_checks_for_same_user_share_one_provider_request():
    from threading import Event

    entered = Event()
    release = Event()
    calls = []

    def checker(chat_id, user_id):
        calls.append((chat_id, user_id))
        entered.set()
        assert release.wait(timeout=2)
        return SimpleNamespace(status="member")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.check, 123, force=True)
        assert entered.wait(timeout=1)
        second = executor.submit(service.check, 123, force=True)
        assert second.result(timeout=1) == "checking"
        release.set()
        assert first.result(timeout=2) == "subscribed"

    assert calls == [(-100123, 123)]


def test_global_subscription_check_capacity_is_bounded():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import time

    entered = Event()
    both_entered = Event()
    release = Event()
    calls = []
    active = 0
    active_lock = __import__("threading").Lock()
    max_active = 0

    def checker(chat_id, user_id):
        nonlocal active, max_active
        with active_lock:
            active += 1
            max_active = max(max_active, active)
            calls.append((chat_id, user_id))
            entered.set()
            if active >= 2:
                both_entered.set()
        assert release.wait(timeout=2)
        with active_lock:
            active -= 1
        return SimpleNamespace(status="member")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
        max_concurrent_checks=2,
    )
    with ThreadPoolExecutor(max_workers=6) as executor:
        futures = [
            executor.submit(service.check, user_id, force=True)
            for user_id in range(100, 106)
        ]
        assert entered.wait(timeout=1)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if sum(future.done() for future in futures) >= 4:
                break
            time.sleep(0.01)
        assert sum(future.done() for future in futures) >= 4
        # Wait for both admitted workers before releasing either one; otherwise
        # the executor may start the second worker only after the first exits,
        # making the concurrency assertion scheduler-dependent.
        assert both_entered.wait(timeout=1)
        release.set()
        results = [future.result(timeout=2) for future in futures]

    assert results.count("unavailable") == 4
    assert max_active == 2
    assert len(calls) == 2


def test_timed_out_check_is_not_replaced_until_its_worker_finishes():
    started = threading.Event()
    release = threading.Event()
    calls = []

    def checker(_channel_id, _user_id):
        calls.append(1)
        started.set()
        release.wait(timeout=1.0)
        return SimpleNamespace(status="member")

    service = SubscriptionService(
        checker,
        channel_id="@channel",
        check_timeout=0.02,
    )

    assert service.check(321) == "unavailable"
    assert started.wait(timeout=1.0)
    assert service.check(321, force=True) == "unavailable"
    assert len(calls) == 1

    release.set()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        with service._lock:
            if 321 not in service._inflight:
                break
        time.sleep(0.01)

    assert service.check(321, force=True) == "subscribed"
    assert len(calls) == 2


def test_unavailable_retry_backoff_is_bypassed_only_by_force_check():
    bot = FakeBot(error=TimeoutError("temporary"))
    service = SubscriptionService(
        bot.get_chat_member,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )

    assert service.check(321) == "unavailable"
    assert service.check(321) == "unavailable"
    assert len(bot.calls) == 1

    assert service.check(321, force=True) == "unavailable"
    assert len(bot.calls) == 2


def test_inflight_forced_refresh_takes_precedence_over_cached_membership():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered = Event()
    release = Event()
    calls = []

    def checker(_chat_id, _user_id):
        calls.append(True)
        if len(calls) == 1:
            return SimpleNamespace(status="member")
        entered.set()
        assert release.wait(timeout=2)
        return SimpleNamespace(status="left")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
    )
    assert service.check(123) == "subscribed"

    with ThreadPoolExecutor(max_workers=1) as executor:
        refresh = executor.submit(service.check, 123, force=True)
        assert entered.wait(timeout=1)
        assert service.check(123) == "checking"
        release.set()
        assert refresh.result(timeout=2) == "not_subscribed"

    assert calls == [True, True]



def test_shutdown_tracks_future_submitted_concurrently_with_shutdown(monkeypatch):
    from threading import Event, Thread

    checker_started = Event()
    release_checker = Event()
    submit_return = Event()
    future_submitted = Event()
    shutdown_finished = Event()
    shutdown_result = []

    def checker(_chat_id, _user_id):
        checker_started.set()
        assert release_checker.wait(timeout=2)
        return SimpleNamespace(status="member")

    service = SubscriptionService(
        checker,
        channel_id=-100123,
        channel_url="https://t.me/example",
        check_timeout=0.05,
    )
    original_submit = service._executor.submit

    def delayed_submit(*args, **kwargs):
        future = original_submit(*args, **kwargs)
        future_submitted.set()
        assert submit_return.wait(timeout=2)
        return future

    monkeypatch.setattr(service._executor, "submit", delayed_submit)
    check_thread = Thread(target=service.check, args=(456,), daemon=True)
    shutdown_thread = Thread(
        target=lambda: (
            shutdown_result.append(service.shutdown(wait_timeout=0.05)),
            shutdown_finished.set(),
        ),
        daemon=True,
    )

    try:
        check_thread.start()
        assert future_submitted.wait(timeout=1)
        shutdown_thread.start()
        assert not shutdown_finished.wait(timeout=0.05)
        submit_return.set()
        assert checker_started.wait(timeout=1)
        assert shutdown_finished.wait(timeout=1)
        assert shutdown_result == [False]
        release_checker.set()
        check_thread.join(timeout=1)
        assert not check_thread.is_alive()
    finally:
        submit_return.set()
        release_checker.set()
        check_thread.join(timeout=1)
        shutdown_thread.join(timeout=1)


@pytest.mark.parametrize(
    "value",
    [True, 0, -1, float("nan"), float("inf"), "1", 10**1000],
)
def test_subscription_service_rejects_invalid_ttl(value):
    with pytest.raises(ValueError, match="ttl_seconds"):
        SubscriptionService(lambda *_args, **_kwargs: True, ttl_seconds=value)


@pytest.mark.parametrize(
    "value",
    [True, 0, -1, float("nan"), float("inf"), "1", 10**1000, 1e100],
)
def test_subscription_service_rejects_invalid_check_timeout(value):
    with pytest.raises(ValueError, match="check_timeout"):
        SubscriptionService(lambda *_args, **_kwargs: True, check_timeout=value)


@pytest.mark.parametrize(
    "value",
    [True, -1, float("nan"), float("inf"), "1", 10**1000, 1e100],
)
def test_subscription_service_rejects_invalid_shutdown_timeout(value):
    service = SubscriptionService(lambda *_args, **_kwargs: True)

    with pytest.raises(ValueError, match="wait_timeout"):
        service.shutdown(wait_timeout=value)


def test_shutdown_tolerates_cancelled_executor_futures():
    from concurrent.futures import Future

    service = SubscriptionService(lambda *_args, **_kwargs: True)
    cancelled = Future()
    assert cancelled.cancel()
    with service._lock:
        service._futures.add(cancelled)

    assert service.shutdown(wait_timeout=0.1) is True


def test_timed_out_subscription_retry_cache_remains_bounded(monkeypatch):
    import services.subscription_service as subscription_module

    monkeypatch.setattr(subscription_module, "_MAX_RETRY_ENTRIES", 1)
    release = threading.Event()
    service = SubscriptionService(
        lambda *_args, **_kwargs: (release.wait(timeout=1), True)[1],
        check_timeout=0.01,
        max_concurrent_checks=2,
    )

    try:
        assert service.check(1001, force=True) == "unavailable"
        assert service.check(1002, force=True) == "unavailable"
        with service._lock:
            assert len(service._retry_after) <= 1
    finally:
        release.set()
        service.shutdown(wait_timeout=1.0)
