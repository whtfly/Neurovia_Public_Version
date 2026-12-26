"""Telegram music search, session management, and lyrics UI handlers."""

import inspect
import logging
import threading
import time
from collections.abc import Callable
from difflib import SequenceMatcher
from typing import Any

from telebot import types

import config
from core.request_context import (
    chat_id_var,
    defer_until_after_handler,
    get_current_admission_context,
    set_session_id,
    session_id_var,
    trace_id_var,
    user_id_var,
)
from handlers.common import get_message_actor_id, log_incoming, record_user_callback
from handlers.keyboards import (
    MUSIC_BUTTON_ALIASES,
    SYSTEM_REPLY_BUTTONS,
    build_main_keyboard,
)
from music.application.search_intent import (
    clean_music_clue,
    extract_artist_search_query,
    format_music_clues_context,
    is_gibberish_or_spam_input,
    is_keyboard_spam_input,
    is_music_feedback_only,
    is_artist_hint,
)
from music.domain.direct_music_url import parse_direct_music_url
from music.domain.identity import _normalise_track_identity
from music.domain.metadata_sanitizer import (
    clean_artist_name,
    sanitize_track_metadata,
    split_collaborator_artists,
)
from music.domain.text_normalization import (
    normalize_match_text,
    transliterate_phonetic_ru_en,
    transliterate_words,
)
from music.ports.pending_music_state import PendingMusicState
from music.presentation.telegram.lyrics_ui import split_lyrics_pages
from music.presentation.telegram.music_cancellation import MusicCancellationWorkflow
from music.presentation.telegram.telegram_errors import is_message_to_delete_not_found
from music.presentation.telegram.music_explicit_lyrics import (
    MusicExplicitLyricsWorkflow,
)
from music.presentation.telegram.music_handler_routes import register_music_routes
from music.presentation.telegram.music_handler_runtime import (
    build_music_handler_runtime,
)
from music.presentation.telegram.music_handler_ui_builder import (
    build_music_handler_ui_runtime,
)
from music.presentation.telegram.music_helpers import (
    _build_music_reject_markup as _build_music_reject_markup_with_types,
    _build_music_variant_query,
    _detect_session_music_variant,
    _filter_unavailable_audio_results,
    _looks_like_non_music_request,
    _music_match_marker,
    _is_explicit_music_rejection,
    _should_ignore_long_audio_refinement,  # noqa: F401 - legacy public helper
)
from music.presentation.telegram.music_interaction_workflow_builder import (
    build_music_interaction_workflows,
)
from music.presentation.telegram.music_lyrics_candidates import (
    find_verified_genius_lyric_candidates,
)
from music.presentation.telegram.music_lyrics_workflow_builder import (
    build_music_lyrics_workflows,
)
from music.presentation.telegram.music_search_workflow_builder import (
    build_music_result_presenter,
    build_music_search_workflows,
)
from music.presentation.telegram.music_session_feedback import MusicSessionFeedback
from music.presentation.telegram.music_telemetry_callbacks import (
    build_music_telemetry_callbacks,
)
from music.presentation.telegram.session import MusicSearchSession
from presentation import MessageRenderer
from presentation.telegram_delivery import safe_answer_callback_query
from prompts.content import MUSIC_PROMPTS

logger = logging.getLogger("music.search")


def resolve_audio_lyrics_artist_hint(
    audio_track: dict,
    session: MusicSearchSession,
    title: str,
) -> str | None:
    """Use trustworthy uploader or the originating one-word query as artist context."""
    uploader = clean_artist_name(
        audio_track.get("uploader")
        or audio_track.get("creator")
        or audio_track.get("channel")
    )
    normalized_title = normalize_match_text(title)
    if uploader and normalize_match_text(uploader) != normalized_title:
        return uploader

    clues = getattr(session, "clues", None)
    query = str(clues[-1] if isinstance(clues, list) and clues else "").strip()
    if (
        query
        and len(query) <= 25
        and len(query.split()) == 1
        and not any(separator in query for separator in ("-", "—", "–"))
        and normalize_match_text(query) != normalized_title
    ):
        return query
    return None


def _artist_identity_keys(value: object) -> set[str]:
    """Build comparable collaborator keys across Latin/Cyrillic spellings."""
    keys: set[str] = set()
    for artist in split_collaborator_artists(value):
        normalized = normalize_match_text(artist)
        if not normalized:
            continue
        keys.add(normalized)
        phonetic = transliterate_phonetic_ru_en(artist)
        latin = transliterate_words(artist)
        keys.add(normalize_match_text(phonetic))
        keys.add(normalize_match_text(latin))
        keys.add(normalize_match_text(transliterate_words(phonetic)))
        keys.add(normalize_match_text(transliterate_phonetic_ru_en(latin)))
    compact_keys = {key.replace(" ", "") for key in keys if key}
    return {key for key in keys.union(compact_keys) if key}


