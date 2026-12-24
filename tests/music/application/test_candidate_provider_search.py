import time
import music.application.candidate_provider_search as module

from concurrent.futures import Future, wait
from threading import Event
from types import SimpleNamespace

from music.application.candidate_provider_search import CandidateProviderSearch


def test_cancellation_during_extension_does_not_submit_more_provider_work():
    cancel_event = Event()
    submitted = []

    def submit(_invoke, source, _method, query, _limit, *, cancel_event):
        submitted.append((source, query))
        future = Future()
        future.set_result([])
        return future

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=5.0,
        candidate_search_primary_timeout=5.0,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=wait,
        normalize_match_text=lambda value: str(value or "").casefold(),
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [
            {"artist": "Artist", "title": "Song One"},
            {"artist": "Artist", "title": "Song Two"},
            {"artist": "Artist", "title": "Song Three"},
            {"artist": "Artist", "title": "Song Four"},
        ],
        cancel_event=cancel_event,
        progress_callback=cancel_event.set,
    )

    assert result is None
    # Only the initial three-candidate/two-provider wave was admitted.
    assert len(submitted) == 6


def test_finalizer_resolves_metadata_for_all_selected_flat_candidates():
    from music.application.candidate_provider_finalizer import (
        finalize_candidate_metadata,
    )

    combined = [
        {
            "url": f"https://youtube.test/{index}",
            "title": "Song",
            "artist": None,
            "provider_title": "Song",
            "is_flat": True,
            "matched_song": "Artist — Song",
        }
        for index in range(5)
    ]
    resolved_urls = []
    observed_deadlines = []

    class Collector:
        def combine(self, _max_results):
            return combined

    dependencies = SimpleNamespace(
        resolve_flat_candidate_metadata=lambda items, **kwargs: (
            resolved_urls.extend(item["url"] for item in items)
            or observed_deadlines.append(kwargs.get("deadline"))
            or [{**item, "artist": "Artist", "title": "Song"} for item in items]
        ),
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 1,
        assess_music_candidate=lambda item, *_args, **_kwargs: dict(item),
        filter_unwanted_variants=lambda *_args, **_kwargs: True,
        clean_provider_query_part=lambda value: value,
    )
    grouped = [[dict(item) for item in combined]]

    result = finalize_candidate_metadata(
        dependencies,
        combined=combined,
        grouped=grouped,
        cleaned_queries=[("Artist", "Song")],
        resolved_metadata_by_url={},
        cancel_event=Event(),
        max_results=5,
        result_collector=Collector(),
        dropped_by_reason={},
        deadline=123.0,
    )

    assert result is not None
    assert resolved_urls == [item["url"] for item in combined]
    assert observed_deadlines == [123.0]


def test_candidate_provider_search_rejects_non_positive_limit_before_submitting():
    import pytest

    submitted = []
    dependencies = SimpleNamespace(
        submit_candidate_provider=lambda *args, **kwargs: submitted.append(args)
    )

    search = CandidateProviderSearch(dependencies)
    for max_results in (0, -1):
        with pytest.raises(ValueError, match="max_results must be positive"):
            search.search_candidates(
                [{"artist": "Artist", "title": "Song"}],
                max_results=max_results,
            )

    assert submitted == []


def test_extension_wave_timeout_is_included_in_partial_degradation(caplog):
    submission_count = 0
    submitted_queries = []

    def submit(_invoke, source, _method, query, _limit, *, cancel_event):
        nonlocal submission_count
        submission_count += 1
        submitted_queries.append(query)
        future = Future()
        if submission_count <= 6:
            if source == "YouTube":
                title = query.removeprefix("Artist ")
                future.set_result(
                    [
                        {
                            "artist": "Artist",
                            "title": title,
                            "source": source,
                            "url": f"https://youtube.test/{title.replace(' ', '-')}",
                        }
                    ]
                )
            else:
                future.set_result([])
        return future

    def immediate_wait(futures, timeout=None, return_when=None):
        done = {future for future in futures if future.done()}
        return done, set(futures) - done

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=1.0,
        candidate_search_primary_timeout=0.1,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=immediate_wait,
        extract_candidate_metadata=lambda *_args: None,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 1.0,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 3,
        filter_unwanted_variants=lambda items, _query: items,
        resolve_flat_candidate_metadata=lambda items, **_kwargs: items,
    )

    caplog.set_level("INFO", logger="music.provider")
    result = CandidateProviderSearch(dependencies).search_candidates(
        [
            {"artist": "Artist", "title": "Song One"},
            {"artist": "Artist", "title": "Song Two"},
            {"artist": "Artist", "title": "Song Three"},
            {"artist": "Artist", "title": "Song Four"},
            {"artist": "Artist", "title": "Song Five"},
        ],
        max_results=5,
    )

    assert result is not None
    assert len(result) == 3
    assert submission_count > 6
    assert all(
        query.endswith("official audio") for query in submitted_queries[6:]
    )
    assert "[MUSIC][CANDIDATES][PARTIAL]" in caplog.text
    assert "timed_out=none" not in caplog.text


