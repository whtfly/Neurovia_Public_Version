"""Session-aware audio search workflow used by Telegram presentation."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession


class MusicAudioSearchWorkflow:
    """Run provider search and publish results for one owned session."""

    def __init__(
        self,
        *,
        music_service,
        is_current: Callable[[int, MusicSearchSession], bool],
        send_session_message: Callable[..., object],
        send_audio_results: Callable[..., None],
        clean_provider_query_part: Callable[[object], str],
        is_noisy_lyric_candidate: Callable[[dict], bool],
        query_matches_candidate_identity: Callable[[str, dict], bool],
        record_product_metric: Callable[..., None],
        clear_search_status: Callable[[int, MusicSearchSession], None],
        start_music_worker: Callable[..., bool],
        set_session_id: Callable[[int], None],
        awaiting_clue_ttl_seconds: float,
        logger: logging.Logger,
        user_logger: logging.Logger,
    ) -> None:
        self._music_service = music_service
        self._is_current = is_current
        self._send_session_message = send_session_message
        self._send_audio_results = send_audio_results
        self._clean_provider_query_part = clean_provider_query_part
        self._is_noisy_lyric_candidate = is_noisy_lyric_candidate
        self._query_matches_candidate_identity = query_matches_candidate_identity
        self._record_product_metric = record_product_metric
        self._clear_search_status = clear_search_status
        self._start_music_worker = start_music_worker
        self._set_session_id = set_session_id
        self._awaiting_clue_ttl_seconds = awaiting_clue_ttl_seconds
        self._logger = logger
        self._user_logger = user_logger

    def _record_search_metric(
        self,
        session: MusicSearchSession,
        *,
        is_error: bool,
    ) -> None:
        """Record one metric without allowing telemetry to replace a user outcome."""
        if session.search_metric_recorded:
            return
        try:
            self._record_product_metric(
                "music_search",
                is_error=is_error,
                actor_id=session.owner_id,
            )
        except Exception:
            self._logger.warning(
                "[MUSIC][METRIC][RECORD_FAILED] search=%s",
                session.session_id,
                exc_info=True,
            )
        finally:
            session.search_metric_recorded = True

    def _clear_search_status_safely(
        self,
        chat_id: int,
        session: MusicSearchSession,
    ) -> None:
        """Keep status-message cleanup failures from changing a terminal outcome."""
        try:
            self._clear_search_status(chat_id, session)
        except Exception:
            self._logger.warning(
                "[MUSIC][SESSION][STATUS_CLEANUP_FAILED] chat=%s search=%s",
                chat_id,
                session.session_id,
                exc_info=True,
            )

    def search_audio(
        self,
        chat_id: int,
        session: MusicSearchSession,
        query: str,
        song_candidates: list[dict] | None = None,
        expected: dict | None = None,
        lyric_query: bool = False,
        _inline: bool = False,
    ) -> None:
        """Search YouTube and SoundCloud without losing the active session."""
        session.phase = "audio_search"
        expected_context = expected
        self._set_session_id(session.session_id)
        self._logger.info(
            "Начат поиск аудио. Чат: %s, поиск: %s.",
            chat_id,
            session.session_id,
        )

        def worker() -> None:
            terminal_message_attempted = False

            def call_provider_search(method, *args, **kwargs):
                try:
                    parameters = inspect.signature(method).parameters
                except (TypeError, ValueError):
                    parameters = {}
                accepts_kwargs = any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in parameters.values()
                )
                call_kwargs = {}
                if "cancel_event" in parameters or accepts_kwargs:
                    call_kwargs["cancel_event"] = session.cancel_event
                for key, value in kwargs.items():
                    if key in parameters or accepts_kwargs:
                        call_kwargs[key] = value
                return method(*args, **call_kwargs)

            try:
                if (
                    not self._is_current(chat_id, session)
                    or session.cancel_event.is_set()
                    or session.phase != "audio_search"
                ):
                    return

                provider_search_started = time.perf_counter()
                search_kind = "candidates" if song_candidates else "query"

                def notify_extended_search() -> None:
                    # Serialize the phase check and publication with terminal
                    # transitions. Otherwise a callback can pass the check,
                    # pause, and publish stale progress after the final message.
                    with session.ui_lock:
                        if (
                            not self._is_current(chat_id, session)
                            or session.cancel_event.is_set()
                            or session.phase != "audio_search"
                        ):
                            return
                        try:
                            self._send_session_message(
                                chat_id,
                                session,
                                "Проверяю дополнительные варианты аудиозаписи. Это может занять немного больше времени.",
                                track_status=True,
                            )
                        except Exception:
                            # Progress UI is best-effort; a Telegram edit/send
                            # failure must not abort provider discovery or cause
                            # a second terminal error message.
                            self._logger.warning(
                                "[MUSIC][UI][PROGRESS_UPDATE_FAILED] chat=%s search=%s",
                                chat_id,
                                session.session_id,
                                exc_info=True,
                            )

                used_parallel_fallback = False
                if song_candidates:
                    # Prefer the legacy list API so existing integrations and
                    # monkeypatched callers keep observing the established contract.
                    # Use the typed wrapper only when the legacy method is unavailable.
                    fallback_search_method = getattr(
                        self._music_service, "search_candidates_with_fallback", None
                    )
                    if not callable(fallback_search_method):
                        fallback_search_method = getattr(
                            self._music_service,
                            "search_candidates_with_fallback_result",
                            None,
                        )
                    if (
                        len(song_candidates) == 1
                        or self._is_noisy_lyric_candidate(song_candidates[0])
                    ) and callable(fallback_search_method):
                        try:
                            fallback_parameters = inspect.signature(
                                fallback_search_method
                            ).parameters
                        except (TypeError, ValueError):
                            fallback_parameters = {}
                        fallback_kwargs = {"max_results": 5}
                        if "cancel_event" in fallback_parameters:
                            fallback_kwargs["cancel_event"] = session.cancel_event
                        if "progress_callback" in fallback_parameters:
                            fallback_kwargs["progress_callback"] = (
                                notify_extended_search
                            )
                        fallback_value = fallback_search_method(
                            song_candidates[:5], query, **fallback_kwargs
                        )
                        if hasattr(fallback_value, "primary") and hasattr(
                            fallback_value, "alternatives"
                        ):
                            results = (
                                list(
                                    fallback_value.primary + fallback_value.alternatives
                                )
                                or None
                            )
                        else:
                            results = fallback_value
                        used_parallel_fallback = True
                    else:
                        search_method = getattr(
                            self._music_service, "search_candidates_result", None
                        )
                        if not callable(search_method):
                            search_method = getattr(
                                self._music_service, "search_candidates", None
                            )
                    if not used_parallel_fallback and search_method is None:
                        results = []
                        for song in song_candidates[:5]:
                            query_for_song = (
                                f"{self._clean_provider_query_part(song['artist'])} "
                                f"{self._clean_provider_query_part(song['title'])}"
                            ).strip()
                            found = (
                                call_provider_search(
                                    self._music_service.search,
                                    query_for_song,
                                )
                                or []
                            )
                            results.extend(found)
                            if len(results) >= 5:
                                break
                        results = results[:5] or None
                    elif not used_parallel_fallback:
                        try:
                            parameters = inspect.signature(search_method).parameters
                        except (TypeError, ValueError):
                            parameters = {}
                        search_kwargs = {"max_results": 5}
                        if "cancel_event" in parameters:
                            search_kwargs["cancel_event"] = session.cancel_event
                        if "progress_callback" in parameters:
                            search_kwargs["progress_callback"] = notify_extended_search
                        search_value = search_method(
                            song_candidates[:5],
                            **search_kwargs,
                        )
                        if hasattr(search_value, "primary") and hasattr(
                            search_value, "alternatives"
                        ):
                            results = (
                                list(search_value.primary + search_value.alternatives)
                                or None
                            )
                        else:
                            results = search_value

                    # Raw lyric fragments are not audio-search queries: a
                    # provider may return an unrelated popular track for them.
                    # Retry only when the original input itself identifies one
                    # of the verified artist/title candidates.
                    fallback_candidate = next(
                        (
                            song
                            for song in song_candidates[:5]
                            if self._query_matches_candidate_identity(query, song)
                        ),
                        None,
                    )
                    if (
                        not used_parallel_fallback
                        and not results
                        and fallback_candidate is not None
                        and not session.cancel_event.is_set()
                        and self._is_current(chat_id, session)
                    ):
                        # Raw lyric fragments are not audio identities. Only
                        # retry directly when the input independently identifies
                        # one of the resolved Genius/LRCLIB track candidates.
                        self._logger.info(
                            "[MUSIC][CANDIDATES][DIRECT_FALLBACK] chat=%s search=%s query_len=%s",
                            chat_id,
                            session.session_id,
                            len(query),
                        )
                        direct_method = getattr(self._music_service, "search", None)
                        if not callable(direct_method):
                            direct_method = getattr(
                                self._music_service, "search_tracks", None
                            )
                        if callable(direct_method):
                            results = call_provider_search(
                                direct_method,
                                query,
                                expected=fallback_candidate,
                            )
                else:
                    expected_candidate = expected_context or (
                        session.candidates[0]
                        if session.candidates
                        and isinstance(session.candidates[0], dict)
                        else None
                    )
                    if lyric_query:
                        # A raw lyric fragment is not an artist/title identity.
                        # DirectAudioSearch keeps such hits explicitly uncertain;
                        # the ordinary MusicSearch path must not promote relevance
                        # into a confirmed identity.
                        search_method = getattr(
                            self._music_service, "search_with_discovery", None
                        )
                        if callable(search_method):
                            results = call_provider_search(
                                search_method,
                                query,
                                lyric_query=True,
                                progress_callback=notify_extended_search,
                            )
                        else:
                            # Older injected MusicService implementations may
                            # expose only the legacy list search API. Keep that
                            # integration usable; results remain user-selectable
                            # and are never downloaded automatically.
                            legacy_search = getattr(self._music_service, "search", None)
                            if callable(legacy_search):
                                self._logger.debug(
                                    "[MUSIC][AUDIO][LEGACY_DISCOVERY_FALLBACK] "
                                    "chat=%s search=%s",
                                    chat_id,
                                    session.session_id,
                                )
                                results = call_provider_search(legacy_search, query)
                            else:
                                results = None
                    else:
                        search_method = getattr(self._music_service, "search", None)
                        if search_method is None:
                            search_method = getattr(
                                self._music_service, "search_tracks"
                            )
                        results = call_provider_search(
                            search_method,
                            query,
                            progress_callback=notify_extended_search,
                            **(
                                {"expected": expected_candidate}
                                if expected_candidate
                                else {}
                            ),
                        )

                self._logger.info(
                    "[PERF] music.audio_search.completed | kind=%s duration_ms=%.1f results=%s",
                    search_kind,
                    (time.perf_counter() - provider_search_started) * 1000,
                    len(results or []),
                )

                if (
                    not self._is_current(chat_id, session)
                    or session.cancel_event.is_set()
                    or session.phase != "audio_search"
                ):
                    return

                if not results:
                    self._record_search_metric(session, is_error=True)
                    self._logger.info(
                        "[MUSIC][SESSION][NO_RESULTS] stage=audio chat=%s search=%s query_len=%s",
                        chat_id,
                        session.session_id,
                        len(query),
                    )
                    # Close the progress-notification window before publishing
                    # the terminal outcome. A delayed provider callback must not
                    # resurrect the "extended search" status after this point.
                    no_results_text = (
                        "Не получилось найти подходящую аудиозапись. "
                        "Попробуй уточнить название и исполнителя или прислать "
                        "другую строчку из песни."
                    )
                    with session.ui_lock:
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + self._awaiting_clue_ttl_seconds
                        )
                        terminal_message_attempted = True
                        try:
                            send_parameters = inspect.signature(
                                self._send_audio_results
                            ).parameters
                        except (TypeError, ValueError):
                            send_parameters = {}
                        accepts_kwargs = any(
                            parameter.kind is inspect.Parameter.VAR_KEYWORD
                            for parameter in send_parameters.values()
                        )
                        send_kwargs = (
                            {"notice": no_results_text}
                            if (
                                not session.unavailable_sources
                                and ("notice" in send_parameters or accepts_kwargs)
                            )
                            else {}
                        )
                        # Reuse the result presenter for the empty outcome so it
                        # removes an obsolete lyric-selection keyboard before
                        # publishing the terminal no-results message.
                        self._send_audio_results(
                            chat_id,
                            session,
                            [],
                            **send_kwargs,
                        )
                        if session.unavailable_sources:
                            session.phase = "audio_candidates"
                            session.awaiting_clue_expires_at = None
                        else:
                            session.phase = "awaiting_clue"
                            session.awaiting_clue_expires_at = (
                                time.monotonic() + self._awaiting_clue_ttl_seconds
                            )
                    # The result presenter owns the single terminal publication
                    # log; do not emit a duplicate OUT/NO_RESULTS_SHOWN record here.
                    self._clear_search_status_safely(chat_id, session)
                    return

                # Close the progress window before publishing the final results.
                with session.ui_lock:
                    session.phase = "finalizing"
                    # Never download automatically: show up to five options and
                    # wait for the user's explicit selection.
                    terminal_message_attempted = True
                    self._send_audio_results(chat_id, session, results[:5])
                    if session.phase == "finalizing":
                        if not session.audio_results:
                            session.audio_results = list(results[:5])
                        session.phase = (
                            "audio_candidates"
                            if session.audio_results
                            else "awaiting_clue"
                        )
                        if session.phase == "awaiting_clue":
                            session.awaiting_clue_expires_at = (
                                time.monotonic() + self._awaiting_clue_ttl_seconds
                            )
                    if (
                        session.phase == "completed"
                        and not session.audio_results
                        and not session.unavailable_sources
                    ):
                        # The presenter may filter every raw candidate. Keep
                        # this no-results outcome refinable like an empty search.
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + self._awaiting_clue_ttl_seconds
                        )
                # The initial "searching" status is no longer useful once the
                # result keyboard has been published; remove it on success too.
                self._clear_search_status_safely(chat_id, session)

            except Exception:
                if terminal_message_attempted:
                    self._logger.exception(
                        "[MUSIC][AUDIO][TERMINAL_DELIVERY_UNCERTAIN] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    if (
                        session.phase in {"finalizing", "completed", "audio_candidates"}
                        and not session.audio_results
                    ):
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + self._awaiting_clue_ttl_seconds
                        )
                    self._clear_search_status_safely(chat_id, session)
                    return
                if (
                    self._is_current(chat_id, session)
                    and not session.cancel_event.is_set()
                    and session.phase == "audio_search"
                ):
                    self._record_search_metric(session, is_error=True)
                if (
                    self._is_current(chat_id, session)
                    and session.phase == "audio_search"
                ):
                    self._logger.exception(
                        "[MUSIC][AUDIO][ERROR] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    with session.ui_lock:
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + self._awaiting_clue_ttl_seconds
                        )
                        sent_message = self._send_session_message(
                            chat_id,
                            session,
                            "Поиск временно не сработал. Попробуй ещё раз немного позже.",
                            track_results=True,
                        )
                    if sent_message is None:
                        return
                    self._clear_search_status_safely(chat_id, session)
                    self._logger.info(
                        "[MUSIC][SESSION][ERROR_SHOWN] chat=%s search=%s elapsed_ms=%.1f message_id=%s",
                        chat_id,
                        session.session_id,
                        (time.perf_counter() - session.started_at) * 1000,
                        getattr(sent_message, "message_id", "unknown"),
                    )

        if _inline:
            # Lyrics discovery already owns a MusicTaskQueue worker. Running
            # the continuation here avoids a second admission/queue cycle.
            worker()
            return

        def restore_after_worker_start_failure() -> None:
            """Publish a recoverable outcome when the queue cannot start a worker."""
            if not self._is_current(chat_id, session) or session.cancel_event.is_set():
                return
            owner_id = session.owner_id
            can_resume = (
                isinstance(owner_id, int)
                and not isinstance(owner_id, bool)
                and owner_id > 0
            )
            with session.ui_lock:
                if session.phase != "audio_search":
                    return
                if can_resume:
                    session.phase = "awaiting_clue"
                    session.awaiting_clue_expires_at = (
                        time.monotonic() + self._awaiting_clue_ttl_seconds
                    )
                    message = (
                        "Не удалось запустить поиск аудио. "
                        "Попробуй ещё раз немного позже."
                    )
                else:
                    session.phase = "completed"
                    message = (
                        "Не удалось запустить поиск аудио. Повтори запрос "
                        "от личного аккаунта, чтобы продолжить."
                    )
                self._record_search_metric(session, is_error=True)
                self._send_session_message(
                    chat_id,
                    session,
                    message,
                    track_results=True,
                )
            self._clear_search_status_safely(chat_id, session)

        started = self._start_music_worker(
            worker,
            name=f"music-audio-search-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
            on_start_failure=restore_after_worker_start_failure,
        )
        if not started and self._is_current(chat_id, session):
            # Queue rejection means no worker will own this session. Do not
            # leave it in audio_search with a stale status message.
            session.phase = "completed"
            self._clear_search_status_safely(chat_id, session)