def _artists_compatible(expected_artist: object, actual_artist: object) -> bool:
    """Match artists when at least one normalized collaborator is shared."""
    expected = _artist_identity_keys(expected_artist)
    actual = _artist_identity_keys(actual_artist)
    if expected.intersection(actual):
        return True
    return any(
        SequenceMatcher(None, left, right).ratio() >= 0.88
        for left in expected
        for right in actual
        if len(left) >= 5 and len(right) >= 5
    )


mode_logger = logging.getLogger("music.mode")
user_logger = logging.getLogger("neurovia.user")


def _build_music_reject_markup(session: MusicSearchSession):
    """Build the reject keyboard at the outer Telegram integration boundary."""
    return _build_music_reject_markup_with_types(session, types)


def _route_music_refinement(
    handler: Callable[..., bool],
    *args,
    admission_context=None,
    **kwargs,
) -> bool | tuple[bool, bool]:
    """Let ordinary messages fall through after refinement declines the clue."""
    handled = handler(
        *args,
        admission_context=admission_context,
        **kwargs,
    )
    if not handled:
        return False
    return True, bool(
        admission_context is not None
        and admission_context.transferred_to_background
    )


SESSION_TTL_SECONDS = 30 * 60
AWAITING_CLUE_TTL_SECONDS = 3 * 60
MUSIC_UI_TTL_SECONDS = SESSION_TTL_SECONDS
MAX_MUSIC_UI_SCREENS = 1000
ANONYMOUS_SESSION_KEY_OFFSET = 1 << 62
LYRICS_INPUT_MAX_CHARS = 20000


