"""Download, upload and cleanup workflow for selected music candidates."""

from __future__ import annotations

import logging
from collections.abc import Callable

from music.presentation.telegram.music_download_execution import (
    MusicDownloadExecutionMixin,
)
from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.session_store import SessionStore


class MusicDownloadWorkflow(MusicDownloadExecutionMixin):
    """Own the selected-track download/upload lifecycle and its cleanup."""

    def __init__(
        self,
        *,
        bot,
        music_service,
        ai_service,
        sessions: dict[tuple[int, int], MusicSearchSession],
        sessions_lock,
        session_store=None,
        session_storage_key: Callable[[int, MusicSearchSession], tuple[int, int]],
        acquire_music_request: Callable[..., tuple[object, bool]],
        clear_session_guard: Callable[[MusicSearchSession], None] | None = None,
        set_session_id: Callable[[int], None],
        is_current: Callable[[int, MusicSearchSession], bool],
        acquire_session_slot: Callable[..., bool],
        music_upload_semaphore,
        log_user_upload_result: Callable[..., None],
        filter_unavailable_audio_results: Callable[
            [MusicSearchSession, list[dict]], list[dict]
        ],
        send_audio_results: Callable[..., None],
        send_session_message: Callable[..., object],
        clear_search_status: Callable[[int, MusicSearchSession], None],
        delete_music_screen: Callable[..., None],
        build_music_reject_markup: Callable[[MusicSearchSession], object],
        start_music_worker: Callable[..., bool],
        config_module,
        awaiting_clue_ttl_seconds: float,
        logger: logging.Logger,
        activate_awaiting_clue: Callable[..., None] | None = None,
        lyrics_service=None,
    ) -> None:
        self._bot = bot
        self._music_service = music_service
        self._lyrics_service = lyrics_service
        self._ai_service = ai_service
        self._sessions = sessions
        self._sessions_lock = sessions_lock
        if session_store is None:
            session_store = SessionStore(
                session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0)
            )
            session_store.sessions = sessions
            session_store.lock = sessions_lock
        self._session_store = session_store
        self._session_storage_key = session_storage_key
        self._acquire_music_request = acquire_music_request
        self._clear_session_guard = clear_session_guard or (lambda _session: None)
        self._set_session_id = set_session_id
        self._is_current = is_current
        self._acquire_session_slot = acquire_session_slot
        self._music_upload_semaphore = music_upload_semaphore
        self._log_user_upload_result = log_user_upload_result
        self._filter_unavailable_audio_results = filter_unavailable_audio_results
        self._send_audio_results = send_audio_results
        self._send_session_message = send_session_message
        self._clear_search_status = clear_search_status
        self._delete_music_screen = delete_music_screen
        self._build_music_reject_markup = build_music_reject_markup
        self._start_music_worker = start_music_worker
        self._config = config_module
        self._awaiting_clue_ttl_seconds = awaiting_clue_ttl_seconds
        self._logger = logger
        self._activate_awaiting_clue = activate_awaiting_clue

    def start_download(
        self,
        chat_id: int,
        session: MusicSearchSession,
        index: int,
        message_id: int | None = None,
        actor_id: int | None = None,
    ) -> None:
        """Download and send a selected or automatically ranked audio result."""
        # Claim this session's single download slot before doing any guard
        # or queue work. Duplicate Telegram callbacks must not enqueue a second
        # upload for the same selected track.
        attempt_token = self._session_store.transition(
            chat_id,
            session,
            "audio_candidates",
            "download_queued",
            expected_message_id=message_id,
            require_message_match=message_id is not None,
        )
        if attempt_token is None:
            return
        with self._sessions_lock:
            if not 0 <= index < len(session.audio_results):
                self._session_store.rollback_transition(
                    chat_id,
                    session,
                    attempt_token=attempt_token,
                    expected_phase="download_queued",
                    restore_phase="audio_candidates",
                )
                return
            track = session.audio_results[index]

        try:
            guard_id, allowed = self._acquire_music_request(
                chat_id, actor_id, 0, count_search=False
            )
        except Exception:
            self._logger.exception(
                "[MUSIC][DOWNLOAD][GUARD_ADMISSION_FAILED] chat=%s search=%s",
                chat_id,
                session.session_id,
            )
            restore_results = False
            with self._sessions_lock:
                if (
                    self._sessions.get(self._session_storage_key(chat_id, session))
                    is session
                    and not session.cancel_event.is_set()
                    and session.phase == "download_queued"
                ):
                    restore_results = self._session_store.rollback_transition(
                        chat_id,
                        session,
                        attempt_token=attempt_token,
                        expected_phase="download_queued",
                        restore_phase="audio_candidates",
                    )
            if restore_results:
                try:
                    self._send_audio_results(
                        chat_id,
                        session,
                        list(session.audio_results),
                        include_new_search=bool(session.unavailable_sources),
                    )
                except Exception:
                    self._logger.exception(
                        "[MUSIC][DOWNLOAD][GUARD_ADMISSION_RESTORE_FAILED] "
                        "chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
            return

        if not allowed:
            restore_results = False
            with self._sessions_lock:
                if (
                    self._sessions.get(self._session_storage_key(chat_id, session))
                    is session
                    and not session.cancel_event.is_set()
                    and session.phase == "download_queued"
                ):
                    restore_results = self._session_store.rollback_transition(
                        chat_id,
                        session,
                        attempt_token=attempt_token,
                        expected_phase="download_queued",
                        restore_phase="audio_candidates",
                    )
            if restore_results:
                try:
                    self._send_audio_results(
                        chat_id,
                        session,
                        list(session.audio_results),
                        include_new_search=bool(session.unavailable_sources),
                    )
                except Exception:
                    self._logger.exception(
                        "[MUSIC][DOWNLOAD][GUARD_REJECTED_RESTORE_FAILED] "
                        "chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
            return

        release_guard = False
        with self._sessions_lock:
            if (
                self._sessions.get(self._session_storage_key(chat_id, session))
                is not session
                or session.cancel_event.is_set()
                or session.phase != "download_queued"
            ):
                release_guard = True
            else:
                downloading_token = self._session_store.transition(
                    chat_id,
                    session,
                    "download_queued",
                    "downloading",
                )
                if downloading_token is None:
                    release_guard = True
                else:
                    session.guard_user_id = guard_id
                    # Download admission counts rate limits only; it does not
                    # reserve RequestGuard concurrency (MusicTaskQueue owns that).
        if release_guard:
            session.guard_user_id = guard_id
            self._clear_session_guard(session)
            return

        self._set_session_id(session.session_id)
        self._logger.info(
            "[MUSIC][TRACK][SELECTED] trace_id=%s chat=%s user=%s search=%s "
            "index=%s title=%r artist=%r source=%s confidence=%s "
            "identity_status=%s version_type=%s duration=%s",
            session.trace_id,
            chat_id,
            session.owner_id,
            session.session_id,
            index + 1,
            track.get("title", "Без названия"),
            track.get("artist", "Неизвестный исполнитель"),
            track.get("source", "unknown"),
            track.get("match_confidence", track.get("confidence", "unknown")),
            track.get("identity_status", "unknown"),
            track.get("version_type", "original_or_unspecified"),
            track.get("duration", "unknown"),
        )

        def do_download() -> None:
            self._execute_download(chat_id, session, track, message_id, actor_id)

        def restore_after_worker_start_failure() -> None:
            """Restore selected results if the queue accepted but no worker started."""
            restore_results = False
            with self._sessions_lock:
                if (
                    self._sessions.get(self._session_storage_key(chat_id, session))
                    is session
                    and not session.cancel_event.is_set()
                ):
                    restore_results = self._session_store.rollback_transition(
                        chat_id,
                        session,
                        attempt_token=downloading_token,
                        expected_phase="downloading",
                        restore_phase="audio_candidates",
                    )
            if restore_results:
                self._send_audio_results(
                    chat_id,
                    session,
                    list(session.audio_results),
                    include_new_search=bool(session.unavailable_sources),
                )

        queued = self._start_music_worker(
            do_download,
            name=f"music-download-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
            on_start_failure=restore_after_worker_start_failure,
        )
        if queued and message_id is not None:
            # Serialize the status edit with startup-failure recovery. Otherwise
            # a late "preparing" edit can overwrite the restored result keyboard.
            with session.ui_lock:
                with self._sessions_lock:
                    should_edit_status = (
                        self._sessions.get(self._session_storage_key(chat_id, session))
                        is session
                        and not session.cancel_event.is_set()
                        and session.phase in {"download_queued", "downloading"}
                        and session.results_message_id == message_id
                    )
                if should_edit_status:
                    try:
                        self._bot.edit_message_text(
                            "Готовим выбранный трек...",
                            chat_id,
                            message_id,
                            reply_markup=None,
                        )
                    except Exception:
                        self._logger.debug(
                            "Не удалось изменить сообщение с результатами поиска.",
                            exc_info=True,
                        )

        if not queued:
            restore_results = False
            with self._sessions_lock:
                if (
                    self._sessions.get(self._session_storage_key(chat_id, session))
                    is session
                    and not session.cancel_event.is_set()
                    and session.phase in {"download_queued", "downloading"}
                ):
                    restore_results = self._session_store.rollback_transition(
                        chat_id,
                        session,
                        attempt_token=downloading_token,
                        expected_phase="downloading",
                        restore_phase="audio_candidates",
                    )
            if restore_results:
                try:
                    self._send_audio_results(
                        chat_id,
                        session,
                        list(session.audio_results),
                        include_new_search=bool(session.unavailable_sources),
                    )
                except Exception:
                    self._logger.exception(
                        "[MUSIC][DOWNLOAD][QUEUE_REJECTED_RESTORE_FAILED] "
                        "chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
