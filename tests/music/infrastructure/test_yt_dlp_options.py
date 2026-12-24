import threading

import pytest
from types import SimpleNamespace

from music.infrastructure.providers.yt_dlp_audio import YtDlpAudioProvider


def test_youtube_egress_options_do_not_leak_to_other_providers(monkeypatch):
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.NODE_PATH", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.FFMPEG_PATH", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PROXY",
        "socks5h://127.0.0.1:40000",
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PLAYER_CLIENTS",
        ("android_vr", "web"),
    )
    provider = YtDlpAudioProvider(SimpleNamespace(), None, None)

    soundcloud_options = provider._build_ydl_options({"quiet": True})
    youtube_options = provider._build_ydl_options(
        {
            "quiet": True,
            "_neurovia_youtube_egress": True,
        }
    )

    assert "proxy" not in soundcloud_options
    assert soundcloud_options["extractor_args"]["youtube"]["player_client"] == [
        "android_vr",
        "web",
    ]
    assert "_neurovia_youtube_egress" not in youtube_options
    assert youtube_options["proxy"] == "socks5h://127.0.0.1:40000"
    assert youtube_options["extractor_args"]["youtube"]["player_client"] == [
        "android_vr",
        "web",
    ]


def test_empty_youtube_proxy_keeps_existing_safe_player_clients(monkeypatch):
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.NODE_PATH", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.FFMPEG_PATH", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PROXY",
        None,
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PLAYER_CLIENTS",
        ("android_vr", "web"),
    )
    provider = YtDlpAudioProvider(SimpleNamespace(), None, None)

    options = provider._build_ydl_options(
        {
            "_neurovia_youtube_egress": True,
        }
    )

    assert "proxy" not in options
    assert options["extractor_args"]["youtube"]["player_client"] == [
        "android_vr",
        "web",
    ]


def test_search_branches_apply_proxy_only_to_youtube(monkeypatch):
    from music.infrastructure.providers import yt_dlp_search

    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PROXY",
        "socks5h://127.0.0.1:40000",
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PLAYER_CLIENTS",
        ("android_vr", "web"),
    )
    seen_options = []

    class FakeYoutubeDL:
        def __init__(self, options):
            seen_options.append(dict(options))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, *_args, **_kwargs):
            return {"entries": []}

    monkeypatch.setattr(yt_dlp_search.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        yt_dlp_search,
        "provider_is_available",
        lambda _provider, operation="search": True,
    )
    monkeypatch.setattr(
        yt_dlp_search,
        "record_provider_success",
        lambda _provider, operation="search": None,
    )
    monkeypatch.setattr(
        yt_dlp_search, "record_provider_failure", lambda *_args, **_kwargs: False
    )
    provider = YtDlpAudioProvider(
        SimpleNamespace(),
        None,
        SimpleNamespace(
            TIMEOUT="timeout",
            RATE_LIMITED="rate_limited",
            CANCELLED="cancelled",
            OK="ok",
            EMPTY="empty",
            ERROR="error",
        ),
    )
    provider.dependencies = SimpleNamespace(
        acquire_provider_slot=lambda semaphore, *_args: semaphore.acquire(
            blocking=False
        ),
        youtube_search_semaphore=threading.BoundedSemaphore(1),
        soundcloud_search_semaphore=threading.BoundedSemaphore(1),
        youtube_rate_limiter=SimpleNamespace(acquire=lambda **_kwargs: True),
        soundcloud_rate_limiter=SimpleNamespace(acquire=lambda **_kwargs: True),
        record_provider_outcome=lambda *_args, **_kwargs: None,
        build_ydl_options=provider._build_ydl_options,
        is_allowed_music_url=lambda _url: True,
        provider_outcome_local=SimpleNamespace(outcome=None),
    )

    assert provider._search_youtube("track", 2) == []
    assert provider._search_soundcloud("track", 2) == []

    assert seen_options[0]["proxy"] == "socks5h://127.0.0.1:40000"
    assert "proxy" not in seen_options[1]
    assert "_neurovia_youtube_egress" not in seen_options[0]
    assert "_neurovia_youtube_egress" not in seen_options[1]


def test_youtube_search_records_cancelled_during_entry_iteration(monkeypatch):
    from music.infrastructure.providers import yt_dlp_search

    cancel_event = threading.Event()
    outcomes = []
    calls = []

    class FakeYoutubeDL:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, *_args, **_kwargs):
            return {
                "entries": [
                    {
                        "id": "first01",
                        "title": "First",
                        "webpage_url": "https://youtube.com/watch?v=first01",
                    },
                    {
                        "id": "second02",
                        "title": "Second",
                        "webpage_url": "https://youtube.com/watch?v=second02",
                    },
                ]
            }

    class Candidate:
        @staticmethod
        def from_provider_entry(entry, **_kwargs):
            return SimpleNamespace(to_dict=lambda: {"title": entry["title"]})

    monkeypatch.setattr(yt_dlp_search.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        yt_dlp_search,
        "provider_is_available",
        lambda _provider, operation="search": True,
    )
    monkeypatch.setattr(
        yt_dlp_search,
        "record_provider_success",
        lambda _provider, operation="search": None,
    )
    monkeypatch.setattr(
        yt_dlp_search,
        "record_provider_failure",
        lambda *_args, **_kwargs: False,
    )

    def is_allowed(_url):
        calls.append(_url)
        cancel_event.set()
        return True

    provider = YtDlpAudioProvider(
        SimpleNamespace(),
        Candidate,
        SimpleNamespace(
            TIMEOUT="timeout",
            RATE_LIMITED="rate_limited",
            CANCELLED="cancelled",
            OK="ok",
            EMPTY="empty",
            ERROR="error",
        ),
    )
    provider.dependencies = SimpleNamespace(
        acquire_provider_slot=lambda semaphore, *_args: semaphore.acquire(
            blocking=False
        ),
        youtube_search_semaphore=threading.BoundedSemaphore(1),
        youtube_rate_limiter=SimpleNamespace(acquire=lambda **_kwargs: True),
        record_provider_outcome=lambda status, **_kwargs: outcomes.append(status),
        build_ydl_options=lambda _options: None,
        is_allowed_music_url=is_allowed,
        provider_outcome_local=SimpleNamespace(outcome=None),
    )

    results = provider._search_youtube(
        "track", 2, cancel_event=cancel_event,
        outcome_recorder=provider.dependencies.record_provider_outcome,
    )

    assert results == [{"title": "First"}]
    assert calls == ["https://youtube.com/watch?v=first01"]
    assert outcomes == ["cancelled"]


