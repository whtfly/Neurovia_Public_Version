from concurrent.futures import Future
from threading import Event
from types import SimpleNamespace

from music.application.candidate_provider_result_collector import (
    CandidateProviderCollectionState,
    CandidateProviderResultCollector,
)
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus


def test_successful_and_empty_provider_outcomes_are_not_degraded(monkeypatch):
    import music.application.candidate_provider_result_collector as module

    processed_sources = []
    monkeypatch.setattr(
        module,
        "process_provider_tracks",
        lambda _dependencies, **kwargs: processed_sources.append(kwargs["source"]),
    )
    state = CandidateProviderCollectionState(
        cleaned_queries=[],
        grouped=[],
        processed=set(),
        resolved_metadata_by_url={},
        dropped_by_reason={},
    )
    collector = CandidateProviderResultCollector(
        SimpleNamespace(provider_outcome=ProviderOutcome),
        state,
        Event(),
    )
    youtube = Future()
    soundcloud = Future()
    youtube.set_result(ProviderOutcome.ok("YouTube", [{"title": "Song"}]))
    soundcloud.set_result(ProviderOutcome.empty("SoundCloud"))
    futures = {
        youtube: (0, {"title": "Song"}, "YouTube", 0.0),
        soundcloud: (0, {"title": "Song"}, "SoundCloud", 0.0),
    }

    collector.collect({soundcloud, youtube}, futures)

    assert state.dropped_by_reason == {}
    assert processed_sources == ["YouTube", "SoundCloud"]


def test_degraded_provider_outcome_is_still_recorded():
    state = CandidateProviderCollectionState(
        cleaned_queries=[],
        grouped=[],
        processed=set(),
        resolved_metadata_by_url={},
        dropped_by_reason={},
    )
    collector = CandidateProviderResultCollector(
        SimpleNamespace(provider_outcome=ProviderOutcome),
        state,
        Event(),
    )
    future = Future()
    future.set_result(
        ProviderOutcome.failure(
            "YouTube",
            ProviderStatus.TIMEOUT,
            error_type="ProviderTimeout",
            retryable=True,
        )
    )

    collector.collect(
        {future},
        {future: (0, {"title": "Song"}, "YouTube", 0.0)},
    )

    assert state.dropped_by_reason == {"provider_timeout": 1}


def test_provider_cooldown_is_classified_as_rate_limited():
    class LegacyOutcome:
        def __init__(self):
            self.status = SimpleNamespace(value="rate_limited")
            self.error_type = "ProviderCooldown"
            self.items = ()

    state = CandidateProviderCollectionState(
        cleaned_queries=[],
        grouped=[],
        processed=set(),
        resolved_metadata_by_url={},
        dropped_by_reason={},
    )
    collector = CandidateProviderResultCollector(
        SimpleNamespace(provider_outcome=LegacyOutcome),
        state,
        Event(),
    )
    future = Future()
    future.set_result(LegacyOutcome())

    collector.collect({future}, {future: (0, {"title": "Song"}, "YouTube", 0.0)})

    assert state.dropped_by_reason == {"provider_rate_limited": 1}


def test_collector_logs_provider_future_errors_once_without_track_names(caplog):
    import logging

    state = CandidateProviderCollectionState(
        cleaned_queries=[],
        grouped=[],
        processed=set(),
        resolved_metadata_by_url={},
        dropped_by_reason={},
    )
    collector = CandidateProviderResultCollector(
        SimpleNamespace(provider_outcome=ProviderOutcome),
        state,
        Event(),
    )
    first = Future()
    second = Future()
    first.set_exception(RuntimeError("first provider failure"))
    second.set_exception(RuntimeError("second provider failure"))
    futures = {
        first: (
            0,
            {"artist": "Private Artist", "title": "Private Song A"},
            "YouTube",
            0.0,
        ),
        second: (
            1,
            {"artist": "Private Artist", "title": "Private Song B"},
            "YouTube",
            0.0,
        ),
    }

    caplog.set_level(logging.WARNING, logger="music.provider")
    collector.collect({first, second}, futures)

    assert state.dropped_by_reason == {"provider_error": 2}
    assert caplog.text.count("[MUSIC][CANDIDATE][ERROR]") == 1
    assert "Private Song" not in caplog.text