def test_candidate_provider_result_finishing_after_primary_deadline_is_rejected(caplog):
    submission_count = 0
    wait_count = 0

    def submit(_invoke, _source, _method, _query, _limit, *, cancel_event):
        nonlocal submission_count
        submission_count += 1
        return Future()

    def delayed_wait(futures, timeout=None, return_when=None):
        nonlocal wait_count
        wait_count += 1
        if wait_count == 1:
            time.sleep(0.06)
            late_future = next(iter(futures))
            late_future.set_result(
                [
                    {
                        "artist": "Artist",
                        "title": "Song One",
                        "source": "YouTube",
                        "url": "https://youtube.test/late-primary",
                    }
                ]
            )
            return {late_future}, set(futures) - {late_future}
        return set(), set(futures)

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=1.0,
        candidate_search_primary_timeout=0.05,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=delayed_wait,
        extract_candidate_metadata=lambda *_args: None,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 1.0,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 3,
        filter_unwanted_variants=lambda items, _query: items,
        resolve_flat_candidate_metadata=lambda items, **_kwargs: items,
    )

    caplog.set_level("INFO", logger="music.provider")
    result = CandidateProviderSearch(dependencies).search_candidates(
        [
            {"artist": "Artist", "title": "Song One"},
            {"artist": "Artist", "title": "Song Two"},
            {"artist": "Artist", "title": "Song Three"},
            {"artist": "Artist", "title": "Song Four"},
            {"artist": "Artist", "title": "Song Five"},
        ],
        max_results=5,
    )

    assert result is None
    assert submission_count > 6
    assert "[MUSIC][CANDIDATES][TIMEOUT]" in caplog.text


def test_extension_progress_is_not_announced_after_extension_deadline(monkeypatch):
    import music.application.candidate_provider_search as module

    clock = [0.0]
    progress_calls = []

    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    def submit(_invoke, _source, _method, _query, _limit, *, cancel_event):
        future = Future()
        future.set_result([])
        return future

    def wait_after_deadline(futures, timeout=None, return_when=None):
        clock[0] = 1.0
        return set(futures), set()

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=1.0,
        candidate_search_primary_timeout=0.5,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=wait_after_deadline,
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song"}],
        progress_callback=lambda: progress_calls.append("announced"),
    )

    assert result is None
    assert progress_calls == []


def test_candidate_provider_collector_records_cancelled_provider_future():
    from music.application.candidate_provider_result_collector import (
        CandidateProviderCollectionState,
        CandidateProviderResultCollector,
    )

    future = Future()
    assert future.cancel()
    state = CandidateProviderCollectionState(
        cleaned_queries=[("Artist", "Song")],
        grouped=[[]],
        processed=set(),
        resolved_metadata_by_url={},
        dropped_by_reason={},
    )
    dependencies = SimpleNamespace(provider_outcome=tuple)
    collector = CandidateProviderResultCollector(dependencies, state, Event())

    collector.collect(
        {future},
        {
            future: (
                0,
                {"artist": "Artist", "title": "Song"},
                "YouTube",
                time.monotonic(),
            )
        },
    )

    assert state.dropped_by_reason == {"provider_cancelled": 1}


def test_all_cancelled_candidate_provider_futures_are_reported_as_cancelled(
    monkeypatch, caplog
):
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    def submit_cancelled(_invoke, _source, _method, _query, _limit, *, cancel_event):
        future = Future()
        future.cancel()
        return future

    def wait_after_deadline(futures, timeout=None, return_when=None):
        clock[0] = 1.0
        return set(futures), set()

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=1.0,
        candidate_search_primary_timeout=0.5,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit_cancelled,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=wait_after_deadline,
        normalize_match_text=lambda value: str(value or "").casefold(),
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song"}]
    )

    assert result is None
    assert "[MUSIC][CANDIDATES][CANCELLED]" in caplog.text


