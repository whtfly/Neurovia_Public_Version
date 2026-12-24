"""Session-aware lyrics lookup and candidate selection workflow."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession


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
            # Не склеиваем независимые подсказки в одну бессмысленную строку.
            # Для аудиокаталога сначала используем последнюю, наиболее свежую подсказку.
            fallback_query = (session.clues[-1] if session.clues else query).strip()
            audio_dispatch_attempted = False
            ui_delivery_attempted = False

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
                # Resolve lyrics before starting audio discovery. A raw-query
                # search here races candidate verification and can bypass the
                # candidate-aware fallback contract (especially for adapters
                # that expose permissive *args/**kwargs callables).
                song_data = self._lyrics_service.search(
                    query,
                    context=context,
                    cancel_event=session.cancel_event,
                )

                self._logger.info(
                    "[PERF] music.lyrics_search.completed | duration_ms=%.1f candidates=%s",
                    (time.perf_counter() - lyrics_search_started) * 1000,
                    len(song_data.get("candidates", [])) if song_data else 0,
                )

                if not self._is_current(chat_id, session):
                    return

                candidates = song_data.get("candidates", []) if song_data else []
                candidates = [
                    item
                    for item in candidates
                    if item.get("artist")
                    and item.get("title")
                    and (
                        self._normalise_track_identity(
                            item.get("artist"), item.get("title")
                        )
                        not in session.rejected_tracks
                    )
                ][:7]

                # If Genius cannot verify a candidate, ask LRCLIB for a
                # LRCLIB match; the lyric payload is persisted in the shared TTL cache.
                if not candidates:
                    find_record = getattr(
                        self._lyrics_service, "find_lyrics_record", None
                    )
                    if callable(find_record):
                        try:
                            lrclib_record = find_record(
                                query,
                                cancel_event=session.cancel_event,
                                require_lyrics=True,
                                genius_result=song_data or {},
                            )
                        except Exception:
                            self._logger.warning(
                                "LRCLIB metadata fallback failed; continuing with audio search.",
                                exc_info=True,
                            )
                            lrclib_record = None

                        if isinstance(lrclib_record, dict):
                            artist = str(lrclib_record.get("artistName") or "").strip()
                            title = str(lrclib_record.get("trackName") or "").strip()
                            if (
                                artist
                                and title
                                and str(lrclib_record.get("id") or "")
                                not in session.rejected_track_ids
                                and self._normalise_track_identity(artist, title)
                                not in session.rejected_tracks
                            ):
                                source_url = str(
                                    lrclib_record.get("source_url") or ""
                                ).strip()
                                candidates = [
                                    {
                                        "id": str(lrclib_record.get("id") or ""),
                                        "artist": artist,
                                        "title": title,
                                        "url": source_url,
                                        "source": "lrclib",
                                    }
                                ]

                noisy_lyrics_verification = bool(
                    candidates and self._is_noisy_lyric_candidate(candidates[0])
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
                if len(candidates) > 1 and not noisy_lyrics_verification:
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
                        label = f"{candidate['artist']} — {candidate['title']}"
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
                        "Нашёл несколько возможных совпадений. Выбери нужную песню:",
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
                    ui_delivery_attempted = True
                    sent_message = self._send_session_message(
                        chat_id,
                        session,
                        "Нашли возможное совпадение. Подбираем аудиоверсии — выберешь подходящую.",
                        track_status=True,
                    )
                    if sent_message is not None:
                        dispatch_audio(
                            chat_id,
                            session,
                            query,
                            song_candidates=session.candidates,
                        )
                    return

                if not self._is_current(chat_id, session):
                    return

                # Отсутствие подтверждённого совпадения в Genius не означает,
                # что песню нельзя найти по самой фразе. Раньше здесь поиск
                # завершался сразу, поэтому YouTube/SoundCloud вообще
                # не запускались для обычного результата "ничего не найдено".
                self._logger.info(
                    "[MUSIC][LYRICS][FALLBACK] no verified Genius candidates; "
                    "searching audio providers directly chat=%s search=%s query_len=%s",
                    chat_id,
                    session.session_id,
                    len(fallback_query),
                )
                ui_delivery_attempted = True
                sent_message = self._send_session_message(
                    chat_id,
                    session,
                    "Продолжаем поиск по твоей строчке. Проверяем другие варианты…",
                    track_status=True,
                )
                if sent_message is not None:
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