def register_music_handlers(
    bot,
    ai_service,
    music_service,
    lyrics_service,
    music_pending: PendingMusicState,
    request_guard=None,
    cancel_popular_search=None,
    *,
    task_queue_factory: Callable[[], Any],
) -> tuple[
    Callable[..., None],
    Callable[..., bool],
    Callable[..., None],
]:
    """Register music commands, callbacks, and per-user search sessions."""

    def clean_provider_query_part(value: object) -> str:
        """Use the music service's canonical Genius-metadata cleaner."""
        cleaner = getattr(music_service, "_clean_provider_query_part", None)
        if callable(cleaner):
            cleaned = cleaner(str(value or ""))
            if isinstance(cleaned, str):
                return cleaned
        return str(value or "").strip()

    def delete_music_screen_callback(
        chat_id: int,
        actor_id: int | None = None,
        *,
        preserve_active_session: bool = False,
        preserve_lyrics_page_markup: bool = False,
    ) -> None:
        """Forward scoped cleanup while preserving any replacement session."""
        delete_music_screen(
            chat_id,
            actor_id=actor_id,
            preserve_active_session=preserve_active_session,
            preserve_lyrics_page_markup=preserve_lyrics_page_markup,
        )

    music_runtime = build_music_handler_runtime(
        bot=bot,
        request_guard=request_guard,
        music_pending=music_pending,
        get_trace_id=trace_id_var.get,
        set_trace_id=trace_id_var.set,
        set_chat_id=chat_id_var.set,
        set_user_id=user_id_var.set,
        set_session_id=session_id_var.set,
        delete_session_messages=lambda chat_id, session, **kwargs: (
            delete_session_messages(chat_id, session, **kwargs)
        ),
        delete_music_screen=delete_music_screen_callback,
        prune_ui_state=lambda now=None: _prune_music_ui_state(now),
        session_ttl_seconds=SESSION_TTL_SECONDS,
        anonymous_session_key_offset=ANONYMOUS_SESSION_KEY_OFFSET,
        logger=logger,
        task_queue_factory=task_queue_factory,
        defer_until_after_handler=defer_until_after_handler,
    )
    music_task_queue = music_runtime.task_queue
    music_upload_semaphore = music_runtime.upload_semaphore
    sessions_lock = music_runtime.sessions_lock
    music_request_admission = music_runtime.request_admission
    music_worker_manager = music_runtime.worker_manager
    music_session_manager = music_runtime.session_manager

    def acquire_session_slot(
        semaphore: threading.BoundedSemaphore,
        session: MusicSearchSession,
        timeout: float,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            if session.cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if semaphore.acquire(timeout=min(0.25, remaining)):
                if session.cancel_event.is_set():
                    semaphore.release()
                    return False
                return True

    acquire_music_request = music_request_admission.acquire

    clear_session_guard = music_worker_manager.clear_session_guard
    release_unowned_session_guard = music_worker_manager.release_unowned_session_guard

    start_music_worker = music_worker_manager.start

    sessions = music_session_manager.sessions

    session_key = music_session_manager.session_key
    session_storage_key = music_session_manager.session_storage_key
    current_session = music_session_manager.current_session
    is_current = music_session_manager.is_current

    def delete_session_messages(
        chat_id: int,
        session: MusicSearchSession,
        *,
        full_ui: bool = False,
    ) -> None:
        """Delete status by default; clear all session UI only on explicit cancel."""
        with session.ui_lock:
            message_ids = set()
            if session.status_message_id is not None:
                message_ids.add(session.status_message_id)
            session.status_message_id = None
            if full_ui:
                message_ids.update(session.ui_message_ids)
                if session.results_message_id is not None:
                    message_ids.add(session.results_message_id)
                session.ui_message_ids.clear()
                session.results_message_id = None
            else:
                session.ui_message_ids.difference_update(message_ids)
            for message_id in message_ids:
                try:
                    bot.delete_message(chat_id, message_id)
                except Exception as exc:
                    if is_message_to_delete_not_found(exc):
                        logger.debug(
                            "[MUSIC][UI][SESSION_MESSAGE_ALREADY_GONE] "
                            "chat=%s session=%s message_id=%s",
                            chat_id,
                            session.session_id,
                            message_id,
                        )
                    else:
                        logger.warning(
                            "[MUSIC][UI][SESSION_MESSAGE_DELETE_FAILED] "
                            "chat=%s session=%s message_id=%s",
                            chat_id,
                            session.session_id,
                            message_id,
                            exc_info=True,
                        )

    cancel_session_if_current = music_session_manager.cancel_if_current

    def create_session(
        chat_id: int,
        clues: list[str],
        actor_id: int | None = None,
        *,
        mode: str = "search",
    ) -> MusicSearchSession:
        return music_session_manager.create_session(
            chat_id,
            clues,
            actor_id=actor_id,
            mode=mode,
            trace_id=trace_id_var.get(),
        )

    music_ui_runtime = build_music_handler_ui_runtime(
        bot=bot,
        sessions=sessions,
        sessions_lock=sessions_lock,
        lyrics_service=lyrics_service,
        session_key=session_key,
        message_renderer=MessageRenderer,
        types_module=types,
        safe_answer_callback_query=safe_answer_callback_query,
        logger=logger,
        screen_ttl_seconds=MUSIC_UI_TTL_SECONDS,
        max_screens=MAX_MUSIC_UI_SCREENS,
    )
    lyrics_state = music_ui_runtime.lyrics_state
    _store_lyrics_state = lyrics_state.store
    _get_active_lyrics_track = lyrics_state.get_active_track
    music_ui_messages = music_ui_runtime.music_ui_messages
    music_ui_states = music_ui_runtime.music_ui_states
    music_ui_access = music_ui_runtime.music_ui_access
    _prune_music_ui_state = music_ui_runtime.prune_music_ui_state
    show_music_screen = music_ui_runtime.show_music_screen
    delete_music_screen = music_ui_runtime.delete_music_screen

    music_cancellation_workflow = MusicCancellationWorkflow(
        sessions=sessions,
        sessions_lock=sessions_lock,
        session_store=music_session_manager.store,
        music_pending=music_pending,
        music_task_queue=music_task_queue,
        music_worker_manager=music_worker_manager,
        session_key=session_key,
        delete_session_messages=delete_session_messages,
        delete_music_screen=delete_music_screen,
        release_unowned_session_guard=release_unowned_session_guard,
        logger=logger,
    )

    def cancel_music_search(
        chat_id: int | None = None,
        *,
        actor_id: int | None = None,
        shutdown: bool = False,
        wait_timeout: float = 5.0,
        clear_awaiting_clue: bool = False,
    ) -> bool | None:
        return music_cancellation_workflow.cancel(
            chat_id,
            actor_id=actor_id,
            shutdown=shutdown,
            wait_timeout=wait_timeout,
            clear_awaiting_clue=clear_awaiting_clue,
        )

    cancel_music_search.begin_shutdown = music_cancellation_workflow.begin_shutdown
    cancel_music_search.wait_for_shutdown = (
        music_cancellation_workflow.wait_for_shutdown
    )

    def clear_search_status(chat_id: int, session: MusicSearchSession) -> None:
        """Remove the temporary search-status message when it is no longer useful."""
        with session.ui_lock:
            message_id = session.status_message_id
            session.status_message_id = None
        if message_id is None:
            return
        try:
            bot.delete_message(chat_id, message_id)
        except Exception as exc:
            if is_message_to_delete_not_found(exc):
                logger.debug(
                    "[MUSIC][UI][SEARCH_STATUS_ALREADY_GONE] "
                    "chat=%s search=%s message_id=%s",
                    chat_id,
                    session.session_id,
                    message_id,
                )
            else:
                logger.warning(
                    "[MUSIC][UI][SEARCH_STATUS_DELETE_FAILED] "
                    "chat=%s search=%s message_id=%s",
                    chat_id,
                    session.session_id,
                    message_id,
                    exc_info=True,
                )
                return
        with session.ui_lock:
            session.ui_message_ids.discard(message_id)

    def music_menu_markup():
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        keyboard.add(
            types.InlineKeyboardButton(
                "Найти и скачать песню", callback_data="music:search"
            ),
            types.InlineKeyboardButton(
                "Получить весь текст песни", callback_data="music:lyrics"
            ),
        )
        return keyboard

    show_lyrics_page = music_ui_runtime.show_lyrics_page

    (
        record_product_metric,
        log_lyrics_event,
        log_user_upload_result,
    ) = build_music_telemetry_callbacks(
        trace_id_getter=trace_id_var.get,
        logger=logger,
        user_logger=user_logger,
    )

    music_result_presenter = build_music_result_presenter(
        bot=bot,
        is_current=is_current,
        filter_unavailable_audio_results=_filter_unavailable_audio_results,
        music_match_marker=_music_match_marker,
        record_product_metric=record_product_metric,
        types_module=types,
        logger=logger,
        user_logger=user_logger,
    )

    def send_session_message(
        chat_id: int,
        session: MusicSearchSession,
        text: str,
        *,
        reply_markup=None,
        parse_mode: str | None = None,
        track_results: bool = False,
        track_status: bool = False,
        track_message: bool = True,
    ):
        return music_result_presenter.send_session_message(
            chat_id,
            session,
            text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            track_results=track_results,
            track_status=track_status,
            track_message=track_message,
        )

    def send_audio_results(
        chat_id: int,
        session: MusicSearchSession,
        results: list[dict],
        *,
        include_new_search: bool = False,
        notice: str | None = None,
    ) -> None:
        music_result_presenter.send_audio_results(
            chat_id,
            session,
            results,
            include_new_search=include_new_search,
            notice=notice,
        )

    def run_lyrics_search(
        chat_id: int,
        session: MusicSearchSession,
        query: str,
    ) -> None:
        music_lyrics_search_workflow.run_lyrics_search(chat_id, session, query)

    activate_awaiting_clue_callback = None

    (
        music_audio_search_workflow,
        music_lyrics_search_workflow,
        music_search_entry_workflow,
    ) = build_music_search_workflows(
        music_service=music_service,
        lyrics_service=lyrics_service,
        request_guard=request_guard,
        bot=bot,
        types_module=types,
        is_shutdown=music_worker_manager.is_shutdown,
        is_current=is_current,
        send_session_message=send_session_message,
        send_audio_results=send_audio_results,
        clean_provider_query_part=clean_provider_query_part,
        record_product_metric=record_product_metric,
        clear_search_status=clear_search_status,
        start_music_worker=start_music_worker,
        set_session_id=set_session_id,
        clear_session_guard=clear_session_guard,
        release_unowned_session_guard=release_unowned_session_guard,
        acquire_music_request=acquire_music_request,
        delete_music_screen=delete_music_screen,
        cancel_music_search=cancel_music_search,
        create_session=create_session,
        run_lyrics_search=run_lyrics_search,
        extract_artist_search_query=extract_artist_search_query,
        clean_music_clue=clean_music_clue,
        is_music_feedback_only=is_music_feedback_only,
        logger=logger,
        user_logger=user_logger,
        awaiting_clue_ttl_seconds=AWAITING_CLUE_TTL_SECONDS,
        defer_until_after_handler=defer_until_after_handler,
        activate_awaiting_clue=lambda chat_id, session, **kwargs: (
            activate_awaiting_clue_callback(chat_id, session, **kwargs)
            if callable(activate_awaiting_clue_callback)
            else None
        ),
    )

    def search_audio(
        chat_id: int,
        session: MusicSearchSession,
        query: str,
        song_candidates: list[dict] | None = None,
        expected: dict | None = None,
    ) -> None:
        music_audio_search_workflow.search_audio(
            chat_id,
            session,
            query,
            song_candidates=song_candidates,
            expected=expected,
        )

    def run_audio_lyrics_search(
        chat_id: int,
        actor_id: int,
        session: MusicSearchSession,
        audio_track: dict,
    ) -> bool:
        """Resolve lyrics for a selected audio result without replacing its list."""
        raw_artist = str(
            audio_track.get("canonical_artist")
            or audio_track.get("display_artist")
            or audio_track.get("artist")
            or ""
        ).strip()
        raw_title = str(
            audio_track.get("canonical_title")
            or audio_track.get("display_title")
            or audio_track.get("title")
            or audio_track.get("filename")
            or audio_track.get("file_name")
            or ""
        ).strip()
        if not raw_title:
            return False
        has_canonical_title = bool(str(audio_track.get("canonical_title") or "").strip())
        if not raw_artist and not has_canonical_title:
            raw_title = raw_title.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            for extension in (".mp3", ".m4a", ".ogg", ".wav", ".flac"):
                if raw_title.casefold().endswith(extension):
                    raw_title = raw_title[: -len(extension)].strip()
                    break
        metadata = sanitize_track_metadata(
            raw_title,
            raw_artist,
            preserve_parsed_artist=not has_canonical_title,
        )
        title = metadata.canonical_title
        artist = metadata.canonical_artist or ""
        if not artist:
            artist = resolve_audio_lyrics_artist_hint(audio_track, session, title) or ""
        find_record = getattr(lyrics_service, "find_lyrics_record", None)
        if not callable(find_record):
            return False

        previous_phase = None
        with session.ui_lock:
            if (
                not is_current(chat_id, session)
                or session.cancel_event.is_set()
                or session.phase not in {"audio_candidates", "completed"}
            ):
                return False
            if session.phase == "completed":
                selected = session.candidates[0] if session.candidates else None
                if not isinstance(selected, dict):
                    return False
                selected_artist = str(
                    selected.get("canonical_artist")
                    or selected.get("artist")
                    or ""
                ).strip()
                selected_title = str(
                    selected.get("canonical_title")
                    or selected.get("title")
                    or ""
                ).strip()
                has_selected_canonical = bool(
                    str(selected.get("canonical_title") or "").strip()
                )
                if raw_artist:
                    selected_matches = (
                        normalize_match_text(
                            sanitize_track_metadata(
                                selected_title,
                                selected_artist,
                                preserve_parsed_artist=not has_selected_canonical,
                            ).canonical_title
                        )
                        == normalize_match_text(metadata.canonical_title)
                        and _artists_compatible(raw_artist, selected_artist)
                    )
                else:
                    selected_metadata = sanitize_track_metadata(
                        selected_title,
                        selected_artist,
                        preserve_parsed_artist=not has_selected_canonical,
                    )
                    selected_matches = (
                        normalize_match_text(selected_metadata.canonical_title)
                        == normalize_match_text(title)
                    )
                if not selected_matches:
                    return False
            previous_phase = session.phase
            session.phase = "lyrics_search"

        scope_key = session_key(chat_id, actor_id)
        query = f"{artist} {title}".strip()

        def worker() -> None:
            """Look up and publish only lyrics matching the selected audio identity."""
            try:
                if (
                    not is_current(chat_id, session)
                    or session.cancel_event.is_set()
                    or session.phase != "lyrics_search"
                ):
                    return
                try:
                    find_parameters = inspect.signature(find_record).parameters
                except (TypeError, ValueError):
                    find_parameters = {}
                accepts_find_kwargs = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in find_parameters.values()
                )
                find_kwargs = {
                    "cancel_event": session.cancel_event,
                    "require_lyrics": True,
                }
                if "track_name" in find_parameters or accepts_find_kwargs:
                    find_kwargs["track_name"] = title
                if "artist_name" in find_parameters or accepts_find_kwargs:
                    find_kwargs["artist_name"] = artist or None

                def matches_selected_track(candidate) -> bool:
                    if not isinstance(candidate, dict):
                        return False
                    candidate_artist = str(candidate.get("artistName") or "").strip()
                    candidate_title = str(candidate.get("trackName") or "").strip()
                    candidate_metadata = sanitize_track_metadata(
                        candidate_title,
                        candidate_artist,
                        preserve_parsed_artist=False,
                    )
                    return (
                        normalize_match_text(candidate_metadata.canonical_title)
                        == normalize_match_text(metadata.canonical_title)
                        and (
                            not artist
                            or _artists_compatible(artist, candidate_artist)
                        )
                    )

                record = find_record(query, **find_kwargs)
                if (
                    not matches_selected_track(record)
                    and not session.cancel_event.is_set()
                    and (
                        title != title.replace("ё", "е").replace("Ё", "Е")
                        or artist != artist.replace("ё", "е").replace("Ё", "Е")
                    )
                ):
                    fallback_title = title.replace("ё", "е").replace("Ё", "Е")
                    fallback_artist = artist.replace("ё", "е").replace("Ё", "Е")
                    fallback_query = f"{fallback_artist} {fallback_title}".strip()
                    fallback_kwargs = dict(find_kwargs)
                    if "track_name" in fallback_kwargs:
                        fallback_kwargs["track_name"] = fallback_title
                    if "artist_name" in fallback_kwargs:
                        fallback_kwargs["artist_name"] = fallback_artist or None
                    record = find_record(fallback_query, **fallback_kwargs)
                if (
                    not is_current(chat_id, session)
                    or session.cancel_event.is_set()
                    or session.phase != "lyrics_search"
                ):
                    return
                if isinstance(record, dict):
                    record_artist = str(record.get("artistName") or "").strip()
                    record_title = str(record.get("trackName") or "").strip()
                    record_metadata = sanitize_track_metadata(
                        record_title,
                        record_artist,
                        preserve_parsed_artist=False,
                    )
                    title_matches = (
                        normalize_match_text(record_metadata.canonical_title)
                        == normalize_match_text(metadata.canonical_title)
                    )
                    artist_matches = (
                        not artist or _artists_compatible(artist, record_artist)
                    )
                    plain_lyrics = getattr(lyrics_service, "_plain_lyrics", None)
                    lyrics_available = (
                        bool(str(plain_lyrics(record) or "").strip())
                        if callable(plain_lyrics)
                        else bool(
                            str(
                                record.get("plainLyrics")
                                or record.get("syncedLyrics")
                                or ""
                            ).strip()
                        )
                    )
                    record_id = str(record.get("id") or "").strip()
                    if (
                        title_matches
                        and artist_matches
                        and lyrics_available
                        and record_id
                    ):
                        if deliver_lyrics_record(
                            chat_id,
                            actor_id,
                            scope_key,
                            session,
                            record,
                            "lyrics",
                        ):
                            with session.ui_lock:
                                if (
                                    previous_phase == "audio_candidates"
                                    and session.audio_results
                                    and (
                                        not session.candidates
                                        or str(session.candidates[0].get("id") or "")
                                        != record_id
                                    )
                                ):
                                    session.phase = previous_phase
                            return
                with session.ui_lock:
                    if (
                        not is_current(chat_id, session)
                        or session.cancel_event.is_set()
                        or session.phase != "lyrics_search"
                    ):
                        return
                    session.phase = previous_phase
                send_session_message(
                    chat_id,
                    session,
                    "Не удалось найти подтверждённый текст именно этой версии песни. "
                    "Аудиорезультаты сохранены — можешь выбрать другой вариант.",
                )
                log_lyrics_event(
                    chat_id,
                    actor_id,
                    "lyrics_lookup",
                    "not_found",
                    session=session,
                    reason="no_exact_audio_identity_match",
                )
            except Exception as exc:
                with session.ui_lock:
                    if (
                        is_current(chat_id, session)
                        and not session.cancel_event.is_set()
                        and session.phase == "lyrics_search"
                    ):
                        session.phase = previous_phase
                        send_session_message(
                            chat_id,
                            session,
                            "Не получилось получить текст песни. "
                            "Аудиорезультаты сохранены — попробуй ещё раз позже.",
                        )
                log_lyrics_event(
                    chat_id,
                    actor_id,
                    "lyrics_lookup",
                    "failed",
                    session=session,
                    reason="audio_to_lyrics_lookup_failed",
                    error_type=type(exc).__name__,
                )
                logger.warning(
                    "[MUSIC][RELATED][AUDIO_TO_LYRICS_FAILED] chat=%s session=%s",
                    chat_id,
                    session.session_id,
                    exc_info=True,
                )
            finally:
                with session.ui_lock:
                    if (
                        is_current(chat_id, session)
                        and session.phase == "lyrics_search"
                    ):
                        session.phase = previous_phase

        started = start_music_worker(
            worker,
            name=f"music-audio-to-lyrics-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
        )
        if not started:
            with session.ui_lock:
                if session.phase == "lyrics_search":
                    session.phase = previous_phase
            send_session_message(
                chat_id,
                session,
                "Не удалось запустить поиск текста. Аудиорезультаты остались доступны.",
            )
            return False
        return True

    def deliver_lyrics_record(
        chat_id: int,
        actor_id: int,
        scope_key: tuple[int, int],
        session: MusicSearchSession,
        record: dict,
        mode: str = "lyrics",
        *,
        message_id: int | None = None,
    ) -> bool:
        return music_lyrics_presenter.deliver_lyrics_record(
            chat_id,
            actor_id,
            scope_key,
            session,
            record,
            message_id=message_id,
        )

    def execute_music_search(
        chat_id: int,
        raw_query: str,
        *,
        direct_track: dict[str, str] | None = None,
        actor_id: int | None = None,
        guard_checked: bool = False,
        on_admitted: Callable[[], None] | None = None,
        on_rejected: Callable[[], None] | None = None,
        admission_context=None,
    ) -> None:
        if admission_context is None:
            current_context = get_current_admission_context()
            valid_actor_id = (
                actor_id
                if isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
                else None
            )
            if current_context is not None and (
                current_context.chat_id != chat_id
                or current_context.actor_id != valid_actor_id
            ):
                current_context = None
            admission_context = current_context
        music_search_entry_workflow.execute_music_search(
            chat_id,
            raw_query,
            direct_track=direct_track,
            actor_id=actor_id,
            guard_checked=guard_checked,
            on_admitted=on_admitted,
            on_rejected=on_rejected,
            admission_context=admission_context,
        )

    def find_genius_lyric_candidates(
        query: str,
        session: MusicSearchSession,
    ) -> list[tuple[str, str, str, dict]]:
        return find_verified_genius_lyric_candidates(
            lyrics_service,
            query,
            session,
            format_music_clues_context=format_music_clues_context,
            logger=logger,
        )

    music_explicit_lyrics_workflow = MusicExplicitLyricsWorkflow(
        lyrics_service=lyrics_service,
        session_key=session_key,
        set_session_id=set_session_id,
        is_current=is_current,
        normalise_track_identity=_normalise_track_identity,
        deliver_lyrics_record=deliver_lyrics_record,
        find_genius_lyric_candidates=find_genius_lyric_candidates,
        types_module=types,
        send_session_message=send_session_message,
        log_lyrics_event=log_lyrics_event,
        clear_search_status=clear_search_status,
        start_music_worker=start_music_worker,
        logger=logger,
    )

    def run_explicit_lyrics_search(
        chat_id: int,
        session: MusicSearchSession,
        query: str,
    ) -> None:
        music_explicit_lyrics_workflow.run_explicit_lyrics_search(
            chat_id, session, query
        )

    music_session_feedback = MusicSessionFeedback(
        bot=bot,
        awaiting_clue_ttl_seconds=AWAITING_CLUE_TTL_SECONDS,
        normalise_track_identity=_normalise_track_identity,
    )
    remember_rejected_candidate = music_session_feedback.remember_rejected_candidate

    def activate_awaiting_clue(chat_id, session, *, send_prompt=True):
        """Open both the session deadline and its owner-scoped one-shot clue mode."""
        owner_id = session.owner_id
        if isinstance(owner_id, int) and not isinstance(owner_id, bool) and owner_id > 0:
            pending_key = session_key(chat_id, owner_id)
            if hasattr(music_pending, "set"):
                music_pending.set(
                    pending_key,
                    "clue",
                    ttl_seconds=AWAITING_CLUE_TTL_SECONDS,
                    sliding=False,
                    metadata={"target_session_id": session.session_id},
                )
            else:
                music_pending[pending_key] = "clue"
        music_session_feedback.activate_awaiting_clue(
            chat_id,
            session,
            send_prompt=send_prompt,
        )

    activate_awaiting_clue_callback = activate_awaiting_clue

    (
        music_refinement_workflow,
        music_download_workflow,
        music_download_callback_workflow,
        music_menu_workflow,
    ) = build_music_interaction_workflows(
        bot=bot,
        music_service=music_service,
        ai_service=ai_service,
        lyrics_service=lyrics_service,
        sessions=sessions,
        sessions_lock=sessions_lock,
        session_store=music_session_manager.store,
        music_pending=music_pending,
        session_storage_key=session_storage_key,
        acquire_music_request=acquire_music_request,
        set_session_id=set_session_id,
        is_current=is_current,
        acquire_session_slot=acquire_session_slot,
        music_upload_semaphore=music_upload_semaphore,
        log_user_upload_result=log_user_upload_result,
        filter_unavailable_audio_results=_filter_unavailable_audio_results,
        send_audio_results=send_audio_results,
        send_session_message=send_session_message,
        clear_search_status=clear_search_status,
        delete_music_screen=delete_music_screen,
        build_music_reject_markup=_build_music_reject_markup,
        start_music_worker=start_music_worker,
        config_module=config,
        awaiting_clue_ttl_seconds=AWAITING_CLUE_TTL_SECONDS,
        current_session=current_session,
        record_user_callback=record_user_callback,
        safe_answer_callback_query=safe_answer_callback_query,
        start_download=lambda chat_id, session, index, message_id=None, actor_id=None: (
            music_download_workflow.start_download(
                chat_id, session, index, message_id=message_id, actor_id=actor_id
            )
        ),
        session_key=session_key,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
        get_message_actor_id=get_message_actor_id,
        log_incoming=log_incoming,
        user_logger=user_logger,
        show_music_screen=show_music_screen,
        music_menu_markup=music_menu_markup,
        create_session=create_session,
        clear_session_guard=clear_session_guard,
        system_reply_buttons=SYSTEM_REPLY_BUTTONS,
        looks_like_non_music_request=_looks_like_non_music_request,
        clean_music_clue=clean_music_clue,
        release_unowned_session_guard=release_unowned_session_guard,
        run_explicit_lyrics_search=run_explicit_lyrics_search,
        run_lyrics_search=run_lyrics_search,
        logger=logger,
        remember_rejected_candidate=remember_rejected_candidate,
        activate_awaiting_clue=activate_awaiting_clue,
        search_audio=search_audio,
        is_explicit_music_rejection=_is_explicit_music_rejection,
        detect_session_music_variant=_detect_session_music_variant,
        build_music_variant_query=_build_music_variant_query,
        extract_artist_search_query=extract_artist_search_query,
        is_artist_hint=is_artist_hint,
    )

    def handle_music_refinement(
        chat_id: int,
        user_text: str,
        actor_id: int | None = None,
        on_admitted: Callable[[], None] | None = None,
        *,
        target_session_id: int | None = None,
        admission_context=None,
        guard_checked: bool = False,
    ) -> bool:
        return music_refinement_workflow.handle_music_refinement(
            chat_id,
            user_text,
            actor_id=actor_id,
            on_admitted=on_admitted,
            target_session_id=target_session_id,
            admission_context=admission_context,
            guard_checked=guard_checked,
        )

    def should_receive_user_lyrics(message) -> bool:
        text = getattr(message, "text", None) or ""
        actor_id = get_message_actor_id(message)
        chat = getattr(message, "chat", None)
        if (
            not text
            or text.startswith("/")
            or text in SYSTEM_REPLY_BUTTONS
            or not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
            or chat is None
        ):
            return False
        return music_pending.get((chat.id, actor_id)) == "lyrics"

    restore_lyrics_track = music_ui_runtime.restore_lyrics_track
    handle_stale_lyrics_callback = music_ui_runtime.handle_stale_lyrics_callback

    (
        music_lyrics_presenter,
        music_lyrics_input_workflow,
        music_callback_router,
    ) = build_music_lyrics_workflows(
        bot=bot,
        lyrics_service=lyrics_service,
        music_pending=music_pending,
        ai_service=ai_service,
        split_lyrics_pages=split_lyrics_pages,
        log_lyrics_event=log_lyrics_event,
        store_lyrics_state=_store_lyrics_state,
        show_lyrics_page=show_lyrics_page,
        logger=logger,
        session_key=session_key,
        set_session_id=set_session_id,
        is_current=is_current,
        deliver_lyrics_record=deliver_lyrics_record,
        types_module=types,
        send_session_message=send_session_message,
        clear_search_status=clear_search_status,
        start_music_worker=start_music_worker,
        get_message_actor_id=get_message_actor_id,
        get_active_lyrics_track=_get_active_lyrics_track,
        delete_music_screen=delete_music_screen,
        create_session=create_session,
        run_explicit_lyrics_search=run_explicit_lyrics_search,
        log_incoming=log_incoming,
        user_logger=user_logger,
        get_trace_id=trace_id_var.get,
        max_input_chars=LYRICS_INPUT_MAX_CHARS,
        safe_answer_callback_query=safe_answer_callback_query,
        prune_music_ui_state=_prune_music_ui_state,
        sessions_lock=sessions_lock,
        session_store=music_session_manager.store,
        sessions=sessions,
        session_storage_key=session_storage_key,
        music_ui_messages=music_ui_messages,
        music_ui_states=music_ui_states,
        music_ui_access=music_ui_access,
        current_session=current_session,
        cancel_session_if_current=cancel_session_if_current,
        record_user_callback=record_user_callback,
        mode_logger=mode_logger,
        remember_rejected_candidate=remember_rejected_candidate,
        activate_awaiting_clue=activate_awaiting_clue,
        restore_lyrics_track=restore_lyrics_track,
        handle_stale_lyrics_callback=handle_stale_lyrics_callback,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
        acquire_music_request=acquire_music_request,
        clean_provider_query_part=clean_provider_query_part,
        release_unowned_session_guard=release_unowned_session_guard,
        search_audio=search_audio,
        show_music_screen=show_music_screen,
        music_menu_markup=music_menu_markup,
        music_prompts=MUSIC_PROMPTS,
        run_audio_lyrics_search=run_audio_lyrics_search,
        send_audio_results=send_audio_results,
    )

    register_music_routes(
        bot=bot,
        ai_service=ai_service,
        music_pending=music_pending,
        cancel_popular_search=cancel_popular_search,
        music_callback_router=music_callback_router,
        music_download_callback_workflow=music_download_callback_workflow,
        music_menu_workflow=music_menu_workflow,
        music_lyrics_input_workflow=music_lyrics_input_workflow,
        should_receive_user_lyrics=should_receive_user_lyrics,
        get_message_actor_id=get_message_actor_id,
        session_key=session_key,
        cancel_music_search=cancel_music_search,
        delete_music_screen=delete_music_screen,
        user_logger=user_logger,
        log_incoming=log_incoming,
        music_button_aliases=MUSIC_BUTTON_ALIASES,
        build_main_keyboard=build_main_keyboard,
    )

    def route_media_input(message, user_text, mode_state, admission_context=None, on_admitted=None):
        """Route recognized media text through the exact active FSM generation."""
        actor_id = get_message_actor_id(message)
        chat = getattr(message, "chat", None)
        if (
            chat is None
            or not isinstance(actor_id, int)
            or isinstance(actor_id, bool)
            or actor_id <= 0
            or mode_state is None
            or mode_state.mode not in {"search", "clue", "lyrics"}
        ):
            return False

        if (
            is_gibberish_or_spam_input(user_text)
            and parse_direct_music_url(user_text) is None
        ):
            bot.send_message(
                chat.id,
                "Напиши название трека или имя исполнителя буквами.",
            )
            return True, False

        scope_key = session_key(chat.id, actor_id)
        current_mode = music_pending.peek_state(scope_key)
        if (
            current_mode is None
            or current_mode.session_id != mode_state.session_id
        ):
            return True, False

        if is_keyboard_spam_input(user_text):
            claimed_state = music_pending.consume_state(
                scope_key,
                expected_session_id=mode_state.session_id,
            )
            if claimed_state is None:
                return False
            execute_music_search(
                chat.id,
                user_text,
                actor_id=actor_id,
                guard_checked=admission_context is not None,
                on_admitted=on_admitted,
                admission_context=admission_context,
            )
            return True, bool(
                admission_context is not None
                and admission_context.transferred_to_background
            )

        if mode_state.mode == "lyrics":
            import copy

            routed_message = copy.copy(message)
            routed_message.text = user_text
            music_lyrics_input_workflow.receive(
                routed_message,
                expected_session_id=mode_state.session_id,
            )
            return True, False

        claimed_state = music_pending.consume_state(
            scope_key,
            expected_session_id=mode_state.session_id,
        )
        if claimed_state is None:
            return False

        if claimed_state.mode == "search":
            execute_music_search(
                chat.id,
                user_text,
                actor_id=actor_id,
                guard_checked=admission_context is not None,
                on_admitted=on_admitted,
                admission_context=admission_context,
            )
            return True, bool(
                admission_context is not None
                and admission_context.transferred_to_background
            )

        if claimed_state.mode == "clue":
            target_session_id = claimed_state.metadata.get("target_session_id")
            return _route_music_refinement(
                handle_music_refinement,
                chat.id,
                user_text,
                actor_id=actor_id,
                target_session_id=target_session_id,
                admission_context=admission_context,
                guard_checked=admission_context is not None,
                on_admitted=on_admitted,
            )

    execute_music_search.route_media_input = route_media_input

    return execute_music_search, handle_music_refinement, cancel_music_search

# Preserve the public callable's historical module identity.
