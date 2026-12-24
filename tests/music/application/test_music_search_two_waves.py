from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import replace

from music.application import music_search as module
from music.application.music_search import MusicSearch, MusicSearchDependencies
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus


def test_music_search_runs_primary_then_official_audio_extension(monkeypatch):
    calls = []
    executor = ThreadPoolExecutor(max_workers=4)

    def provider_search(provider):
        def search(query, _limit, *, cancel_event=None):
            calls.append((provider, query))
            return []

        return search

    def invoke(provider, method, query, limit, *, cancel_event):
        method(query, limit, cancel_event=cancel_event)
        return ProviderOutcome.empty(provider)

    def submit_with_context(target_executor, function, *args, **kwargs):
        return target_executor.submit(function, *args, **kwargs)

    def read_provider(future, provider, **_kwargs):
        outcome = future.result()
        return list(outcome.items), outcome, False

    monkeypatch.setattr(
        module,
        "prepare_primary_results",
        lambda *_args, **_kwargs: ([], [], [], None),
    )
    monkeypatch.setattr(module, "read_primary_provider", read_provider)
    monkeypatch.setattr(module, "log_search_summary", lambda *_args, **_kwargs: None)

    dependencies = MusicSearchDependencies(
        candidate_artist_in_title=lambda *_args, **_kwargs: False,
        candidate_has_explicit_artist_mismatch=lambda *_args, **_kwargs: False,
        candidate_title_matches=lambda *_args, **_kwargs: False,
        coerce_provider_outcome=lambda _provider, value: value,
        invoke_provider_outcome=invoke,
        normalise_provider_track_identity=lambda item: item,
        normalize_match_text=lambda value: str(value or "").casefold(),
        rank_raw_candidates=lambda *_args, **_kwargs: [],
        rank_music_results=lambda *_args, **_kwargs: [],
        search_executor=executor,
        search_soundcloud=provider_search("SoundCloud"),
        search_youtube=provider_search("YouTube"),
        split_artist_title=lambda _query: {"artist": "Artist", "title": "Song"},
        submit_with_context=submit_with_context,
        music_cache=None,
        provider_search_timeout=11.0,
        provider_search_grace=0.0,
        provider_outcome=ProviderOutcome,
        provider_status=ProviderStatus,
        wait=wait,
    )

    try:
        assert MusicSearch(dependencies).search("Artist Song") is None
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    assert set(calls[:2]) == {
        ("SoundCloud", "Artist Song"),
        ("YouTube", "Artist Song"),
    }
    assert set(calls[2:]) == {
        ("SoundCloud", "Artist Song official audio"),
        ("YouTube", "Artist Song official audio"),
    }



def _build_primary_search_dependencies(submit_with_context, wait_function, provider_calls):
    def provider_search(provider, item):
        def search(query, _limit, *, cancel_event=None):
            provider_calls.append((provider, query))
            return [dict(item)]

        return search

    def invoke(provider, method, query, limit, *, cancel_event):
        return ProviderOutcome.ok(provider, method(query, limit, cancel_event=cancel_event))

    return MusicSearchDependencies(
        candidate_artist_in_title=lambda *_args, **_kwargs: False,
        candidate_has_explicit_artist_mismatch=lambda *_args, **_kwargs: False,
        candidate_title_matches=lambda *_args, **_kwargs: True,
        coerce_provider_outcome=lambda _provider, value: value,
        invoke_provider_outcome=invoke,
        normalise_provider_track_identity=lambda item: dict(item),
        normalize_match_text=lambda value: str(value or "").casefold(),
        rank_raw_candidates=lambda items, *_args, **_kwargs: list(items),
        rank_music_results=lambda items, *_args, **_kwargs: list(items),
        search_executor=None,
        search_soundcloud=provider_search(
            "SoundCloud",
            {
                "artist": "Artist",
                "title": "Song SC",
                "source": "SoundCloud",
                "url": "https://soundcloud.com/artist/song-sc",
            },
        ),
        search_youtube=provider_search(
            "YouTube",
            {
                "artist": "Artist",
                "title": "Song YT",
                "source": "YouTube",
                "url": "https://youtube.com/watch?v=song-yt",
            },
        ),
        split_artist_title=lambda _query: {"artist": "Artist", "title": "Song"},
        submit_with_context=submit_with_context,
        music_cache=None,
        provider_search_timeout=11.0,
        provider_search_grace=0.0,
        provider_outcome=ProviderOutcome,
        provider_status=ProviderStatus,
        wait=wait_function,
    )


def test_primary_search_finishes_without_extension_when_both_sources_return_results(monkeypatch):
    calls = []
    executor = ThreadPoolExecutor(max_workers=4)

    def submit(target_executor, function, *args, **kwargs):
        return target_executor.submit(function, *args, **kwargs)

    dependencies = replace(
        _build_primary_search_dependencies(submit, wait, calls),
        search_executor=executor,
    )
    monkeypatch.setattr(
        module,
        "prepare_primary_results",
        lambda youtube, soundcloud, _query, _expected, limit, _deps, **_kwargs: (
            youtube + soundcloud,
            youtube + soundcloud,
            youtube + soundcloud,
            (youtube + soundcloud)[:limit],
        ),
    )

    try:
        result = MusicSearch(dependencies).search("Artist Song")
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    assert result is not None
    assert {item["source"] for item in result} == {"SoundCloud", "YouTube"}
    assert len(calls) == 2
    assert all(not query.endswith("official audio") for _, query in calls)


def test_primary_search_waits_for_delayed_soundcloud_during_adaptive_wave(monkeypatch):
    calls = []
    provider_futures = {}
    provider_invocations = {}
    wait_calls = 0
    executor = ThreadPoolExecutor(max_workers=4)

    def submit(_target_executor, function, provider, method, query, limit, **kwargs):
        future = Future()
        provider_futures[provider] = future
        provider_invocations[provider] = (
            function,
            (provider, method, query, limit),
            kwargs,
        )
        if provider == "YouTube":
            future.set_result(function(provider, method, query, limit, **kwargs))
        return future

    def staged_wait(futures, timeout=None, return_when=None):
        nonlocal wait_calls
        wait_calls += 1
        if wait_calls == 1:
            youtube = provider_futures["YouTube"]
            return {youtube}, set(futures) - {youtube}
        soundcloud = provider_futures["SoundCloud"]
        if not soundcloud.done():
            function, args, kwargs = provider_invocations["SoundCloud"]
            soundcloud.set_result(function(*args, **kwargs))
        return {soundcloud}, set(futures) - {soundcloud}

    monkeypatch.setattr(
        module,
        "prepare_primary_results",
        lambda youtube, soundcloud, _query, _expected, limit, _deps, **_kwargs: (
            youtube + soundcloud,
            youtube + soundcloud,
            youtube + soundcloud,
            (youtube + soundcloud)[:limit],
        ),
    )
    dependencies = replace(
        _build_primary_search_dependencies(submit, staged_wait, calls),
        search_executor=executor,
    )

    try:
        result = MusicSearch(dependencies).search("Artist Song")
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    assert result is not None
    assert {item["source"] for item in result} == {"SoundCloud", "YouTube"}
    assert wait_calls == 2
    assert len(calls) == 2
