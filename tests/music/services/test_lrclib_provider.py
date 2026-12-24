import logging
import threading
from types import SimpleNamespace

import pytest
import requests

from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.infrastructure.providers.lrclib import (
    request_lrclib_outcome,
    search_lrclib_outcome,
)


def _request(**overrides):
    state = {"next": 0.0, "retry": 0.0}
    values = {
        "url": "https://lrclib.net/api/search",
        "params": {"track_name": "Nightcall"},
        "cancel_event": None,
        "semaphore": threading.BoundedSemaphore(1),
        "rate_lock": threading.Lock(),
        "get_next_request_at": lambda: state["next"],
        "set_next_request_at": lambda value: state.__setitem__("next", value),
        "get_retry_at": lambda: state["retry"],
        "set_retry_at": lambda value: state.__setitem__("retry", value),
        "http_get": lambda *_args, **_kwargs: SimpleNamespace(
            status_code=200, raise_for_status=lambda: None
        ),
        "request_exception": requests.RequestException,
        "parse_http_date": lambda value: None,
        "monotonic": lambda: 10.0,
        "sleep": lambda _seconds: None,
        "wall_time": lambda: 10.0,
        "logger": logging.getLogger("test.lrclib"),
    }
    values.update(overrides)
    return request_lrclib_outcome(**values)


def test_lrclib_transport_reports_success_and_legacy_response_contract():
    response = SimpleNamespace(status_code=200, raise_for_status=lambda: None)
    outcome = _request(http_get=lambda *_args, **_kwargs: response)

    assert outcome.status is ProviderStatus.OK
    assert outcome.items == (response,)



def test_lrclib_transport_distinguishes_cancellation_and_timeout():
    cancelled = threading.Event()
    cancelled.set()
    outcome = _request(cancel_event=cancelled)
    assert outcome.status is ProviderStatus.CANCELLED

    timeout = _request(
        http_get=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            requests.Timeout("provider timeout")
        )
    )
    assert timeout.status is ProviderStatus.TIMEOUT
    assert timeout.error_type == "Timeout"
    assert timeout.retryable

    connection_error = _request(
        http_get=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            requests.ConnectionError("provider connection failed")
        )
    )
    assert connection_error.status is ProviderStatus.ERROR
    assert connection_error.error_type == "ConnectionError"
    assert connection_error.retryable


def test_lrclib_transport_marks_rate_limit_and_respects_cooldown():
    response = SimpleNamespace(
        status_code=429,
        headers={"Retry-After": "5"},
        raise_for_status=lambda: None,
    )
    state = {"retry": 0.0, "calls": 0}

    def set_retry(value):
        state["retry"] = value

    outcome = _request(
        http_get=lambda *_args, **_kwargs: response,
        get_retry_at=lambda: state["retry"],
        set_retry_at=set_retry,
    )
    assert outcome.status is ProviderStatus.RATE_LIMITED
    assert outcome.error_type == "RateLimited"
    assert outcome.retryable
    assert state["retry"] > 10.0

    def unexpected_request(*_args, **_kwargs):
        state["calls"] += 1
        raise AssertionError("cooldown must prevent another HTTP request")

    deferred = _request(
        get_retry_at=lambda: 20.0,
        http_get=unexpected_request,
    )
    assert deferred.status is ProviderStatus.RATE_LIMITED
    assert deferred.error_type == "RateLimitCooldown"
    assert state["calls"] == 0


def test_lrclib_search_outcome_distinguishes_empty_from_transport_failure():
    response = SimpleNamespace(json=lambda: [])
    empty = search_lrclib_outcome(
        {"track_name": "missing"},
        request=lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB", ProviderStatus.OK, items=(response,)
        ),
        logger=logging.getLogger("test.lrclib"),
    )
    assert empty.status is ProviderStatus.EMPTY
    assert empty.items == ()

    failed = search_lrclib_outcome(
        {"track_name": "missing"},
        request=lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB",
            ProviderStatus.TIMEOUT,
            error_type="Timeout",
            retryable=True,
        ),
        logger=logging.getLogger("test.lrclib"),
    )
    assert failed.status is ProviderStatus.TIMEOUT
    assert failed.error_type == "Timeout"