def test_successful_empty_provider_outcomes_are_reported_as_no_results(caplog):
    from music.domain.results.provider_outcome import ProviderOutcome

    def submit(_invoke, source, _method, _query, _limit, *, cancel_event):
        future = Future()
        future.set_result(ProviderOutcome.empty(source))
        return future

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=0.5,
        candidate_search_primary_timeout=0.5,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: None,
        provider_outcome=ProviderOutcome,
        wait=wait,
        normalize_match_text=lambda value: str(value or "").casefold(),
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song"}]
    )

    assert result is None
    assert "[MUSIC][CANDIDATES][NO_RESULTS]" in caplog.text
    assert "[MUSIC][CANDIDATES][ERROR]" not in caplog.text


def test_candidate_search_defers_flat_metadata_and_resolves_only_ranked_candidates():
    extraction_calls = []
    metadata_batches = []
    submitted = []

    def submit(_invoke, source, _method, _query, _limit, *, cancel_event):
        future = Future()
        submitted.append(source)
        future.set_result(
            [
                {
                    "artist": None,
                    "title": "Blue River (IBYP)",
                    "source": source,
                    "url": f"https://{source.casefold()}.test/blue-river",
                    "is_flat": True,
                }
            ]
        )
        return future

    def evaluate(track, _expected, **_kwargs):
        if track.get("artist") == "Artist":
            return {"status": "confirmed", "reason": "artist_match"}
        return {
            "status": "rejected",
            "reason": "artist_metadata_missing",
        }

    def resolve_metadata(items, **_kwargs):
        metadata_batches.append([item["url"] for item in items])
        return [{**item, "artist": "Artist", "title": "Blue River"} for item in items]

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=1.0,
        candidate_search_primary_timeout=1.0,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=wait,
        extract_candidate_metadata=lambda *args: extraction_calls.append(args),
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 0.9,
        },
        evaluate_candidate_identity=evaluate,
        normalize_match_text=lambda value: " ".join(
            str(value or "").casefold().split()
        ),
        candidate_significant_title_word_count=lambda _item: 2,
        filter_unwanted_variants=lambda _items, _query: True,
        resolve_flat_candidate_metadata=resolve_metadata,
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Blue River"}],
        max_results=2,
    )

    assert result is not None
    assert len(result) == 1
    assert result[0]["identity_status"] == "confirmed"
    assert result[0]["artist"] == "Artist"
    assert extraction_calls == []
    assert len(submitted) == 2
    assert len(metadata_batches) == 1
    assert len(metadata_batches[0]) <= 3


def test_extension_submit_rejection_is_included_in_partial_degradation(caplog):
    submission_count = 0

    def submit(_invoke, source, _method, query, _limit, *, cancel_event):
        nonlocal submission_count
        submission_count += 1
        if submission_count > 2:
            return None
        future = Future()
        if source == "YouTube":
            title = query.removeprefix("Artist ")
            future.set_result(
                [
                    {
                        "artist": "Artist",
                        "title": title,
                        "source": source,
                        "url": f"https://youtube.test/{title.replace(' ', '-')}",
                    }
                ]
            )
        else:
            future.set_result([])
        return future

    def immediate_wait(futures, timeout=None, return_when=None):
        done = {future for future in futures if future.done()}
        return done, set(futures) - done

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=0.5,
        candidate_search_primary_timeout=0.5,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=immediate_wait,
        extract_candidate_metadata=lambda *_args: None,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 1.0,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 3,
        filter_unwanted_variants=lambda items, _query: items,
        resolve_flat_candidate_metadata=lambda items, **_kwargs: items,
    )

    caplog.set_level("INFO", logger="music.provider")
    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song One"}],
        max_results=2,
    )

    assert result is not None
    assert len(result) == 1
    assert submission_count > 2
    assert "[MUSIC][CANDIDATES][PARTIAL]" in caplog.text
    assert "provider_submit_rejected_youtube" in caplog.text


