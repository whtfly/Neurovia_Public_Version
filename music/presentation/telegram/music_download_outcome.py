"""Success finalization and failure classification for Telegram downloads."""

from __future__ import annotations

import time


class MusicDownloadOutcomeMixin:
    """Keep confirmed delivery, ambiguous upload, and preparation failure distinct."""

    def _safe_log_user_upload_result(self, *args, **kwargs) -> None:
        """Keep telemetry failures from interrupting upload recovery or finalization."""
        try:
            self._log_user_upload_result(*args, **kwargs)
        except Exception:
            self._logger.warning(
                "[MUSIC][UPLOAD][TELEMETRY_FAILED] chat=%s",
                args[0] if args else "unknown",
                exc_info=True,
            )

    def _finalize_download_success(
        self,
        chat_id,
        session,
        track,
        sent_audio,
        upload_size_bytes,
        message_id,
        attempt_id,
    ) -> None:
        song_artist = str(track.get("artist") or "").strip()
        song_title = str(track.get("title") or "").strip()
        if (
            song_artist
            and song_title
            and isinstance(session.owner_id, int)
            and not isinstance(session.owner_id, bool)
            and session.owner_id > 0
        ):
            try:
                self._ai_service.remember_song(
                    chat_id,
                    {
                        "artist": song_artist,
                        "title": song_title,
                        "url": str(track.get("url") or ""),
                    },
                    actor_id=session.owner_id,
                )
            except Exception:
                self._logger.warning(
                    "[MUSIC][DOWNLOAD][CONTEXT_SAVE_FAILED] chat=%s actor=%s search=%s",
                    chat_id,
                    session.owner_id,
                    session.session_id,
                    exc_info=True,
                )
        self._logger.info(
            "[MUSIC][UPLOAD][SUCCESS] trace_id=%s chat=%s user=%s search=%s attempt=%s failed_attempts=%s title=%r artist=%r source=%s message_id=%s",
            session.trace_id,
            chat_id,
            session.owner_id,
            session.session_id,
            attempt_id,
            attempt_id - 1,
            track.get("title", "Без названия"),
            track.get("artist", "Неизвестный исполнитель"),
            track.get("source", "unknown"),
            getattr(sent_audio, "message_id", None),
        )
        self._safe_log_user_upload_result(
            chat_id,
            "success",
            session,
            track,
            size_bytes=upload_size_bytes,
            message_id=getattr(sent_audio, "message_id", None),
            attempt_id=attempt_id,
        )
        with session.ui_lock:
            with self._sessions_lock:
                is_current = (
                    self._sessions.get(
                        self._session_storage_key(chat_id, session)
                    )
                    is session
                    and not session.cancel_event.is_set()
                )
                if is_current:
                    # The status editor uses the same lock and checks this phase.
                    session.phase = "completed"

        if is_current and self._is_current(chat_id, session):
            audio_message_id = getattr(sent_audio, "message_id", None)
            with session.ui_lock:
                session.completed_audio_message_id = (
                    audio_message_id if isinstance(audio_message_id, int) else None
                )
            reject_markup = self._build_music_reject_markup(session)
            if reject_markup is not None and isinstance(audio_message_id, int):
                try:
                    self._bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=audio_message_id,
                        reply_markup=reject_markup,
                    )
                except Exception:
                    self._logger.warning(
                        "[MUSIC][SESSION][AUDIO_ACTIONS_ATTACH_FAILED] "
                        "trace_id=%s chat=%s search=%s message_id=%s",
                        session.trace_id,
                        chat_id,
                        session.session_id,
                        audio_message_id,
                        exc_info=True,
                    )
            self._clear_search_status(chat_id, session)
            self._delete_music_screen(
                chat_id,
                actor_id=session.owner_id or 0,
                preserve_lyrics_page_markup=True,
            )
        try:
            if message_id is not None:
                self._bot.edit_message_reply_markup(
                    chat_id=chat_id,
                    message_id=message_id,
                    reply_markup=None,
                )
        except Exception:
            self._logger.debug(
                "Не удалось отключить кнопки использованного списка музыки."
            )

    def _handle_download_execution_error(
        self,
        chat_id,
        session,
        track,
        message_id,
        attempt_id,
        upload_started,
        upload_confirmed,
        upload_size_bytes,
        exc,
    ) -> None:
        if upload_started and not upload_confirmed:
            self._logger.warning(
                "[MUSIC][UPLOAD][UNKNOWN] trace_id=%s chat=%s user=%s search=%s attempt=%s "
                "title=%r artist=%r source=%s size_bytes=%s error=%s",
                session.trace_id,
                chat_id,
                session.owner_id,
                session.session_id,
                attempt_id,
                track.get("title", "Без названия"),
                track.get("artist", "Неизвестный исполнитель"),
                track.get("source", "unknown"),
                upload_size_bytes,
                type(exc).__name__,
                exc_info=True,
            )
            self._safe_log_user_upload_result(
                chat_id,
                "unknown",
                session,
                track,
                size_bytes=upload_size_bytes,
                error_type=type(exc).__name__,
                attempt_id=attempt_id,
                reason="telegram_confirmation_unknown",
            )
            if self._is_current(chat_id, session):
                # Do not leave a retry button active after an ambiguous upload.
                # Require a fresh search if the audio did not arrive.
                session.phase = "completed"
                session.awaiting_clue_expires_at = None
                try:
                    self._send_session_message(
                        chat_id,
                        session,
                        "Telegram не подтвердил отправку. Проверь чат: файл мог уже прийти. Если его нет, запусти поиск заново.",
                    )
                except Exception:
                    self._logger.warning(
                        "[MUSIC][UPLOAD][UNKNOWN_NOTICE_FAILED] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
                    activate_awaiting_clue = getattr(
                        self, "_activate_awaiting_clue", None
                    )
                    if callable(activate_awaiting_clue):
                        try:
                            activate_awaiting_clue(
                                chat_id,
                                session,
                                send_prompt=False,
                            )
                        except Exception:
                            self._logger.warning(
                                "[MUSIC][SESSION][CLUE_MODE_RESTORE_FAILED] "
                                "chat=%s search=%s",
                                chat_id,
                                session.session_id,
                                exc_info=True,
                            )
                            session.phase = "awaiting_clue"
                            session.awaiting_clue_expires_at = (
                                time.monotonic()
                                + float(getattr(self, "_awaiting_clue_ttl_seconds", 180.0))
                            )
                    else:
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic()
                            + float(getattr(self, "_awaiting_clue_ttl_seconds", 180.0))
                        )
                finally:
                    if message_id is not None:
                        try:
                            self._bot.delete_message(chat_id, message_id)
                        except Exception:
                            self._logger.debug(
                                "Не удалось удалить неопределённую кнопку отправки аудио.",
                                exc_info=True,
                            )
        elif upload_confirmed:
            self._logger.exception(
                "Трек отправлен, но последующая очистка интерфейса завершилась ошибкой. "
                "Чат: %s, поиск: %s.",
                chat_id,
                session.session_id,
            )
            if self._is_current(chat_id, session):
                self._send_session_message(
                    chat_id,
                    session,
                    "Трек отправлен. Не удалось только обновить сообщение с результатами.",
                )
        elif self._is_current(chat_id, session):
            self._safe_log_user_upload_result(
                chat_id,
                "failed",
                session,
                track,
                stage="download_or_prepare",
                size_bytes=upload_size_bytes,
                error_type=type(exc).__name__,
                attempt_id=attempt_id,
                reason="preparation_or_download_exception",
            )
            self._logger.exception(
                "[MUSIC][DOWNLOAD_OR_PREPARE][FAILED] trace_id=%s chat=%s user=%s search=%s attempt=%s "
                "title=%r artist=%r source=%s error=%s",
                session.trace_id,
                chat_id,
                session.owner_id,
                session.session_id,
                attempt_id,
                track.get("title", "Без названия"),
                track.get("artist", "Неизвестный исполнитель"),
                track.get("source", "unknown"),
                type(exc).__name__,
            )
            if session.audio_results:
                session.phase = "audio_candidates"
                try:
                    self._send_audio_results(
                        chat_id,
                        session,
                        list(session.audio_results),
                        include_new_search=bool(session.unavailable_sources),
                        notice=(
                            "Не получилось подготовить выбранный источник. "
                            "Выбери этот или другой вариант либо пришли "
                            "другую подсказку."
                        ),
                    )
                except Exception:
                    self._logger.warning(
                        "[MUSIC][DOWNLOAD][RESULT_RESTORE_FAILED] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
            else:
                activate_awaiting_clue = getattr(self, "_activate_awaiting_clue", None)
                if callable(activate_awaiting_clue):
                    try:
                        activate_awaiting_clue(
                            chat_id,
                            session,
                            send_prompt=False,
                        )
                    except Exception:
                        self._logger.warning(
                            "[MUSIC][SESSION][CLUE_MODE_ACTIVATION_FAILED] "
                            "chat=%s session=%s",
                            chat_id,
                            session.session_id,
                            exc_info=True,
                        )
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + self._awaiting_clue_ttl_seconds
                        )
                else:
                    session.phase = "awaiting_clue"
                    session.awaiting_clue_expires_at = (
                        time.monotonic() + self._awaiting_clue_ttl_seconds
                    )
                try:
                    self._send_session_message(
                        chat_id,
                        session,
                        "Не получилось подготовить источник. Пришли другую строчку "
                        "или уточни исполнителя — попробую ещё раз.",
                        track_results=True,
                    )
                except Exception:
                    self._logger.warning(
                        "[MUSIC][DOWNLOAD][RECOVERY_NOTICE_FAILED] chat=%s search=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