def test_youtube_player_client_profile_can_be_overridden_for_retry(monkeypatch):
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.NODE_PATH", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.FFMPEG_PATH", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PROXY", None
    )
    monkeypatch.setattr(
        "music.infrastructure.providers.yt_dlp_audio.config.YT_DLP_PLAYER_CLIENTS",
        ("ios", "web"),
    )
    provider = YtDlpAudioProvider(SimpleNamespace(), None, None)

    options = provider._build_ydl_options(
        {
            "_neurovia_youtube_egress": True,
            "_neurovia_player_client_profile": ["tv_embedded", "ios"],
        }
    )

    assert options["extractor_args"]["youtube"]["player_client"] == [
        "tv_embedded",
        "ios",
    ]
    assert "_neurovia_player_client_profile" not in options


def test_expired_deadline_is_reported_as_timeout_before_provider_admission(monkeypatch):
    from music.domain.models.search_deadline import SearchDeadline
    from music.infrastructure.providers import yt_dlp_search

    outcomes = []
    provider = YtDlpAudioProvider(
        SimpleNamespace(),
        None,
        SimpleNamespace(
            TIMEOUT="timeout",
            RATE_LIMITED="rate_limited",
            CANCELLED="cancelled",
            OK="ok",
            EMPTY="empty",
            ERROR="error",
        ),
    )
    provider.dependencies = SimpleNamespace(
        record_provider_outcome=lambda status, **kwargs: outcomes.append(
            (status, kwargs)
        ),
    )
    monkeypatch.setattr(
        yt_dlp_search,
        "provider_is_available",
        lambda *_args, **_kwargs: pytest.fail("provider must not be admitted"),
    )

    assert (
        provider._search_youtube(
            "track",
            2,
            deadline=SearchDeadline.after(0.01, now=0.0),
            outcome_recorder=provider.dependencies.record_provider_outcome,
        )
        == []
    )
    assert outcomes == [
        (
            "timeout",
            {"error_type": "ProviderTimeout", "retryable": True},
        )
    ]


def test_cancelled_search_is_reported_before_deadline_check(monkeypatch):
    from music.domain.models.search_deadline import SearchDeadline
    from music.infrastructure.providers import yt_dlp_search

    cancel_event = threading.Event()
    cancel_event.set()
    outcomes = []
    provider = YtDlpAudioProvider(
        SimpleNamespace(),
        None,
        SimpleNamespace(
            TIMEOUT="timeout",
            RATE_LIMITED="rate_limited",
            CANCELLED="cancelled",
            OK="ok",
            EMPTY="empty",
            ERROR="error",
        ),
    )
    provider.dependencies = SimpleNamespace(
        record_provider_outcome=lambda status, **kwargs: outcomes.append(status),
    )
    monkeypatch.setattr(
        yt_dlp_search,
        "provider_is_available",
        lambda *_args, **_kwargs: pytest.fail("cancelled search must not be admitted"),
    )

    assert (
        provider._search_soundcloud(
            "track",
            2,
            cancel_event=cancel_event,
            deadline=SearchDeadline.after(0.01, now=0.0),
            outcome_recorder=provider.dependencies.record_provider_outcome,
        )
        == []
    )
    assert outcomes == ["cancelled"]


def test_deadline_expiring_after_rate_wait_is_reported_as_timeout(monkeypatch):
    from music.infrastructure.providers import yt_dlp_search

    outcomes = []
    provider = YtDlpAudioProvider(
        SimpleNamespace(),
        None,
        SimpleNamespace(
            TIMEOUT="timeout",
            RATE_LIMITED="rate_limited",
            CANCELLED="cancelled",
            OK="ok",
            EMPTY="empty",
            ERROR="error",
        ),
    )
    provider.dependencies = SimpleNamespace(
        acquire_provider_slot=lambda semaphore, *_args: semaphore.acquire(
            blocking=False
        ),
        youtube_search_semaphore=threading.BoundedSemaphore(1),
        youtube_rate_limiter=SimpleNamespace(acquire=lambda **_kwargs: True),
        record_provider_outcome=lambda status, **kwargs: outcomes.append(
            (status, kwargs)
        ),
    )
    monkeypatch.setattr(
        yt_dlp_search,
        "provider_is_available",
        lambda _provider, operation="search": True,
    )

    class ExpiredAfterAdmission:
        def expired(self):
            return False

        def remaining_seconds(self):
            return 0.0

    assert (
        provider._search_youtube(
            "track",
            2,
            deadline=ExpiredAfterAdmission(),
            outcome_recorder=provider.dependencies.record_provider_outcome,
        )
        == []
    )
    assert outcomes == [
        (
            "timeout",
            {"error_type": "ProviderTimeout", "retryable": True},
        )
    ]