def test_lrclib_search_outcome_rejects_malformed_payloads():
    invalid_json = search_lrclib_outcome(
        {},
        request=lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB",
            ProviderStatus.OK,
            items=(SimpleNamespace(json=lambda: (_ for _ in ()).throw(ValueError())),),
        ),
        logger=logging.getLogger("test.lrclib"),
    )
    assert invalid_json.status is ProviderStatus.ERROR
    assert invalid_json.error_type == "MalformedJSON"

    invalid_shape = search_lrclib_outcome(
        {},
        request=lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB",
            ProviderStatus.OK,
            items=(SimpleNamespace(json=lambda: {"unexpected": "object"}),),
        ),
        logger=logging.getLogger("test.lrclib"),
    )
    assert invalid_shape.status is ProviderStatus.ERROR
    assert invalid_shape.error_type == "InvalidSearchPayload"


def test_lrclib_search_keeps_valid_partial_records_and_legacy_list_contract():
    response = SimpleNamespace(
        json=lambda: [
            {"id": 1, "trackName": "Nightcall"},
            None,
            {"id": 2, "trackName": "Nightcall (Live)"},
        ]
    )
    outcome = search_lrclib_outcome(
        {},
        request=lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB", ProviderStatus.OK, items=(response,)
        ),
        logger=logging.getLogger("test.lrclib"),
    )
    assert outcome.status is ProviderStatus.PARTIAL
    assert outcome.error_type == "MalformedSearchRecords"
    assert [item["id"] for item in outcome.items] == [1, 2]



def test_lyrics_service_exposes_search_outcome_without_changing_list_api(monkeypatch):
    from music.bootstrap.lyrics_service import LyricsService

    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_lrclib_request_outcome",
        lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB",
            ProviderStatus.ERROR,
            error_type="Timeout",
            retryable=True,
        ),
    )

    outcome = service._lrclib_search_outcome({"track_name": "Nightcall"})
    assert outcome.status is ProviderStatus.TIMEOUT
    assert outcome.error_type == "Timeout"


def test_candidate_lookup_does_not_retry_lrclib_or_negative_cache_provider_failure(
    monkeypatch,
):
    import music.bootstrap.lyrics_service as lyrics_module
    from music.bootstrap.lyrics_service import LyricsService

    class Cache:
        def __init__(self):
            self.writes = []

        def set_lyrics_record(self, identity, record):
            self.writes.append((identity, record))

    cache = Cache()
    service = LyricsService(cache=cache)
    calls = []

    def failed_search(_params, **_kwargs):
        calls.append(True)
        return ProviderOutcome(
            "LRCLIB",
            ProviderStatus.ERROR,
            error_type="Timeout",
            retryable=True,
        )

    monkeypatch.setattr(service, "_lrclib_search_outcome", failed_search)
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", None)

    assert service.find_lyrics_candidates("Artist - Track") == []
    assert calls == [True]
    assert cache.writes == []


def test_record_lookup_stops_lrclib_candidate_queries_after_transport_failure(
    monkeypatch,
):
    import music.bootstrap.lyrics_service as lyrics_module
    from music.bootstrap.lyrics_service import LyricsService

    service = LyricsService()
    monkeypatch.setattr(lyrics_module.config, "GENIUS_TOKEN", "test-token")
    monkeypatch.setattr(
        service,
        "_parse_song_query",
        lambda *_args, **_kwargs: {
            "track_name": "Track",
            "artist_name": "Artist",
            "lyric_fragment": "remembered lyric phrase",
        },
    )
    monkeypatch.setattr(
        service,
        "search",
        lambda *_args, **_kwargs: {
            "candidates": [{"artist": "Artist", "title": "Track", "url": ""}]
        },
    )
    calls = []

    def failed_search(params, **_kwargs):
        calls.append(params)
        return ProviderOutcome(
            "LRCLIB",
            ProviderStatus.TIMEOUT,
            error_type="Timeout",
            retryable=True,
        )

    monkeypatch.setattr(service, "_lrclib_search_outcome", failed_search)

    assert service.find_lyrics_record("Artist - Track") is None
    assert calls == [{"track_name": "Track", "artist_name": "Artist"}]


def test_lyrics_service_uses_typed_request_outcome_for_search(monkeypatch):
    from music.bootstrap.lyrics_service import LyricsService

    service = LyricsService()
    monkeypatch.setattr(
        service,
        "_lrclib_request_outcome",
        lambda *_args, **_kwargs: ProviderOutcome.from_items(
            "LRCLIB", [{"id": 9, "trackName": "Track"}]
        ),
    )

    assert service._lrclib_search({"track_name": "Track"}) == [
        {"id": 9, "trackName": "Track"}
    ]


