"""Structured telemetry adapters for Telegram music workflows."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession


def record_product_metric(
    feature: str,
    *,
    is_error: bool,
    actor_id: int | None,
    get_runtime_metrics: Callable,
    logger: logging.Logger,
) -> None:
    """Persist a bounded product outcome without affecting AI request totals."""
    try:
        get_runtime_metrics().record_feature_event(
            feature,
            is_error=is_error,
            user_id=actor_id,
        )
    except Exception:
        logger.exception(
            "[METRICS][MUSIC] feature outcome persistence failed | feature=%s",
            feature,
        )


def log_music_lyrics_event(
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
    trace_id_getter: Callable[[], str],
    record_product_metric: Callable[..., None],
    logger: logging.Logger,
    user_logger: logging.Logger,
) -> None:
    """Write one correlated technical and user-facing lyrics event."""
    trace_id = session.trace_id if session is not None else trace_id_getter()
    session_id = session.session_id if session is not None else "-"
    logger.info(
        "[MUSIC][LYRICS] trace_id=%s chat=%s user=%s session=%s action=%s "
        "status=%s track_id=%s page=%s total_pages=%s reason=%s error=%s",
        trace_id,
        chat_id,
        actor_id,
        session_id,
        action,
        status,
        track_id or "-",
        page if page is not None else "-",
        total_pages if total_pages is not None else "-",
        reason or "-",
        error_type or "-",
    )
    if action in {"lyrics_lookup", "lyrics_continue_lookup"} and status in {
        "success",
        "not_found",
        "failed",
    }:
        record_product_metric(
            "lyrics",
            is_error=status != "success",
            actor_id=actor_id,
        )
    user_logger.info(
        "OUT | chat=%s | action=%s | status=%s | session=%s | track_id=%s | "
        "page=%s/%s | reason=%s | error=%s",
        chat_id,
        action,
        status,
        session_id,
        track_id or "-",
        page if page is not None else "-",
        total_pages if total_pages is not None else "-",
        reason or "-",
        error_type or "-",
    )


def log_music_upload_result(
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
    record_product_metric: Callable[..., None],
    user_logger: logging.Logger,
) -> None:
    """Record the outcome of one concrete download/upload attempt."""
    if status in {"success", "failed", "unknown"}:
        record_product_metric(
            "music_download",
            is_error=status != "success",
            actor_id=session.owner_id,
        )
    user_logger.info(
        "OUT | chat=%s | action=music_upload | status=%s | search=%s | attempt=%s | stage=%s | "
        "title=%s | artist=%s | source=%s | size_bytes=%s | msg=%s | reason=%s | error=%s",
        chat_id,
        status,
        session.session_id,
        attempt_id if attempt_id is not None else "-",
        stage,
        json.dumps(track.get("title", "Без названия"), ensure_ascii=False),
        json.dumps(track.get("artist", "Неизвестный исполнитель"), ensure_ascii=False),
        track.get("source", "unknown"),
        size_bytes if size_bytes is not None else "-",
        message_id if message_id is not None else "-",
        reason or "-",
        error_type or "-",
    )
