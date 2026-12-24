
from types import SimpleNamespace

from music.bootstrap.music_service_factories import build_yt_dlp_provider
from music.infrastructure.providers.yt_dlp_audio import YtDlpAudioProvider


def test_yt_dlp_provider_factory_builds_without_unused_outcome_recorder():
    service = SimpleNamespace(
        _acquire_provider_slot=lambda *_args, **_kwargs: True,
        _youtube_search_semaphore=object(),
        _youtube_rate_limiter=object(),
        _build_ydl_options=lambda options: options,
        _is_allowed_music_url=lambda _url: True,
        _soundcloud_search_semaphore=object(),
        _soundcloud_rate_limiter=object(),
        _youtube_metadata_semaphore=object(),
        _metadata_executor=object(),
        _submit_with_context=lambda *_args, **_kwargs: None,
        _extract_candidate_metadata=lambda *_args, **_kwargs: None,
    )

    provider = build_yt_dlp_provider(service)

    assert isinstance(provider, YtDlpAudioProvider)
    assert not hasattr(provider.dependencies, "record_provider_outcome")
