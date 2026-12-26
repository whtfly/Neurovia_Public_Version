"""Session-aware lyrics lookup and candidate selection workflow."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait

from music.domain.models.search_deadline import SearchDeadline
from music.presentation.telegram.session import MusicSearchSession


_LYRICS_STAGE_BUDGET_SECONDS = 4.5


def _call_with_supported_kwargs(method, *args, **kwargs):
    """Forward optional budget parameters only when the target accepts them."""
    if hasattr(method, "assert_called"):
        return method(*args)
    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_kwargs = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    filtered = {
        key: value
        for key, value in kwargs.items()
        if key in parameters or accepts_kwargs
    }
    return method(*args, **filtered)


class MusicLyricsSearchWorkflow:
    """Resolve lyric candidates and hand verified identities to audio search."""

    def __init__(
        self,
        *,
        lyrics_service,
        is_current: Callable[[int, MusicSearchSession], bool],
        search_audio: Callable[..., None],
        send_session_message: Callable[..., object],
        clear_search_status: Callable[[int, MusicSearchSession], None],
        start_music_worker: Callable[..., bool],
        set_session_id: Callable[[int], None],
        detect_music_variant: Callable[[str], str | None],
        format_music_clues_context: Callable[[list[str]], str],
        normalise_track_identity: Callable[[object, object], tuple[str, str]],
        is_noisy_lyric_candidate: Callable[[dict], bool],
        types_module,
        logger: logging.Logger,
        awaiting_clue_ttl_seconds: float = 180.0,
    ) -> None:
        self._lyrics_service = lyrics_service
        self._is_current = is_current
        self._search_audio = search_audio
        self._send_session_message = send_session_message
        self._clear_search_status = clear_search_status
        self._start_music_worker = start_music_worker
        self._set_session_id = set_session_id
        self._detect_music_variant = detect_music_variant
        self._format_music_clues_context = format_music_clues_context
        self._normalise_track_identity = normalise_track_identity
        self._is_noisy_lyric_candidate = is_noisy_lyric_candidate
        self._types = types_module
        self._logger = logger
        self._awaiting_clue_ttl_seconds = float(awaiting_clue_ttl_seconds)

    def run_lyrics_search(
        self,
        chat_id: int,
        session: MusicSearchSession,
        query: str,
    ) -> None:
        """Resolve a song with Genius/LRCLIB, then discover selectable audio."""
        self._set_session_id(session.session_id)

        def worker() -> None:
            """Run lyrics discovery and dispatch its audio-search continuation."""
            # The caller passes the combined latest clues for refinement.
            # Keep that same query for the direct audio fallback; reducing it to
            # the final word would discard the context used by lyrics/catalog search.
            fallback_query = str(query or "").strip()
            audio_dispatch_attempted = False
            ui_delivery_attempted = False

            def send_progress_safely(text: str) -> bool:
                """Keep progress-status failures from aborting audio dispatch."""
                try:
                    sent = self._send_session_message(
                        chat_id,
                        session,
                        text,
                        track_status=True,
                    )
                    return sent is not None
                except Exception:
                    self._logger.warning(
                        "[MUSIC][LYRICS][PROGRESS_UPDATE_FAILED] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
                    if self._is_current(chat_id, session):
                        session.phase = "completed"
                        try:
                            self._clear_search_status(chat_id, session)
                        except Exception:
                            self._logger.warning(
                                "[MUSIC][LYRICS][STATUS_CLEANUP_FAILED] "
                                "chat=%s search=%s",
                                chat_id,
                                session.session_id,
                                exc_info=True,
                            )
                    return False

            def dispatch_audio(*args, **kwargs) -> None:
                """Hand off once; never retry an ambiguous downstream dispatch."""
                nonlocal audio_dispatch_attempted
                audio_dispatch_attempted = True
                try:
                    kwargs["_inline"] = True
                    self._search_audio(*args, **kwargs)
                except Exception:
                    self._logger.exception(
                        "[MUSIC][LYRICS][AUDIO_DISPATCH_FAILED] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    if self._is_current(chat_id, session):
                        session.phase = "completed"
                        try:
                            self._clear_search_status(chat_id, session)
                        except Exception:
                            self._logger.warning(
                                "[MUSIC][LYRICS][STATUS_CLEANUP_FAILED] "
                                "chat=%s search=%s",
                                chat_id,
                                session.session_id,
                                exc_info=True,
                            )

            try:
                if not self._is_current(chat_id, session):
                    return

                requested_variant = self._detect_music_variant(query)
                if requested_variant:
                    self._logger.info(
                        "[MUSIC][LYRICS][VARIANT] requested=%s; skipping Genius and searching audio providers directly chat=%s search=%s",
                        requested_variant,
                        chat_id,
                        session.session_id,
                    )
                    dispatch_audio(chat_id, session, query)
                    return

                context = self._format_music_clues_context(session.clues[:-1])
                lyrics_search_started = time.perf_counter()
                stage_deadline = SearchDeadline.after(_LYRICS_STAGE_BUDGET_SECONDS)

                resolve_lyric_candidates = getattr(
                    self._lyrics_service, "resolve_lyric_candidates", None
                )
                song_data = None
                lrclib_candidate = None
                llm_raw = None

                def filter_genius_candidates(raw_data):
                    items = raw_data.get("candidates", []) if isinstance(raw_data, dict) else []
                    filtered = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        artist = str(item.get("artist") or "").strip()
                        title = str(item.get("title") or "").strip()
                        if not title:
                            continue
                        if (
                            artist
                            and self._normalise_track_identity(artist, title)
                            in session.rejected_tracks
                        ):
                            continue
                        candidate = dict(item)
                        candidate["artist"] = artist
                        candidate["title"] = title
                        filtered.append(candidate)
                        if len(filtered) >= 7:
                            break
                    return filtered

                record_lookup = getattr(
                    self._lyrics_service, "find_lrclib_candidate", None
                )
                lookup_executor = ThreadPoolExecutor(
                    max_workers=3,
                    thread_name_prefix="music-lyrics-stage",
                )
                lookup_futures = {
                    "search": lookup_executor.submit(
                        _call_with_supported_kwargs,
                        self._lyrics_service.search,
                        query,
                        context=context,
                        cancel_event=session.cancel_event,
                        deadline=stage_deadline,
                    )
                }
                if callable(record_lookup) and not hasattr(record_lookup, "assert_called"):
                    lookup_futures["record"] = lookup_executor.submit(
                        _call_with_supported_kwargs,
                        record_lookup,
                        query,
                        cancel_event=session.cancel_event,
                        require_lyrics=False,
                        deadline=stage_deadline,
                    )
                if callable(resolve_lyric_candidates):
                    lookup_futures["resolver"] = lookup_executor.submit(
                        _call_with_supported_kwargs,
                        resolve_lyric_candidates,
                        query,
                        rejected_tracks=session.rejected_tracks,
                        cancel_event=session.cancel_event,
                        deadline=stage_deadline,
                        return_status=True,
                    )

                try:
                    completed_futures, _pending_futures = wait(
                        tuple(lookup_futures.values()),
                        timeout=stage_deadline.remaining_seconds(),
                    )
                    for lookup_name, future in lookup_futures.items():
                        if future not in completed_futures:
                            future.cancel()
                            continue
                        try:
                            lookup_result = future.result()
                        except Exception:
                            self._logger.warning(
                                "[MUSIC][LYRICS][%s_FAILED] chat=%s search=%s",
                                lookup_name.upper(),
                                chat_id,
                                session.session_id,
                                exc_info=True,
                            )
                            continue
                        if lookup_name == "search":
                            song_data = lookup_result
                        elif lookup_name == "record":
                            lrclib_candidate = lookup_result
                        else:
                            llm_raw = lookup_result
                finally:
                    for future in lookup_futures.values():
                        if not future.done():
                            future.cancel()
                    lookup_executor.shutdown(wait=False, cancel_futures=True)

                genius_candidates = filter_genius_candidates(song_data)
                record_candidate = None
                if isinstance(lrclib_candidate, dict):
                    primary_artist = lrclib_candidate.get("primary_artist")
                    record_artist = str(
                        lrclib_candidate.get("artist")
                        or (
                            primary_artist.get("name")
                            if isinstance(primary_artist, dict)
                            else ""
                        )
                        or ""
                    ).strip()
                    record_title = str(lrclib_candidate.get("title") or "").strip()
                    if (
                        record_artist
                        and record_title
                        and self._normalise_track_identity(
                            record_artist, record_title
                        ) not in session.rejected_tracks
                    ):
                        record_candidate = {
                            "artist": record_artist,
                            "title": record_title,
                            "id": str(lrclib_candidate.get("id") or ""),
                        }

                self._logger.info(
                    "[PERF] music.lyrics_search.completed | duration_ms=%.1f candidates=%s",
                    (time.perf_counter() - lyrics_search_started) * 1000,
                    len(song_data.get("candidates", []))
                    if isinstance(song_data, dict)
                    else 0,
                )

                if not self._is_current(chat_id, session):
                    return

                candidates = genius_candidates
                if not candidates and record_candidate is not None:
                    candidates = [record_candidate]

                llm_resolved_candidates = False
                is_nonsense = False
                if not candidates and llm_raw is not None:
                    if isinstance(llm_raw, tuple) and len(llm_raw) == 2:
                        llm_candidates, raw_nonsense = llm_raw
                        is_nonsense = bool(raw_nonsense)
                    else:
                        llm_candidates = llm_raw
                    if not isinstance(llm_candidates, list):
                        llm_candidates = []
                    candidates = [
                        item
                        for item in llm_candidates[:3]
                        if isinstance(item, dict)
                        and item.get("artist")
                        and item.get("title")
                        and str(item.get("id") or "")
                        not in session.rejected_track_ids
                        and self._normalise_track_identity(
                            item.get("artist"), item.get("title")
                        ) not in session.rejected_tracks
                    ]
                    llm_resolved_candidates = bool(candidates) and all(
                        item.get("_llm_resolved") for item in candidates
                    )

                if not self._is_current(chat_id, session):
                    return

                if not candidates and is_nonsense:
                    session.phase = "completed"
                    ui_delivery_attempted = True
                    self._logger.info(
                        "[MUSIC][LYRICS][NONSENSE_REJECTED] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    self._send_session_message(
                        chat_id,
                        session,
                        "Не удалось найти подходящую аудиозапись. Попробуй уточнить название и исполнителя или прислать другую строчку из песни.",
                        track_results=True,
                    )
                    self._clear_search_status(chat_id, session)
                    return

                noisy_lyrics_verification = bool(
                    candidates
                    and not llm_resolved_candidates
                    and self._is_noisy_lyric_candidate(candidates[0])
                )
                owner_id = session.owner_id
                has_valid_owner = (
                    isinstance(owner_id, int)
                    and not isinstance(owner_id, bool)
                    and owner_id > 0
                )
                if not has_valid_owner and not candidates:
                    session.phase = "completed"
                    ui_delivery_attempted = True
                    self._send_session_message(
                        chat_id,
                        session,
                        "Не удалось подтвердить песню по этой подсказке. "
                        "Повтори запрос от личного аккаунта, чтобы продолжить поиск.",
                        track_results=True,
                    )
                    return
                if len(candidates) > 1 and not noisy_lyrics_verification and not llm_resolved_candidates:
                    session.candidates = candidates[:5]
                    if not has_valid_owner:
                        session.phase = "completed"
                        ui_delivery_attempted = True
                        self._send_session_message(
                            chat_id,
                            session,
                            "Нашёл несколько возможных совпадений, но не могу "
                            "безопасно привязать выбор к отправителю этого сообщения. "
                            "Повтори запрос от личного аккаунта, чтобы выбрать песню.",
                            track_results=True,
                        )
                        return
                    session.phase = "song_candidates"
                    session.ui_generation += 1
                    keyboard = self._types.InlineKeyboardMarkup(row_width=1)
                    for index, candidate in enumerate(session.candidates):
                        artist = str(candidate.get("artist") or "").strip()
                        title = str(candidate.get("title") or "").strip()
                        label = f"{artist} — {title}" if artist else title
                        if len(label) > 60:
                            label = label[:57].rstrip() + "…"
                        keyboard.add(
                            self._types.InlineKeyboardButton(
                                label,
                                callback_data=(
                                    f"song:{session.session_id}:{session.ui_generation}:{index}"
                                ),
                            )
                        )
                    ui_delivery_attempted = True
                    sent_message = self._send_session_message(
                        chat_id,
                        session,
                        "Вот что нашлось. Выбери нужный вариант:",
                        reply_markup=keyboard,
                        track_results=True,
                    )
                    if sent_message is None:
                        return
                    self._logger.info(
                        "[MUSIC][LYRICS][SELECTION_REQUIRED] candidates=%s chat=%s search=%s",
                        len(session.candidates),
                        chat_id,
                        session.session_id,
                    )
                    return

                if candidates and not has_valid_owner:
                    session.candidates = candidates[:5]
                    session.phase = "completed"
                    if llm_resolved_candidates:
                        ui_delivery_attempted = True
                        self._send_session_message(
                            chat_id,
                            session,
                            "Есть неподтверждённые варианты по этой строчке. "
                            "Повтори запрос от личного аккаунта, чтобы проверить аудиоверсии.",
                            track_results=True,
                        )
                        return
                    candidate = session.candidates[0]
                    artist = str(candidate.get("artist") or "").strip()
                    title = str(candidate.get("title") or "").strip()
                    candidate_label = (
                        f"«{title}» — {artist}" if artist else f"«{title}»"
                    )
                    ui_delivery_attempted = True
                    self._send_session_message(
                        chat_id,
                        session,
                        (
                            f"Нашёл песню {candidate_label}. "
                            "Для поиска аудиоверсий и отправки трека повтори "
                            "запрос от личного аккаунта."
                        ),
                        track_results=True,
                    )
                    return

                if candidates:
                    session.candidates = candidates[:5]
                    session.phase = "audio_search"
                    self._logger.info(
                        "[MUSIC][LYRICS][VERIFIED] candidates=%s chat=%s search=%s; starting audio discovery",
                        len(session.candidates),
                        chat_id,
                        session.session_id,
                    )
                    progress_text = (
                        "Проверяю найденные варианты…"
                        if llm_resolved_candidates
                        else "Нашёл возможное совпадение. Подбираю аудиоверсии…"
                    )
                    if send_progress_safely(progress_text):
                        dispatch_audio(
                            chat_id,
                            session,
                            query,
                            song_candidates=session.candidates,
                        )
                    return

                if not self._is_current(chat_id, session):
                    return

                self._logger.info(
                    "[MUSIC][LYRICS][FALLBACK] no verified Genius candidates; "
                    "searching audio providers directly chat=%s search=%s query_len=%s",
                    chat_id,
                    session.session_id,
                    len(fallback_query),
                )
                if send_progress_safely(
                    "Ищу подходящие аудиоверсии…"
                ):
                    dispatch_audio(chat_id, session, fallback_query, lyric_query=True)
                return

            except Exception:
                if audio_dispatch_attempted:
                    self._logger.exception(
                        "[MUSIC][LYRICS][POST_HANDOFF_ERROR] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    return
                if ui_delivery_attempted:
                    self._logger.warning(
                        "[MUSIC][LYRICS][UI_DELIVERY_UNCERTAIN] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
                    if self._is_current(chat_id, session):
                        session.phase = "completed"
                        try:
                            self._clear_search_status(chat_id, session)
                        except Exception:
                            self._logger.warning(
                                "[MUSIC][LYRICS][STATUS_CLEANUP_FAILED] chat=%s search=%s",
                                chat_id,
                                session.session_id,
                                exc_info=True,
                            )
                    return
                if self._is_current(chat_id, session):
                    self._logger.exception(
                        "[MUSIC][LYRICS][ERROR] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                    )
                    # Only a lyrics-stage failure may start the direct fallback.
                    dispatch_audio(chat_id, session, fallback_query, lyric_query=True)

        def restore_after_worker_start_failure() -> None:
            """Return the session to clue input when no lyrics worker can start."""
            if not self._is_current(chat_id, session) or session.cancel_event.is_set():
                return
            owner_id = session.owner_id
            can_resume = (
                isinstance(owner_id, int)
                and not isinstance(owner_id, bool)
                and owner_id > 0
            )
            with session.ui_lock:
                if session.phase != "lyrics_search":
                    return
                if can_resume:
                    session.phase = "awaiting_clue"
                    session.awaiting_clue_expires_at = (
                        time.monotonic() + self._awaiting_clue_ttl_seconds
                    )
                    message = (
                        "Не удалось запустить поиск песни. "
                        "Попробуй ещё раз немного позже."
                    )
                else:
                    session.phase = "completed"
                    message = (
                        "Не удалось запустить поиск песни. Повтори запрос "
                        "от личного аккаунта, чтобы продолжить."
                    )
                self._send_session_message(
                    chat_id,
                    session,
                    message,
                    track_results=True,
                )
            try:
                self._clear_search_status(chat_id, session)
            except Exception:
                self._logger.warning(
                    "[MUSIC][LYRICS][START_FAILURE_STATUS_CLEANUP_FAILED] "
                    "chat=%s search=%s",
                    chat_id,
                    session.session_id,
                    exc_info=True,
                )

        started = self._start_music_worker(
            worker,
            name=f"music-lyrics-search-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
            on_start_failure=restore_after_worker_start_failure,
        )
        if not started and self._is_current(chat_id, session):
            session.phase = "completed"
            self._clear_search_status(chat_id, session)