def test_candidate_search_stops_waiting_when_requested_confirmed_results_are_ready(
    monkeypatch,
):
    submitted = {}
    submitted_cancel_events = {}
    wait_calls = []

    def submit(_invoke, source, _method, _query, _limit, *, cancel_event):
        future = Future()
        submitted[source] = future
        submitted_cancel_events[source] = cancel_event
        if source == "SoundCloud":
            future.set_result(
                [
                    {
                        "artist": "Artist",
                        "title": "Song",
                        "source": source,
                        "url": "https://soundcloud.test/song",
                        "is_flat": False,
                        "artist_verified": True,
                    }
                ]
            )
        return future

    def first_completed(futures, timeout=None, return_when=None):
        wait_calls.append((timeout, return_when))
        completed = {future for future in futures if future.done()}
        first = next(iter(completed))
        return {first}, set(futures) - {first}


    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=5.0,
        candidate_search_primary_timeout=5.0,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=first_completed,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 1.0,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 3,
        filter_unwanted_variants=lambda items, _query: items,
        resolve_flat_candidate_metadata=lambda items, **_kwargs: items,
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song"}],
        max_results=1,
    )

    assert result is not None
    assert len(result) == 1
    assert result[0]["identity_status"] == "confirmed"
    assert len(wait_calls) == 1
    assert submitted["YouTube"].cancelled()
    assert submitted_cancel_events["YouTube"].is_set()


def test_candidate_provider_deadline_signals_running_provider_cancellation(monkeypatch):
    submitted = {}

    def submit(_invoke, source, _method, _query, _limit, *, cancel_event):
        future = Future()
        submitted[source] = (future, cancel_event)
        return future

    def wait_until_deadline(futures, timeout=None, return_when=None):
        return set(), set(futures)


    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=0.001,
        candidate_search_primary_timeout=0.001,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=wait_until_deadline,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 1.0,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 3,
        filter_unwanted_variants=lambda items, _query: items,
        resolve_flat_candidate_metadata=lambda items, **_kwargs: items,
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song"}],
        max_results=1,
    )

    assert result is None
    assert submitted
    assert all(event.is_set() for _future, event in submitted.values())


def test_candidate_search_waits_when_confirmed_result_will_be_filtered_as_variant():
    submitted = {}
    wait_calls = []

    def submit(_invoke, source, _method, _query, _limit, *, cancel_event):
        future = Future()
        submitted[source] = future
        if source == "SoundCloud":
            future.set_result(
                [
                    {
                        "artist": "Artist",
                        "title": "Song Live",
                        "source": source,
                        "url": "https://soundcloud.test/song-live",
                        "is_flat": False,
                        "artist_verified": True,
                    }
                ]
            )
        return future

    def wait_for_valid_alternative(futures, timeout=None, return_when=None):
        wait_calls.append(return_when)
        if len(wait_calls) == 1:
            done = {future for future in futures if future.done()}
            return done, set(futures) - done
        if not submitted["YouTube"].done():
            submitted["YouTube"].set_result(
                [
                    {
                        "artist": "Artist",
                        "title": "Song",
                        "source": "YouTube",
                        "url": "https://youtube.test/song",
                        "is_flat": False,
                        "artist_verified": True,
                    }
                ]
            )
        done = {future for future in futures if future.done()}
        return done, set(futures) - done

    def filter_variants(items, _query):
        return [
            item
            for item in items
            if "live" not in str(item.get("title") or "").casefold()
        ]

    dependencies = SimpleNamespace(
        clean_provider_query_part=lambda value: str(value or "").strip(),
        candidate_search_timeout=5.0,
        candidate_search_primary_timeout=5.0,
        search_youtube=lambda *_args, **_kwargs: [],
        search_soundcloud=lambda *_args, **_kwargs: [],
        submit_candidate_provider=submit,
        invoke_provider_outcome=lambda *_args, **_kwargs: [],
        provider_outcome=tuple,
        wait=wait_for_valid_alternative,
        normalise_provider_track_identity=lambda track: dict(track),
        assess_music_candidate=lambda track, *_args, **_kwargs: {
            **track,
            "ranking_score": 2.0 if "live" in track["title"].casefold() else 1.0,
        },
        evaluate_candidate_identity=lambda *_args, **_kwargs: {
            "status": "confirmed",
            "reason": "artist_match",
        },
        normalize_match_text=lambda value: str(value or "").casefold(),
        candidate_significant_title_word_count=lambda _item: 3,
        filter_unwanted_variants=filter_variants,
        resolve_flat_candidate_metadata=lambda items, **_kwargs: items,
    )

    result = CandidateProviderSearch(dependencies).search_candidates(
        [{"artist": "Artist", "title": "Song"}],
        max_results=1,
    )

    assert result is not None
    assert result[0]["source"] == "YouTube"
    assert len(wait_calls) == 2
    assert not submitted["YouTube"].cancelled()
