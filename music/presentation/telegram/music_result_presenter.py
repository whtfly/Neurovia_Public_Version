"""Session-aware Telegram presentation for music search results."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from types import SimpleNamespace

from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.telegram_errors import is_message_to_delete_not_found


class MusicResultPresenter:
    """Publish session messages and audio candidate keyboards safely."""

    def __init__(
        self,
        *,
        bot,
        is_current: Callable[[int, MusicSearchSession], bool],
        filter_unavailable_audio_results: Callable[
            [MusicSearchSession, list[dict]], list[dict]
        ],
        music_match_marker: Callable[[dict], str],
        record_product_metric: Callable[..., None],
        types_module,
        logger: logging.Logger,
        user_logger: logging.Logger,
    ) -> None:
        self._bot = bot
        self._is_current = is_current
        self._filter_unavailable_audio_results = filter_unavailable_audio_results
        self._music_match_marker = music_match_marker
        self._record_product_metric = record_product_metric
        self._types = types_module
        self._logger = logger
        self._user_logger = user_logger

    def send_session_message(
        self,
        chat_id: int,
        session: MusicSearchSession,
        text: str,
        *,
        reply_markup=None,
        parse_mode: str | None = None,
        track_results: bool = False,
        track_status: bool = False,
    ):
        """Publish a session message only while that session still owns the UI."""
        with session.ui_lock:
            if not self._is_current(chat_id, session):
                return None

            previous_status_id = (
                session.status_message_id if track_status or track_results else None
            )
            if not isinstance(previous_status_id, int) and track_status:
                # Promote the last result page into the next progress status.
                previous_status_id = session.results_message_id
                if isinstance(previous_status_id, int):
                    session.results_message_id = None
                    session.status_message_id = previous_status_id
            elif not isinstance(previous_status_id, int) and track_results:
                # Re-render an existing result page in place whenever possible.
                previous_status_id = session.results_message_id
            if track_results and isinstance(previous_status_id, int):
                session.results_message_id = previous_status_id
                session.status_message_id = None
            if isinstance(previous_status_id, int):
                edit_message_text = getattr(self._bot, "edit_message_text", None)
                if callable(edit_message_text):
                    try:
                        edited_message = edit_message_text(
                            text,
                            chat_id=chat_id,
                            message_id=previous_status_id,
                            reply_markup=reply_markup,
                            parse_mode=parse_mode,
                        )
                    except Exception as exc:
                        error_text = str(exc).casefold()
                        if "message is not modified" in error_text:
                            session.ui_message_ids.add(previous_status_id)
                            if track_status:
                                session.status_message_id = previous_status_id
                            if track_results:
                                session.results_message_id = previous_status_id
                            return SimpleNamespace(message_id=previous_status_id)
                        if not any(
                            marker in error_text
                            for marker in (
                                "message can't be edited",
                                "message to edit not found",
                                "message is too old to edit",
                            )
                        ):
                            self._logger.warning(
                                "[MUSIC][UI][STATUS_EDIT_DELIVERY_UNCERTAIN] "
                                "chat=%s search=%s message_id=%s",
                                chat_id,
                                session.session_id,
                                previous_status_id,
                                exc_info=True,
                            )
                            raise
                        self._logger.debug(
                            "[MUSIC][UI][STATUS_EDIT_REJECTED] chat=%s search=%s "
                            "message_id=%s reason=%s",
                            chat_id,
                            session.session_id,
                            previous_status_id,
                            str(exc)[:160],
                        )
                    else:
                        session.ui_message_ids.add(previous_status_id)
                        if track_status:
                            session.status_message_id = previous_status_id
                        if track_results:
                            session.results_message_id = previous_status_id
                            session.status_message_id = None
                        return (
                            edited_message
                            if isinstance(
                                getattr(edited_message, "message_id", None), int
                            )
                            else SimpleNamespace(message_id=previous_status_id)
                        )

                # If editing is unavailable, replace the old status instead of
                # leaving multiple progress messages in the chat.
                try:
                    self._bot.delete_message(chat_id, previous_status_id)
                except Exception as exc:
                    if is_message_to_delete_not_found(exc):
                        self._logger.debug(
                            "[MUSIC][UI][STATUS_ALREADY_GONE] chat=%s search=%s "
                            "message_id=%s",
                            chat_id,
                            session.session_id,
                            previous_status_id,
                        )
                    else:
                        self._logger.warning(
                            "[MUSIC][UI][STATUS_REPLACE_DELETE_FAILED] "
                            "chat=%s search=%s message_id=%s",
                            chat_id,
                            session.session_id,
                            previous_status_id,
                            exc_info=True,
                        )
                        if track_results:
                            session.results_message_id = previous_status_id
                            session.status_message_id = None
                        elif track_status:
                            session.status_message_id = previous_status_id
                        raise
                session.ui_message_ids.discard(previous_status_id)
                session.status_message_id = None
                if track_results:
                    session.results_message_id = None

            sent_message = self._bot.send_message(
                chat_id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
            message_id = getattr(sent_message, "message_id", None)
            if isinstance(message_id, int):
                session.ui_message_ids.add(message_id)
                if track_results:
                    session.results_message_id = message_id
                if track_status:
                    session.status_message_id = message_id
            return sent_message

    def send_audio_results(
        self,
        chat_id: int,
        session: MusicSearchSession,
        results: list[dict],
        *,
        include_new_search: bool = False,
        notice: str | None = None,
    ) -> None:
        """Publish one current result page with explicit quality and restart actions."""
        with session.ui_lock:
            if not self._is_current(chat_id, session):
                return

            previous_result_id = session.results_message_id
            if (
                isinstance(previous_result_id, int)
                and isinstance(session.status_message_id, int)
                and previous_result_id != session.status_message_id
            ):
                try:
                    self._bot.delete_message(chat_id, previous_result_id)
                except Exception as exc:
                    if is_message_to_delete_not_found(exc):
                        self._logger.debug(
                            "[MUSIC][UI][PREVIOUS_RESULTS_ALREADY_GONE] "
                            "chat=%s search=%s message_id=%s",
                            chat_id,
                            session.session_id,
                            previous_result_id,
                        )
                    else:
                        self._logger.warning(
                            "[MUSIC][UI][PREVIOUS_RESULTS_DELETE_FAILED] "
                            "chat=%s search=%s message_id=%s",
                            chat_id,
                            session.session_id,
                            previous_result_id,
                            exc_info=True,
                        )
                        raise
                session.ui_message_ids.discard(previous_result_id)
                session.results_message_id = None

            if not isinstance(results, (list, tuple)):
                self._logger.warning(
                    "[MUSIC][UI][INVALID_RESULT_CONTAINER] chat=%s search=%s type=%s",
                    chat_id,
                    session.session_id,
                    type(results).__name__,
                )
                results = []
            else:
                valid_results = [item for item in results if isinstance(item, dict)]
                if len(valid_results) != len(results):
                    self._logger.warning(
                        "[MUSIC][UI][INVALID_RESULT_ITEMS] chat=%s search=%s dropped=%s",
                        chat_id,
                        session.session_id,
                        len(results) - len(valid_results),
                    )
                results = valid_results
            try:
                filtered_results = self._filter_unavailable_audio_results(
                    session, results
                )
            except Exception:
                self._logger.warning(
                    "[MUSIC][UI][RESULT_FILTER_FAILED] chat=%s search=%s",
                    chat_id,
                    session.session_id,
                    exc_info=True,
                )
                filtered_results = []
            if not isinstance(filtered_results, (list, tuple)):
                self._logger.warning(
                    "[MUSIC][UI][INVALID_FILTER_RESULT] chat=%s search=%s type=%s",
                    chat_id,
                    session.session_id,
                    type(filtered_results).__name__,
                )
                filtered_results = []
            results = [item for item in filtered_results if isinstance(item, dict)]
            session.audio_results = list(results)
            session.ui_generation += 1
            session.phase = (
                "audio_candidates"
                if results or session.unavailable_sources
                else "completed"
            )

            owner_id = session.owner_id
            can_select_results = (
                isinstance(owner_id, int)
                and not isinstance(owner_id, bool)
                and owner_id > 0
            )
            keyboard = self._types.InlineKeyboardMarkup(row_width=1)
            for index, track in enumerate(results if can_select_results else ()):
                try:
                    raw_duration = track.get("duration")
                    duration = (
                        0
                        if isinstance(raw_duration, bool)
                        else int(float(raw_duration or 0))
                    )
                except (TypeError, ValueError, OverflowError):
                    duration = 0
                mins, secs = divmod(duration, 60)
                duration_text = f"{mins}:{secs:02d}" if duration else "?"
                title = str(track.get("title") or "Без названия").strip()
                artist = str(
                    track.get("artist") or "Неизвестный исполнитель"
                ).strip()
                if len(title) > 23:
                    title = title[:20].rstrip() + "..."
                if len(artist) > 16:
                    artist = artist[:13].rstrip() + "..."
                label = f"{title} — {artist}"
                try:
                    confidence_marker = self._music_match_marker(track)
                except Exception:
                    self._logger.warning(
                        "[MUSIC][UI][MATCH_MARKER_FAILED] chat=%s search=%s index=%s",
                        chat_id,
                        session.session_id,
                        index,
                        exc_info=True,
                    )
                    confidence_marker = "?"
                version_labels = {
                    "karaoke": "караоке",
                    "instrumental": "минус",
                    "cover": "кавер",
                    "parody": "пародия",
                    "remix": "ремикс",
                    "nightcore": "nightcore",
                    "slowed_reverb": "slowed",
                    "slowed": "slowed",
                    "speed_up": "sped up",
                    "live": "live",
                    "acoustic": "акустика",
                    "mashup": "mashup",
                }
                version_type = track.get("version_type")
                version_label = (
                    version_labels.get(version_type)
                    if isinstance(version_type, str)
                    else None
                )
                source = str(track.get("source", "") or "").strip()
                parts = [duration_text]
                if source:
                    parts.append(source[:8])
                if version_label:
                    parts.append(version_label)
                button_text = f"{confidence_marker}  {label} · {' · '.join(parts)}"
                if len(button_text) > 64:
                    button_text = button_text[:61] + "..."
                keyboard.add(
                    self._types.InlineKeyboardButton(
                        button_text,
                        callback_data=(
                            f"ytdl:{session.session_id}:{session.ui_generation}:{index}"
                        ),
                    )
                )

            if can_select_results and (
                include_new_search or bool(session.unavailable_sources)
            ):
                keyboard.add(
                    self._types.InlineKeyboardButton(
                        "Новый поиск",
                        callback_data=f"music:restart:{session.session_id}:{owner_id}",
                    )
                )

            if not self._is_current(chat_id, session):
                return
            if results and not can_select_results:
                default_notice = (
                    "Нашёл варианты аудиозаписи, но не могу безопасно привязать "
                    "выбор к отправителю этого сообщения. Отправь запрос от личного "
                    "аккаунта, чтобы выбрать и получить трек."
                )
            elif not results and session.unavailable_sources and not can_select_results:
                default_notice = (
                    "Не удалось получить аудиозаписи из доступных источников. "
                    "Повтори запрос от личного аккаунта, чтобы начать новый поиск."
                )
            elif not results and not can_select_results:
                default_notice = (
                    "Не удалось получить подходящие аудиозаписи. Повтори запрос "
                    "от личного аккаунта, чтобы уточнить название или исполнителя."
                )
            else:
                default_notice = (
                    "Не удалось получить аудиозаписи из доступных источников. "
                    "Нажми «Новый поиск» и попробуй ещё раз."
                    if not results and session.unavailable_sources
                    else (
                        "Не удалось получить подходящие аудиозаписи. Попробуй уточнить "
                        "название или исполнителя."
                        if not results
                        else (
                            "Нашёл варианты аудиозаписи. Нажми кнопку с нужной песней — я отправлю её тебе.\n"
                            "✓ — точное совпадение · ≈ — вероятное · ? — возможная версия."
                        )
                    )
                )
            effective_notice = (
                default_notice if not can_select_results else notice or default_notice
            )
            sent_message = self.send_session_message(
                chat_id,
                session,
                effective_notice,
                reply_markup=keyboard if keyboard.keyboard else None,
                track_results=True,
            )
            if sent_message is None:
                return
            message_id = getattr(sent_message, "message_id", None)

            if not session.search_metric_recorded:
                try:
                    self._record_product_metric(
                        "music_search",
                        is_error=not bool(results),
                        actor_id=session.owner_id,
                    )
                except Exception:
                    self._logger.warning(
                        "[MUSIC][METRIC][RECORD_FAILED] search=%s",
                        session.session_id,
                        exc_info=True,
                    )
                finally:
                    # Do not let a telemetry failure cause the audio workflow
                    # to publish a second, contradictory user-facing message.
                    session.search_metric_recorded = True
            elapsed_ms = (time.perf_counter() - session.started_at) * 1000
            self._logger.info(
                "[MUSIC][SESSION][%s] trace_id=%s count=%s chat=%s user=%s search=%s elapsed_ms=%.1f message_id=%s",
                "RESULTS_SHOWN" if results else "NO_RESULTS_SHOWN",
                session.trace_id,
                len(results),
                chat_id,
                session.owner_id,
                session.session_id,
                elapsed_ms,
                message_id if message_id is not None else "unknown",
            )
            self._user_logger.info(
                "OUT | chat=%s | action=music_search | status=%s | msg=%s | results=%s | latency_ms=%s | text=%s",
                chat_id,
                "success" if results else "no_results",
                message_id if message_id is not None else "unknown",
                len(results),
                round(elapsed_ms),
                json.dumps(notice or default_notice, ensure_ascii=False),
            )