def test_lrclib_http_404_is_empty():
    response = SimpleNamespace(status_code=404)

    def raise_not_found():
        raise requests.HTTPError("not found", response=SimpleNamespace(status_code=404))

    response.raise_for_status = raise_not_found
    outcome = _request(http_get=lambda *_args, **_kwargs: response)

    assert outcome.status is ProviderStatus.EMPTY
    assert outcome.error_type == "HTTP404"


def test_lrclib_search_outcome_handles_response_without_json_decoder():
    outcome = search_lrclib_outcome(
        {},
        request=lambda *_args, **_kwargs: ProviderOutcome(
            "LRCLIB", ProviderStatus.OK, items=(object(),)
        ),
        logger=logging.getLogger("test.lrclib"),
    )

    assert outcome.status is ProviderStatus.ERROR
    assert outcome.error_type == "MissingJSONDecoder"


def test_lrclib_transport_classifies_semaphore_wait_deadline():
    class BusySemaphore:
        def acquire(self, *, timeout):
            return False

    clock = iter((0.0, 0.0, 4.0))
    outcome = _request(
        semaphore=BusySemaphore(),
        monotonic=lambda: next(clock),
    )

    assert outcome.status is ProviderStatus.TIMEOUT
    assert outcome.error_type == "ConcurrencyWaitTimeout"
    assert outcome.retryable


def test_lrclib_transport_clamps_http_timeout_to_remaining_deadline():
    from music.domain.models.search_deadline import SearchDeadline

    captured = {}

    def http_get(*_args, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None)

    outcome = _request(
        http_get=http_get,
        deadline=SearchDeadline(10.5),
    )

    assert outcome.status is ProviderStatus.OK
    assert captured["timeout"] == (0.125, 0.375)
    assert sum(captured["timeout"]) <= 0.5


def test_lrclib_transport_does_not_reserve_rate_slot_beyond_deadline():
    from music.domain.models.search_deadline import SearchDeadline

    state = {"next": 20.0, "updates": []}
    outcome = _request(
        deadline=SearchDeadline(11.0),
        get_next_request_at=lambda: state["next"],
        set_next_request_at=lambda value: state["updates"].append(value),
        monotonic=lambda: 10.0,
        http_get=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("HTTP request must not start after deadline")
        ),
    )

    assert outcome.status is ProviderStatus.TIMEOUT
    assert outcome.error_type == "DeadlineBeforeRateLimitSlot"
    assert state["updates"] == []


def test_cancellable_lrclib_search_bypasses_single_flight_for_caller_cancel(
    monkeypatch,
):
    from music.bootstrap.lyrics_service import LyricsService

    service = LyricsService()
    cancelled = threading.Event()
    seen = {}

    def forbidden_single_flight(*_args, **_kwargs):
        pytest.fail("caller-owned cancellation must not join shared single-flight")

    def request_outcome(_url, *, params=None, cancel_event=None, deadline=None):
        seen["provider_cancel_event"] = cancel_event
        return ProviderOutcome("LRCLIB", ProviderStatus.EMPTY)

    monkeypatch.setattr(service._single_flight, "do", forbidden_single_flight)
    monkeypatch.setattr(service, "_lrclib_request_outcome", request_outcome)

    result = service._lrclib_search_outcome(
        {"track_name": "Nightcall"},
        cancel_event=cancelled,
    )

    assert result.status is ProviderStatus.EMPTY
    assert seen["provider_cancel_event"] is cancelled


def test_lrclib_search_propagates_caller_cancellation_to_transport(monkeypatch):
    from music.bootstrap.lyrics_service import LyricsService

    service = LyricsService()
    cancel_event = threading.Event()
    received_events = []

    def cancelled_request(_url, *, params, cancel_event=None, deadline=None):
        received_events.append(cancel_event)
        assert params == {"track_name": "Nightcall"}
        assert deadline is not None
        cancel_event.set()
        return ProviderOutcome("LRCLIB", ProviderStatus.CANCELLED)

    monkeypatch.setattr(service, "_lrclib_request_outcome", cancelled_request)

    outcome = service._lrclib_search_outcome(
        {"track_name": "Nightcall"},
        cancel_event=cancel_event,
    )

    assert received_events == [cancel_event]
    assert outcome.status is ProviderStatus.CANCELLED

