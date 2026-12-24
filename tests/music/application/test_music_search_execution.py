"""Tests for deadline-aware primary provider execution."""

from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace

from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

from music.application.music_search_execution import ProviderExecution


class _Event:
    def __init__(self, cancelled=False):
        self.cancelled = cancelled

    def is_set(self):
        return self.cancelled


class _Future:
    def __init__(self, done=False):
        self._done = done
        self.cancelled = False

    def done(self):
        return self._done

    def cancel(self):
        self.cancelled = True


class _SequencedExecution(ProviderExecution):
    def __init__(self, responses, cancel_event=None):
        super().__init__(
            SimpleNamespace(),
            10**12,
            cancel_event or _Event(),
            None,
        )
        self.responses = iter(responses)

    def wait_for_providers(self, futures, timeout, *, first_completed=False):
        return next(self.responses)


def test_primary_wait_collects_both_providers_before_returning():
    first = _Future(done=True)
    second = _Future(done=True)
    execution = _SequencedExecution(
        [
            ({first}, {second}),
            ({second}, set()),
        ]
    )

    completed, cancelled = execution.wait_for_primary_providers(
        (first, second),
        10**12,
        0.5,
    )

    assert completed == {first, second}
    assert not cancelled


def test_primary_wait_cancels_unfinished_provider_after_grace_period():
    first = _Future(done=True)
    pending = _Future(done=False)
    execution = _SequencedExecution(
        [
            ({first}, {pending}),
            (set(), {pending}),
            (set(), {pending}),
        ]
    )

    completed, cancelled = execution.wait_for_primary_providers(
        (first, pending),
        10**12,
        0.5,
    )

    assert completed == {first}
    assert not cancelled
    assert pending.cancelled


def test_primary_wait_cancels_pending_provider_on_external_cancellation():
    pending = _Future(done=False)
    event = _Event()
    execution = _SequencedExecution(
        [(set(), {pending})],
        cancel_event=event,
    )
    event.cancelled = True

    completed, cancelled = execution.wait_for_primary_providers(
        (pending,),
        10**12,
        0.5,
    )

    assert not completed
    assert cancelled
    assert pending.cancelled


def test_provider_execution_preserves_supervisor_future_cancellation():
    dependencies = SimpleNamespace(
        provider_outcome=ProviderOutcome.failure,
        provider_status=ProviderStatus,
        coerce_provider_outcome=lambda _provider, outcome: outcome,
    )
    future = Future()
    assert future.cancel()
    execution = ProviderExecution(
        dependencies,
        total_search_deadline=10**12,
        cancel_event=Event(),
        external_cancel_event=None,
    )
    execution.track_provider_future(future)

    outcome = execution.read_provider_future(future, "YouTube")

    assert outcome.status is ProviderStatus.CANCELLED
    assert outcome.error_type == "ProviderFutureCancelled"


def test_provider_execution_uses_per_wave_completion_deadline(monkeypatch):
    import music.application.music_search_execution as module

    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    dependencies = SimpleNamespace(
        provider_outcome=ProviderOutcome.failure,
        provider_status=ProviderStatus,
        coerce_provider_outcome=lambda _provider, outcome: outcome,
    )
    execution = ProviderExecution(
        dependencies,
        total_search_deadline=20.0,
        cancel_event=Event(),
        external_cancel_event=None,
    )

    primary_future = Future()
    execution.track_provider_future(primary_future, deadline=10.0)
    clock[0] = 10.1
    primary_future.set_result(ProviderOutcome.empty("YouTube"))
    primary_outcome = execution.read_provider_future(primary_future, "YouTube")

    retry_future = Future()
    execution.track_provider_future(retry_future)
    clock[0] = 15.0
    retry_future.set_result(ProviderOutcome.empty("SoundCloud"))
    retry_outcome = execution.read_provider_future(retry_future, "SoundCloud")

    assert primary_outcome.status is ProviderStatus.TIMEOUT
    assert primary_outcome.error_type == "ProviderTimeout"
    assert retry_outcome.status is ProviderStatus.EMPTY
