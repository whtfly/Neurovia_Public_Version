"""Factories for music telemetry callbacks used by Telegram workflows."""

from __future__ import annotations

import logging
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.music_telemetry import (
    log_music_lyrics_event,
    log_music_upload_result,
    record_product_metric,
)
from services.runtime_metrics import get_runtime_metrics


def build_music_telemetry_callbacks(
    *,
    trace_id_getter: Callable[[], str],
    logger: logging.Logger,
    user_logger: logging.Logger,
) -> tuple[Callable, Callable, Callable]:
    """Build product, lyrics, and upload telemetry callbacks."""

    def record_metric(
        feature: str,
        *,
        is_error: bool,
        actor_id: int | None,
    ) -> None:
        record_product_metric(
            feature,
            is_error=is_error,
            actor_id=actor_id,
            get_runtime_metrics=get_runtime_metrics,
            logger=logger,
        )

    def log_lyrics(
        chat_id: int,
        actor_id: int,
        action: str,
        status: str,
        *,
        session: MusicSearchSession | None = None,
        track_id: str | None = None,
        page: int | None = None,
        total_pages: int | None = None,
        reason: str | None = None,
        error_type: str | None = None,
    ) -> None:
        log_music_lyrics_event(
            chat_id,
            actor_id,
            action,
            status,
            session=session,
            track_id=track_id,
            page=page,
            total_pages=total_pages,
            reason=reason,
            error_type=error_type,
            trace_id_getter=trace_id_getter,
            record_product_metric=record_metric,
            logger=logger,
            user_logger=user_logger,
        )

    def log_upload(
        chat_id: int,
        status: str,
        session: MusicSearchSession,
        track: dict,
        *,
        stage: str = "upload",
        size_bytes: int | None = None,
        message_id: int | None = None,
        error_type: str | None = None,
        attempt_id: int | None = None,
        reason: str | None = None,
    ) -> None:
        log_music_upload_result(
            chat_id,
            status,
            session,
            track,
            stage=stage,
            size_bytes=size_bytes,
            message_id=message_id,
            error_type=error_type,
            attempt_id=attempt_id,
            reason=reason,
            record_product_metric=record_metric,
            user_logger=user_logger,
        )

    return record_metric, log_lyrics, log_upload
