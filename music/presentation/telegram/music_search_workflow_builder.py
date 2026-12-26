"""Composition helpers for Telegram music search workflows."""

from __future__ import annotations

import logging
from collections.abc import Callable

from music.presentation.telegram.music_audio_search import MusicAudioSearchWorkflow
from music.presentation.telegram.music_lyrics_search import MusicLyricsSearchWorkflow
from music.presentation.telegram.music_result_presenter import MusicResultPresenter
from music.presentation.telegram.music_search_entry import MusicSearchEntryWorkflow
from music.presentation.telegram.music_helpers import (
    _is_noisy_lyric_candidate,
    _query_matches_candidate_identity,
)
from music.domain.identity import _normalise_track_identity
from music.application.search_intent import (
    detect_music_variant,
    format_music_clues_context,
)


def build_music_result_presenter(
    *,
    bot,
    is_current: Callable,
    filter_unavailable_audio_results: Callable,
    music_match_marker: Callable,
    record_product_metric: Callable,
    types_module,
    logger: logging.Logger,
    user_logger: logging.Logger,
) -> MusicResultPresenter:
    """Build the shared result presenter before its callback facade is bound."""
    return MusicResultPresenter(
        bot=bot,
        is_current=is_current,
        filter_unavailable_audio_results=filter_unavailable_audio_results,
        music_match_marker=music_match_marker,
        record_product_metric=record_product_metric,
        types_module=types_module,
        logger=logger,
        user_logger=user_logger,
    )


def build_music_search_workflows(
    *,
    music_service,
    lyrics_service,
    request_guard,
    bot,
    types_module,
    is_shutdown: Callable[[], bool],
    is_current: Callable,
    send_session_message: Callable,
    send_audio_results: Callable,
    clean_provider_query_part: Callable,
    record_product_metric: Callable,
    clear_search_status: Callable,
    start_music_worker: Callable,
    set_session_id: Callable,
    clear_session_guard: Callable,
    release_unowned_session_guard: Callable,
    acquire_music_request: Callable,
    delete_music_screen: Callable,
    cancel_music_search: Callable,
    create_session: Callable,
    run_lyrics_search: Callable,
    extract_artist_search_query: Callable,
    clean_music_clue: Callable,
    is_music_feedback_only: Callable,
    logger: logging.Logger,
    user_logger: logging.Logger,
    awaiting_clue_ttl_seconds: float,
    defer_until_after_handler: Callable[..., None] | None = None,
    activate_awaiting_clue: Callable[..., None] | None = None,
) -> tuple[
    MusicAudioSearchWorkflow, MusicLyricsSearchWorkflow, MusicSearchEntryWorkflow
]:
    """Construct audio, lyrics and request-entry workflows with shared callbacks."""
    audio_search = MusicAudioSearchWorkflow(
        music_service=music_service,
        is_current=is_current,
        send_session_message=send_session_message,
        send_audio_results=send_audio_results,
        clean_provider_query_part=clean_provider_query_part,
        is_noisy_lyric_candidate=_is_noisy_lyric_candidate,
        query_matches_candidate_identity=_query_matches_candidate_identity,
        record_product_metric=record_product_metric,
        clear_search_status=clear_search_status,
        start_music_worker=start_music_worker,
        set_session_id=set_session_id,
        awaiting_clue_ttl_seconds=awaiting_clue_ttl_seconds,
        logger=logger,
        user_logger=user_logger,
        activate_awaiting_clue=activate_awaiting_clue,
    )
    lyrics_search = MusicLyricsSearchWorkflow(
        lyrics_service=lyrics_service,
        is_current=is_current,
        search_audio=audio_search.search_audio,
        send_session_message=send_session_message,
        clear_search_status=clear_search_status,
        start_music_worker=start_music_worker,
        set_session_id=set_session_id,
        detect_music_variant=detect_music_variant,
        format_music_clues_context=format_music_clues_context,
        normalise_track_identity=_normalise_track_identity,
        is_noisy_lyric_candidate=_is_noisy_lyric_candidate,
        types_module=types_module,
        logger=logger,
        awaiting_clue_ttl_seconds=awaiting_clue_ttl_seconds,
    )
    search_entry = MusicSearchEntryWorkflow(
        bot=bot,
        request_guard=request_guard,
        is_shutdown=is_shutdown,
        acquire_music_request=acquire_music_request,
        delete_music_screen=delete_music_screen,
        cancel_music_search=cancel_music_search,
        create_session=create_session,
        set_session_id=set_session_id,
        music_service=music_service,
        clean_provider_query_part=clean_provider_query_part,
        clear_session_guard=clear_session_guard,
        release_unowned_session_guard=release_unowned_session_guard,
        send_session_message=send_session_message,
        search_audio=audio_search.search_audio,
        extract_artist_search_query=extract_artist_search_query,
        run_lyrics_search=run_lyrics_search,
        clean_music_clue=clean_music_clue,
        is_music_feedback_only=is_music_feedback_only,
        logger=logger,
        defer_until_after_handler=defer_until_after_handler,
    )
    return audio_search, lyrics_search, search_entry
