"""yt-dlp provider composition and compatibility entrypoint."""

import logging
from dataclasses import dataclass
from typing import Any

import config

from music.infrastructure.provider_runtime import YtDlpOptionsBuilder
from music.infrastructure.providers.yt_dlp_metadata import YtDlpMetadataMixin
from music.infrastructure.providers.yt_dlp_search import YtDlpSearchMixin

logger = logging.getLogger("music.provider")


@dataclass(frozen=True)
class YtDlpAudioDependencies:
    """Explicit infrastructure capabilities required by yt-dlp operations."""

    acquire_provider_slot: Any
    youtube_search_semaphore: Any
    youtube_rate_limiter: Any
    build_ydl_options: Any
    is_allowed_music_url: Any
    soundcloud_search_semaphore: Any
    soundcloud_rate_limiter: Any
    youtube_metadata_semaphore: Any
    search_executor: Any
    submit_with_context: Any
    extract_candidate_metadata: Any


class YtDlpAudioProvider(YtDlpSearchMixin, YtDlpMetadataMixin):
    """yt-dlp provider operations backed by explicitly injected runtime capabilities."""

    def __init__(
        self,
        dependencies: YtDlpAudioDependencies,
        raw_track_candidate,
        provider_status,
    ) -> None:
        self.dependencies = dependencies
        self.raw_track_candidate = raw_track_candidate
        self.provider_status = provider_status

    def _build_ydl_options(self, options: dict) -> dict:
        """Добавляет настройки внешних программ, если они доступны."""
        return YtDlpOptionsBuilder(
            proxy=config.YT_DLP_PROXY,
            player_clients=config.YT_DLP_PLAYER_CLIENTS,
            node_path=config.NODE_PATH,
            ffmpeg_path=config.FFMPEG_PATH,
        ).build(options)
