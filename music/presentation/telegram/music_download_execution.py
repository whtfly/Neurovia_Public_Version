"""Execution phase of the Telegram music download workflow."""

import os
import time
import uuid
from pathlib import Path

from music.presentation.telegram.music_download_outcome import MusicDownloadOutcomeMixin
from music.presentation.telegram.music_download_provider import (
    MusicDownloadProviderMixin,
)
from music.presentation.telegram.session import MusicSearchSession


class MusicDownloadExecutionMixin(
    MusicDownloadProviderMixin,
    MusicDownloadOutcomeMixin,
):
    """Run provider download, Telegram upload, and resource cleanup."""

    def _send_upload_chat_action_safely(
        self,
        chat_id: int,
        session: MusicSearchSession,
        attempt_id: int,
    ) -> None:
        """Treat Telegram's optional typing indicator as best-effort UI."""
        try:
            self._bot.send_chat_action(chat_id, "upload_audio")
        except Exception:
            self._logger.debug(
                "[MUSIC][UPLOAD][CHAT_ACTION_FAILED] chat=%s search=%s attempt=%s",
                chat_id,
                session.session_id,
                attempt_id,
                exc_info=True,
            )

    @staticmethod
    def _telegram_cache_identity(track: dict) -> str:
        """Use the stable provider ID where available, otherwise the canonical URL."""
        return str(
            track.get("track_id") or track.get("id") or track.get("url") or ""
        ).strip()

    @staticmethod
    def _is_invalid_cached_file_id(exc: BaseException) -> bool:
        """Only a definitive Telegram invalid-file response permits safe fallback."""
        message = str(exc).casefold()
        return getattr(exc, "error_code", None) == 400 and any(
            marker in message
            for marker in (
                "file_id",
                "file identifier",
                "file reference",
                "wrong file",
            )
        )

    def _try_send_cached_audio(
        self,
        chat_id: int,
        session: MusicSearchSession,
        track: dict,
        file_id: str,
        message_id: int | None,
        attempt_id: int,
    ) -> tuple[object | None, bool]:
        """Send a cached Telegram file_id; return whether the cache path handled delivery."""
        if not self._is_current(chat_id, session):
            return None, True
        if not self._acquire_session_slot(
            self._music_upload_semaphore, session, timeout=20.0
        ):
            if self._is_current(chat_id, session):
                self._logger.warning(
                    "[MUSIC][UPLOAD][DEFERRED] trace_id=%s chat=%s search=%s "
                    "attempt=%s reason=cached_upload_capacity_timeout",
                    session.trace_id,
                    chat_id,
                    session.session_id,
                    attempt_id,
                )
                session.phase = "audio_candidates"
                self._send_audio_results(
                    chat_id,
                    session,
                    list(session.audio_results),
                    include_new_search=bool(session.unavailable_sources),
                    notice=(
                        "Сейчас много одновременных отправок. "
                        "Выбери трек ещё раз чуть позже."
                    ),
                )
            return None, True

        upload_started = False
        sent_audio = None
        try:
            self._send_upload_chat_action_safely(chat_id, session, attempt_id)
            with session.upload_lock:
                with self._sessions_lock:
                    if (
                        self._sessions.get(self._session_storage_key(chat_id, session))
                        is not session
                        or session.cancel_event.is_set()
                    ):
                        return None, True
                    session.upload_in_progress = True
                try:
                    upload_started = True
                    sent_audio = self._bot.send_audio(
                        chat_id,
                        audio=file_id,
                        title=track.get("title"),
                        performer=track.get("artist"),
                        timeout=90,
                    )
                    if sent_audio is None:
                        raise RuntimeError(
                            "Telegram did not return an upload confirmation."
                        )
                    with self._sessions_lock:
                        session.upload_delivery_confirmed = True
                        session.upload_in_progress = False
                        if (
                            self._sessions.get(
                                self._session_storage_key(chat_id, session)
                            )
                            is session
                        ):
                            session.audio_results.clear()
                            session.results_message_id = None
                            session.candidates = [
                                {
                                    "id": str(
                                        track.get("id") or track.get("track_id") or ""
                                    ),
                                    "artist": str(track.get("artist") or "").strip(),
                                    "title": str(track.get("title") or "").strip(),
                                }
                            ]
                            session.phase = "completed"
                            session.awaiting_clue_expires_at = None
                finally:
                    with self._sessions_lock:
                        session.upload_in_progress = False
        except Exception as exc:
            if self._is_invalid_cached_file_id(exc):
                invalidator = getattr(
                    self._music_service, "invalidate_telegram_file_id", None
                )
                identity = self._telegram_cache_identity(track)
                if callable(invalidator) and identity:
                    try:
                        invalidator(
                            str(track.get("source") or "unknown"),
                            identity,
                            "best",
                        )
                    except Exception:
                        self._logger.warning(
                            "[MUSIC][CACHE][FILE_ID_INVALIDATION_FAILED]",
                            exc_info=True,
                        )
                self._logger.info(
                    "[MUSIC][CACHE][FILE_ID_REJECTED] provider=%s",
                    track.get("source", "unknown"),
                )
                return None, False
            if upload_started:
                try:
                    self._handle_download_execution_error(
                        chat_id,
                        session,
                        track,
                        message_id,
                        attempt_id,
                        True,
                        False,
                        None,
                        exc,
                    )
                except Exception:
                    self._logger.exception(
                        "[MUSIC][CACHE][FILE_ID_FAILURE_HANDLER_ERROR]"
                    )
                return None, True
            self._logger.debug(
                "[MUSIC][CACHE][FILE_ID_SEND_SKIPPED] error=%s",
                type(exc).__name__,
            )
            return None, False
        finally:
            self._music_upload_semaphore.release()

        try:
            self._finalize_download_success(
                chat_id,
                session,
                track,
                sent_audio,
                None,
                message_id,
                attempt_id,
            )
        except Exception as exc:
            # Telegram already confirmed delivery. A follow-up UI failure must
            # never make this track selectable for an automatic duplicate.
            try:
                self._handle_download_execution_error(
                    chat_id,
                    session,
                    track,
                    message_id,
                    attempt_id,
                    True,
                    True,
                    None,
                    exc,
                )
            except Exception:
                self._logger.exception(
                    "[MUSIC][CACHE][CONFIRMED_DELIVERY_FINALIZER_ERROR]"
                )
        return sent_audio, True

    def _execute_download(
        self,
        chat_id: int,
        session: MusicSearchSession,
        track: dict,
        message_id: int | None,
        actor_id: int | None,
    ) -> None:
        file_path = None
        download_prefixes: list[Path] = []
        upload_started = False
        upload_confirmed = False
        upload_size_bytes: int | None = None
        attempt_id = 0

        try:
            if not self._is_current(chat_id, session):
                return

            with self._sessions_lock:
                if (
                    self._sessions.get(self._session_storage_key(chat_id, session))
                    is not session
                    or session.cancel_event.is_set()
                ):
                    return
                session.download_attempts += 1
                attempt_id = session.download_attempts

            cache_identity = self._telegram_cache_identity(track)
            cache_getter = getattr(
                self._music_service, "get_cached_telegram_file_id", None
            )
            if cache_identity and callable(cache_getter):
                try:
                    cached_file_id = cache_getter(
                        str(track.get("source") or "unknown"),
                        cache_identity,
                        "best",
                    )
                except Exception:
                    cached_file_id = None
                    self._logger.warning(
                        "[MUSIC][CACHE][FILE_ID_LOOKUP_FAILED]",
                        exc_info=True,
                    )
                if cached_file_id:
                    _sent, cache_path_handled = self._try_send_cached_audio(
                        chat_id,
                        session,
                        track,
                        cached_file_id,
                        message_id,
                        attempt_id,
                    )
                    if cache_path_handled:
                        return

            # Session ID plus the monotonic attempt counter makes every
            # download namespace unique, even for rapid retries in one second.
            base_path = Path(self._config.TEMP_DIR) / (
                f"dl_{chat_id}_{session.session_id}_{attempt_id}_{uuid.uuid4().hex[:8]}"
            )
            self._logger.info(
                "[MUSIC][DOWNLOAD][ATTEMPT] trace_id=%s chat=%s user=%s search=%s attempt=%s",
                session.trace_id,
                chat_id,
                session.owner_id,
                session.session_id,
                attempt_id,
            )
            os.makedirs(self._config.TEMP_DIR, exist_ok=True)

            file_path, download_failure_reasons = self._download_selected_track(
                chat_id,
                session,
                track,
                base_path,
                attempt_id,
                download_prefixes,
            )

            if file_path is None or not file_path.is_file():
                if self._is_current(chat_id, session):
                    self._logger.warning(
                        "[MUSIC][DOWNLOAD][FAILED] trace_id=%s chat=%s user=%s search=%s attempt=%s "
                        "title=%r artist=%r source=%s reason=provider_returned_no_file",
                        session.trace_id,
                        chat_id,
                        session.owner_id,
                        session.session_id,
                        attempt_id,
                        track.get("title", "Без названия"),
                        track.get("artist", "Неизвестный исполнитель"),
                        track.get("source", "unknown"),
                    )
                    self._safe_log_user_upload_result(
                        chat_id,
                        "failed",
                        session,
                        track,
                        stage="download",
                        error_type="DownloadUnavailable",
                        attempt_id=attempt_id,
                        reason="provider_returned_no_file",
                    )
                    failure_reason = (
                        download_failure_reasons[-1]
                        if download_failure_reasons
                        else None
                    )
                    if failure_reason == "provider_cooldown":
                        provider_key = str(track.get("source") or "").strip().casefold()
                        if provider_key in {"youtube", "soundcloud"}:
                            session.unavailable_sources.add(provider_key)
                            session.audio_results = (
                                self._filter_unavailable_audio_results(
                                    session,
                                    session.audio_results,
                                )
                            )
                            self._logger.info(
                                "[MUSIC][DOWNLOAD][SOURCE_DISABLED] provider=%s "
                                "reason=provider_cooldown remaining=%s",
                                provider_key,
                                len(session.audio_results),
                            )
                            self._send_audio_results(
                                chat_id,
                                session,
                                session.audio_results,
                                include_new_search=True,
                                notice=(
                                    "Источник временно недоступен из-за повторных "
                                    "ошибок. Выбери другой вариант или начни новый поиск."
                                ),
                            )
                            return
                    if failure_reason in {
                        "youtube_bot_check",
                        "youtube_sign_in_required",
                    }:
                        with session.ui_lock:
                            if self._is_current(chat_id, session):
                                previous_results_message_id = session.results_message_id
                                if isinstance(previous_results_message_id, int):
                                    try:
                                        self._bot.delete_message(
                                            chat_id, previous_results_message_id
                                        )
                                    except Exception:
                                        self._logger.warning(
                                            "[MUSIC][UI][DISABLED_YOUTUBE_RESULTS_DELETE_FAILED] "
                                            "chat=%s search=%s message_id=%s",
                                            chat_id,
                                            session.session_id,
                                            previous_results_message_id,
                                            exc_info=True,
                                        )
                                    else:
                                        session.ui_message_ids.discard(
                                            previous_results_message_id
                                        )
                                        session.results_message_id = None
                        session.unavailable_sources.add("youtube")
                        session.audio_results = self._filter_unavailable_audio_results(
                            session,
                            session.audio_results,
                        )
                        self._logger.warning(
                            "[MUSIC][DOWNLOAD][SOURCE_DISABLED] provider=YouTube "
                            "reason=%s remaining=%s chat=%s search=%s",
                            failure_reason,
                            len(session.audio_results),
                            chat_id,
                            session.session_id,
                        )
                        self._send_audio_results(
                            chat_id,
                            session,
                            session.audio_results,
                            include_new_search=True,
                            notice=(
                                (
                                    "YouTube временно требует входа или проверки. Убрал "
                                    "все YouTube-варианты. Выбери доступный источник ниже "
                                    "или нажми «Новый поиск»."
                                )
                                if session.audio_results
                                else (
                                    "YouTube временно требует входа или проверки. "
                                    "Других доступных источников в этой выдаче нет. "
                                    "Нажми «Новый поиск»."
                                )
                            ),
                        )
                        return

                    failed_url = track.get("url")
                    session.audio_results = [
                        item
                        for item in session.audio_results
                        if item.get("url") != failed_url
                    ]

                    if session.audio_results:
                        self._logger.warning(
                            "Выбранный источник недоступен; остались альтернативы. Чат: %s, поиск: %s, вариантов: %s.",
                            chat_id,
                            session.session_id,
                            len(session.audio_results),
                        )
                        self._send_session_message(
                            chat_id,
                            session,
                            "Не удалось скачать именно этот источник "
                            "(возможно, DRM или ограничение площадки). "
                            "Я не буду подменять песню случайной — выбери другой вариант:",
                        )
                        self._send_audio_results(
                            chat_id,
                            session,
                            session.audio_results,
                        )
                    else:
                        session.phase = "awaiting_clue"
                        session.awaiting_clue_expires_at = (
                            time.monotonic() + self._awaiting_clue_ttl_seconds
                        )
                        self._logger.warning(
                            "Скачивание не удалось, альтернативных источников нет. Чат: %s, поиск: %s.",
                            chat_id,
                            session.session_id,
                        )
                        self._send_session_message(
                            chat_id,
                            session,
                            "Источник выбранной песни недоступен, "
                            "а других вариантов не осталось. Пришли другую строчку "
                            "или уточни исполнителя — попробую найти другой источник.",
                            track_results=True,
                        )
                return

            # A reset/cancel between download completion and upload must
            # prevent the audio from being sent.
            if not self._is_current(chat_id, session):
                return

            upload_size_bytes = file_path.stat().st_size
            self._send_upload_chat_action_safely(chat_id, session, attempt_id)
            if not self._is_current(chat_id, session):
                return

            if file_path.stat().st_size > self._config.MAX_AUDIO_UPLOAD_BYTES:
                raise ValueError(
                    "Аудиофайл превышает допустимый размер для отправки в Telegram."
                )

            if not self._acquire_session_slot(
                self._music_upload_semaphore,
                session,
                timeout=20.0,
            ):
                self._logger.warning(
                    "[MUSIC][UPLOAD][DEFERRED] trace_id=%s chat=%s user=%s search=%s attempt=%s reason=upload_capacity_timeout",
                    session.trace_id,
                    chat_id,
                    session.owner_id,
                    session.session_id,
                    attempt_id,
                )
                if self._is_current(chat_id, session):
                    session.phase = "audio_candidates"
                    self._send_audio_results(
                        chat_id,
                        session,
                        session.audio_results,
                        include_new_search=bool(session.unavailable_sources),
                        notice=(
                            "Сейчас много одновременных отправок. "
                            "Выбери трек ещё раз чуть позже."
                        ),
                    )
                return

            try:
                with file_path.open("rb") as audio:
                    # Serialize only this session's final validity check and
                    # Telegram upload with cancellation/reset. Other users'
                    # sessions remain free to progress while this upload waits
                    # on the network.
                    with session.upload_lock:
                        with self._sessions_lock:
                            if (
                                self._sessions.get(
                                    self._session_storage_key(chat_id, session)
                                )
                                is not session
                                or session.cancel_event.is_set()
                            ):
                                return
                            # Cancellation uses the same lock. Once this flag is
                            # visible, the caller can accurately report that an
                            # in-flight Telegram upload may still complete.
                            session.upload_in_progress = True
                        self._logger.info(
                            "[MUSIC][UPLOAD][START] trace_id=%s chat=%s user=%s search=%s attempt=%s size_bytes=%s",
                            session.trace_id,
                            chat_id,
                            session.owner_id,
                            session.session_id,
                            attempt_id,
                            upload_size_bytes,
                        )
                        upload_started = True
                        try:
                            sent_audio = self._bot.send_audio(
                                chat_id,
                                audio=audio,
                                title=track.get("title"),
                                performer=track.get("artist"),
                                timeout=90,
                            )
                            if sent_audio is None:
                                raise RuntimeError(
                                    "Telegram did not return an upload confirmation."
                                )
                            # A returned Telegram Message confirms delivery.
                            # Set this before optional metadata/cache work so a
                            # later exception can never re-enable duplicate retry.
                            upload_confirmed = True
                            with self._sessions_lock:
                                session.upload_delivery_confirmed = True
                                session.upload_in_progress = False
                                if (
                                    self._sessions.get(
                                        self._session_storage_key(chat_id, session)
                                    )
                                    is session
                                ):
                                    # Never leave a confirmed track selectable if
                                    # optional Telegram metadata access later fails.
                                    session.audio_results.clear()
                                    session.results_message_id = None
                                    session.candidates = [
                                        {
                                            "id": str(
                                                track.get("id")
                                                or track.get("track_id")
                                                or ""
                                            ),
                                            "artist": str(
                                                track.get("artist") or ""
                                            ).strip(),
                                            "title": str(
                                                track.get("title") or ""
                                            ).strip(),
                                        }
                                    ]
                                    session.phase = "completed"
                                    session.awaiting_clue_expires_at = None
                            file_id = getattr(
                                getattr(sent_audio, "audio", None), "file_id", None
                            )
                            cache_identity = self._telegram_cache_identity(track)
                            cache_setter = getattr(
                                self._music_service, "cache_telegram_file_id", None
                            )
                            if file_id and cache_identity and callable(cache_setter):
                                try:
                                    cache_setter(
                                        str(track.get("source") or "unknown"),
                                        cache_identity,
                                        str(file_id),
                                        "best",
                                    )
                                except Exception:
                                    self._logger.warning(
                                        "[MUSIC][CACHE][FILE_ID_WRITE_FAILED]",
                                        exc_info=True,
                                    )

                        finally:
                            with self._sessions_lock:
                                session.upload_in_progress = False

            finally:
                self._music_upload_semaphore.release()

            self._finalize_download_success(
                chat_id,
                session,
                track,
                sent_audio,
                upload_size_bytes,
                message_id,
                attempt_id,
            )

        except Exception as exc:
            self._handle_download_execution_error(
                chat_id,
                session,
                track,
                message_id,
                attempt_id,
                upload_started,
                upload_confirmed,
                upload_size_bytes,
                exc,
            )

        finally:
            # Remove both the original download and the converted MP3,
            # including partial files left after cancellation.
            for prefix in download_prefixes:
                for candidate in Path(self._config.TEMP_DIR).glob(f"{prefix.name}*"):
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError:
                        self._logger.warning(
                            "Не удалось удалить временный музыкальный файл.",
                        )
