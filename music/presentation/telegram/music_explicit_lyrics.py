"""Lyrics-only refinement workflow with explicit candidate selection."""

from __future__ import annotations

import logging
from collections.abc import Callable

from music.presentation.telegram.session import MusicSearchSession


class MusicExplicitLyricsWorkflow:
    """Resolve a lyrics request without starting audio discovery."""

    def __init__(
        self,
        *,
        lyrics_service,
        session_key: Callable[[int, int | None], tuple[int, int]],
        set_session_id: Callable[[int], None],
        is_current: Callable[[int, MusicSearchSession], bool],
        normalise_track_identity: Callable[[object, object], tuple[str, str]],
        deliver_lyrics_record: Callable[..., bool],
        find_genius_lyric_candidates: Callable[[str, MusicSearchSession], list],
        types_module,
        send_session_message: Callable[..., object],
        log_lyrics_event: Callable[..., None],
        clear_search_status: Callable[[int, MusicSearchSession], None],
        start_music_worker: Callable[..., bool],
        logger: logging.Logger,
    ) -> None:
        self._lyrics_service = lyrics_service
        self._session_key = session_key
        self._set_session_id = set_session_id
        self._is_current = is_current
        self._normalise_track_identity = normalise_track_identity
        self._deliver_lyrics_record = deliver_lyrics_record
        self._find_genius_lyric_candidates = find_genius_lyric_candidates
        self._types = types_module
        self._send_session_message = send_session_message
        self._log_lyrics_event = log_lyrics_event
        self._clear_search_status = clear_search_status
        self._start_music_worker = start_music_worker
        self._logger = logger

    def run_explicit_lyrics_search(
        self,
        chat_id: int,
        session: MusicSearchSession,
        query: str,
    ) -> None:
        """Resolve a lyrics refinement without entering audio discovery."""
        actor_id = session.owner_id
        scope_key = self._session_key(chat_id, actor_id)
        self._set_session_id(session.session_id)

        def worker() -> None:
            """Resolve a requested lyric record and publish its candidates."""
            terminal_message_attempted = False
            try:
                if not self._is_current(chat_id, session):
                    return
                record = self._lyrics_service.find_lyrics_record(
                    query,
                    cancel_event=session.cancel_event,
                    require_lyrics=True,
                )
                if not self._is_current(chat_id, session):
                    return
                if isinstance(record, dict):
                    identity = self._normalise_track_identity(
                        record.get("artistName"), record.get("trackName")
                    )
                    if (
                        str(record.get("id") or "") not in session.rejected_track_ids
                        and identity not in session.rejected_tracks
                    ):
                        terminal_message_attempted = True
                        delivered = self._deliver_lyrics_record(
                            chat_id, actor_id, scope_key, session, record
                        )
                        if delivered:
                            return
                        terminal_message_attempted = False

                find_candidates = getattr(
                    self._lyrics_service, "find_lyrics_candidates", None
                )
                candidates = []
                if callable(find_candidates):
                    try:
                        candidates = find_candidates(
                            query,
                            limit=5,
                            cancel_event=session.cancel_event,
                        ) or []
                    except Exception:
                        self._logger.warning(
                            "[MUSIC][LYRICS][CANDIDATES_FAILED] trace_id=%s chat=%s session=%s",
                            session.trace_id,
                            chat_id,
                            session.session_id,
                            exc_info=True,
                        )

                def keep_unrejected(candidate):
                    return (
                        str(candidate[3].get("id") or "")
                        not in session.rejected_track_ids
                        and self._normalise_track_identity(candidate[0], candidate[1])
                        not in session.rejected_tracks
                    )

                candidates = [
                    candidate for candidate in candidates if keep_unrejected(candidate)
                ]
                if not candidates:
                    try:
                        candidates = self._find_genius_lyric_candidates(
                            query, session
                        ) or []
                    except Exception:
                        self._logger.warning(
                            "[MUSIC][LYRICS][GENIUS_CANDIDATES_FAILED] trace_id=%s chat=%s session=%s",
                            session.trace_id,
                            chat_id,
                            session.session_id,
                            exc_info=True,
                        )
                    candidates = [
                        candidate
                        for candidate in candidates
                        if keep_unrejected(candidate)
                    ]
                if not candidates:
                    resolve_lyric_candidates = getattr(
                        self._lyrics_service, "resolve_lyric_candidates", None
                    )
                    if callable(resolve_lyric_candidates):
                        try:
                            llm_candidates = resolve_lyric_candidates(
                                query,
                                rejected_tracks=session.rejected_tracks,
                                cancel_event=session.cancel_event,
                            ) or []
                        except Exception:
                            self._logger.debug(
                                "[MUSIC][LYRICS][EXPLICIT_LLM_RESOLVER_FAILED] "
                                "trace_id=%s chat=%s session=%s",
                                session.trace_id,
                                chat_id,
                                session.session_id,
                            )
                            llm_candidates = []
                        for item in llm_candidates[:3]:
                            if not isinstance(item, dict) or not item.get("_lrclib_verified"):
                                continue
                            candidate_record = item.get("_lrclib_record")
                            if not isinstance(candidate_record, dict):
                                continue
                            artist = str(item.get("artist") or "").strip()
                            title = str(item.get("title") or "").strip()
                            if (
                                artist
                                and title
                                and keep_unrejected((artist, title, "LRCLIB", candidate_record))
                            ):
                                candidates.append(
                                    (artist, title, "LRCLIB", candidate_record)
                                )
                if not self._is_current(chat_id, session):
                    return
                if (
                    len(candidates) == 1
                    and float(candidates[0][3].get("_match_score", 1.0)) >= 0.80
                ):
                    terminal_message_attempted = True
                    delivered = self._deliver_lyrics_record(
                        chat_id,
                        actor_id,
                        scope_key,
                        session,
                        candidates[0][3],
                    )
                    if not delivered:
                        terminal_message_attempted = False
                    if not delivered and self._is_current(chat_id, session):
                        session.phase = "completed"
                    return
                if candidates:
                    session.candidates = [
                        {
                            "artist": artist,
                            "title": title,
                            "source": source,
                            "record": candidate_record,
                        }
                        for artist, title, source, candidate_record in candidates[:5]
                    ]
                    session.phase = "lyrics_candidates"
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
                                    f"music:lyrics:candidate:{session.session_id}:"
                                    f"{session.ui_generation}:{index}:{actor_id}"
                                ),
                            )
                        )
                    terminal_message_attempted = True
                    sent_message = self._send_session_message(
                        chat_id,
                        session,
                        "Нашёл несколько песен с таким названием. Выбери нужного исполнителя:",
                        reply_markup=keyboard,
                        track_results=True,
                    )
                    if sent_message is None:
                        return
                    self._log_lyrics_event(
                        chat_id,
                        actor_id,
                        "lyrics_lookup",
                        "ambiguous",
                        session=session,
                        reason="user_selection_required",
                    )
                    return

                if self._is_current(chat_id, session):
                    session.phase = "completed"
                terminal_message_attempted = True
                sent_message = self._send_session_message(
                    chat_id,
                    session,
                    "Не удалось найти текст песни. Попробуй ещё раз: напиши название песни и исполнителя или отправь несколько слов из её текста.",
                    track_message=False,
                )
                if sent_message is None:
                    return
                self._log_lyrics_event(
                    chat_id,
                    actor_id,
                    "lyrics_lookup",
                    "not_found",
                    session=session,
                    reason="no_confident_lyrics_match",
                )
            except Exception as exc:
                if terminal_message_attempted:
                    self._logger.warning(
                        "[MUSIC][LYRICS][DELIVERY_UNCERTAIN] chat=%s session=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
                    return
                if self._is_current(chat_id, session):
                    session.phase = "completed"
                self._log_lyrics_event(
                    chat_id,
                    actor_id,
                    "lyrics_lookup",
                    "failed",
                    session=session,
                    reason="lyrics_refinement_failed",
                    error_type=type(exc).__name__,
                )
                self._logger.exception(
                    "[MUSIC][LYRICS][REFINEMENT_FAILED] trace_id=%s chat=%s session=%s",
                    session.trace_id,
                    chat_id,
                    session.session_id,
                )
                self._send_session_message(
                    chat_id,
                    session,
                    "Не получилось получить текст песни. Попробуй ещё раз немного позже.",
                )
            finally:
                self._clear_search_status(chat_id, session)

        if not self._start_music_worker(
            worker,
            name=f"lyrics-refinement-{chat_id}-{session.session_id}",
            chat_id=chat_id,
            session=session,
        ):
            if self._is_current(chat_id, session):
                session.phase = "completed"
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_lookup",
                "failed",
                session=session,
                reason="music_worker_rejected",
            )
            self._clear_search_status(chat_id, session)
