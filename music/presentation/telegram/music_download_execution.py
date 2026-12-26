"""Execution phase of the Telegram music download workflow."""

import os
import re
import time
import uuid
from pathlib import Path

from music.application.metadata_enrichment import select_ai_artist_for_title
from music.domain.metadata_sanitizer import clean_artist_name, sanitize_track_metadata
from music.domain.models.search_deadline import SearchDeadline
from music.domain.text_normalization import normalize_match_text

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

    @staticmethod
    def _is_retryable_upload_error(exc: BaseException) -> bool:
        """Retry only errors proving that the Telegram connection was not established."""
        error_types = {cls.__name__ for cls in type(exc).__mro__}
        if any(
            "ReadTimeout" in error_type or "WriteTimeout" in error_type
            for error_type in error_types
        ):
            # Once request/response I/O may have started, delivery is ambiguous.
            return False

        message = str(exc).casefold()
        if any(
            marker in message
            for marker in (
                "read timed out",
                "read operation timed out",
                "readtimeout",
                "write timed out",
                "write operation timed out",
                "writetimeout",
            )
        ):
            return False

        return bool(
            error_types.intersection(
                {
                    "ConnectTimeout",
                    "NewConnectionError",
                }
            )
        )

    @staticmethod
    def _track_metadata(track: dict):
        """Prefer canonical identity over raw provider titles for delivery metadata."""
        canonical_title = str(track.get("canonical_title") or "").strip()
        title = canonical_title or str(
            track.get("display_title") or track.get("title") or ""
        ).strip()
        version_label = str(track.get("version_label") or "").strip()
        if (
            canonical_title
            and version_label
            and version_label.casefold() not in canonical_title.casefold()
        ):
            title = f"{canonical_title} ({version_label})"
        artist = (
            track.get("canonical_artist")
            or track.get("display_artist")
            or track.get("artist")
        )
        return sanitize_track_metadata(
            title,
            artist,
            preserve_parsed_artist=not bool(canonical_title),
        )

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
    def _safe_filename_component(value: object, fallback: str) -> str:
        """Reduce provider metadata to a bounded filename component."""
        component = re.sub(
            r"[^A-Za-zА-Яа-яЁё0-9._-]+",
            "_",
            str(value or ""),
        ).strip("._-")
        component = component[:32].rstrip("._-")
        return component or fallback

    @staticmethod
    def _set_track_artist(track: dict, artist: object, source: str) -> bool:
        """Apply one confirmed artist to provider, ID3, and Telegram metadata."""
        cleaned = clean_artist_name(artist)
        if not cleaned:
            return False
        metadata = sanitize_track_metadata(
            track.get("canonical_title")
            or track.get("display_title")
            or track.get("title"),
            cleaned,
            preserve_parsed_artist=not bool(track.get("canonical_title")),
        )
        track.update(
            {
                "artist": cleaned,
                "raw_artist": cleaned,
                "canonical_artist": metadata.canonical_artist or cleaned,
                "display_artist": metadata.display_artist or cleaned,
                "artist_verified": True,
                "artist_enriched_from": source,
            }
        )
        return True

    def _artist_from_lyrics_resolution(
        self,
        track: dict,
        session: MusicSearchSession,
    ) -> str | None:
        """Reuse the already-resolved lyric identity when the audio title is exact."""
        target_title = self._track_metadata(track).canonical_title
        target_key = normalize_match_text(target_title)
        if not target_key:
            return None

        matching_artists: dict[str, str] = {}
        for candidate in session.candidates:
            if not isinstance(candidate, dict):
                continue
            if (
                candidate.get("_llm_resolved") is True
                and candidate.get("_lrclib_verified") is not True
                and candidate.get("_catalog_confirmed") is not True
            ):
                continue
            candidate_artist = clean_artist_name(
                candidate.get("canonical_artist") or candidate.get("artist")
            )
            if not candidate_artist:
                continue
            candidate_title = sanitize_track_metadata(
                candidate.get("canonical_title")
                or candidate.get("display_title")
                or candidate.get("title"),
                candidate_artist,
                preserve_parsed_artist=not bool(candidate.get("canonical_title")),
            ).canonical_title
            if normalize_match_text(candidate_title) != target_key:
                continue
            artist_key = normalize_match_text(candidate_artist)
            matching_artists[artist_key] = candidate_artist

        if len(matching_artists) != 1:
            return None
        return next(iter(matching_artists.values()))

    def _enrich_missing_track_artist(
        self,
        track: dict,
        session: MusicSearchSession,
    ) -> None:
        """Recover a missing artist from session evidence, LRCLIB, then bounded AI."""
        if clean_artist_name(
            track.get("canonical_artist") or track.get("artist")
        ):
            return
        resolution_artist = self._artist_from_lyrics_resolution(track, session)
        if resolution_artist and self._set_track_artist(
            track, resolution_artist, "lyrics_resolution"
        ):
            self._logger.info(
                "[MUSIC][DOWNLOAD][ARTIST_RECOVERED] source=lyrics_resolution"
            )
            return

        title = str(
            track.get("canonical_title")
            or track.get("display_title")
            or track.get("title")
            or ""
        ).strip()
        if not title or session.cancel_event.is_set():
            return

        lyrics_service = getattr(self, "_lyrics_service", None)
        ai_client_configured = bool(getattr(lyrics_service, "client", None))
        resolver_models = getattr(
            lyrics_service, "_groq_lyrics_resolver_models", ()
        )
        self._logger.info(
            "[MUSIC][DOWNLOAD][ARTIST_ENRICHMENT_STARTED] "
            "title=%r source=%s lyrics_service=%s ai_client=%s ai_models=%s",
            title,
            track.get("source", "unknown"),
            lyrics_service is not None,
            ai_client_configured,
            len(resolver_models) if isinstance(resolver_models, (tuple, list)) else 0,
        )
        find_record = getattr(lyrics_service, "find_lyrics_record", None)
        if callable(find_record):
            try:
                record = find_record(
                    title,
                    cancel_event=session.cancel_event,
                    require_lyrics=False,
                    deadline=SearchDeadline.after(1.5),
                    track_name=title,
                )
            except Exception:
                record = None
                self._logger.debug(
                    "[MUSIC][DOWNLOAD][ARTIST_LOOKUP_FAILED]",
                    exc_info=True,
                )
            if not isinstance(record, dict):
                self._logger.info(
                    "[MUSIC][DOWNLOAD][ARTIST_LRCLIB_MISS] title=%r",
                    title,
                )
            if (
                isinstance(record, dict)
                and str(record.get("id") or "").strip()
                and not session.cancel_event.is_set()
            ):
                record_title = str(
                    record.get("trackName") or record.get("title") or ""
                ).strip()
                record_artist = clean_artist_name(
                    record.get("artistName") or record.get("artist")
                )
                if (
                    record_artist
                    and normalize_match_text(
                        sanitize_track_metadata(
                            record_title, record_artist
                        ).canonical_title
                    )
                    == normalize_match_text(
                        sanitize_track_metadata(
                            title, preserve_parsed_artist=False
                        ).canonical_title
                    )
                    and self._set_track_artist(
                        track, record_artist, "lyrics_catalog"
                    )
                ):
                    self._logger.info(
                        "[MUSIC][DOWNLOAD][ARTIST_RECOVERED] source=lyrics_catalog"
                    )
                    return

        resolve_artist = getattr(
            lyrics_service, "resolve_artist_for_track_title", None
        )
        if session.cancel_event.is_set():
            self._logger.info(
                "[MUSIC][DOWNLOAD][ARTIST_AI_SKIPPED] reason=session_cancelled"
            )
            return
        if not callable(resolve_artist):
            self._logger.warning(
                "[MUSIC][DOWNLOAD][ARTIST_AI_SKIPPED] "
                "reason=resolver_unavailable lyrics_service=%s",
                lyrics_service is not None,
            )
            return
        clues = getattr(session, "clues", None)
        query_hint = (
            " ".join(str(clue).strip() for clue in clues[-2:] if str(clue).strip())
            if isinstance(clues, list)
            else ""
        )
        try:
            resolution = resolve_artist(
                title,
                query_hint=query_hint,
                cancel_event=session.cancel_event,
                deadline=SearchDeadline.after(1.8),
            )
        except Exception as exc:
            self._logger.warning(
                "[MUSIC][DOWNLOAD][ARTIST_AI_RESOLUTION_FAILED] "
                "title=%r error_type=%s",
                title,
                type(exc).__name__,
            )
            return
        if session.cancel_event.is_set():
            return
        artist = select_ai_artist_for_title(title, resolution)
        if artist and self._set_track_artist(track, artist, "title_llm"):
            self._logger.info(
                "[MUSIC][DOWNLOAD][ARTIST_RECOVERED] "
                "source=title_llm artist=%r title=%r",
                artist,
                title,
            )
        else:
            self._logger.warning(
                "[MUSIC][DOWNLOAD][ARTIST_AI_UNRESOLVED] "
                "title=%r response_received=%s confidence=%s response_title_match=%s "
                "client_configured=%s model_count=%s",
                title,
                isinstance(resolution, dict),
                str(resolution.get("confidence") or "missing")
                if isinstance(resolution, dict)
                else "missing",
                bool(
                    isinstance(resolution, dict)
                    and normalize_match_text(resolution.get("title") or "")
                    == normalize_match_text(title)
                ),
                ai_client_configured,
                len(resolver_models)
                if isinstance(resolver_models, (tuple, list))
                else 0,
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
        if not self._is_current(chat_id, session) or session.upload_delivery_confirmed:
            return None, True
        metadata = self._track_metadata(track)
        send_title = metadata.display_title
        send_artist = clean_artist_name(metadata.display_artist)
        track = {
            **track,
            "title": send_title,
            "artist": send_artist,
            "canonical_title": metadata.canonical_title,
            "canonical_artist": metadata.canonical_artist,
            "display_title": send_title,
            "display_artist": send_artist,
        }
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
                        or session.upload_delivery_confirmed
                    ):
                        return None, True
                    session.upload_in_progress = True
                try:
                    upload_started = True
                    try:
                        sent_audio = self._bot.send_audio(
                            chat_id,
                            audio=file_id,
                            title=send_title,
                            performer=send_artist,
                            timeout=60,
                        )
                    except Exception as upload_error:
                        if (
                            self._is_invalid_cached_file_id(upload_error)
                            or not self._is_retryable_upload_error(upload_error)
                            or session.cancel_event.is_set()
                            or not self._is_current(chat_id, session)
                        ):
                            raise
                        self._logger.warning(
                            "[MUSIC][CACHE][UPLOAD_NETWORK_RETRY] "
                            "trace_id=%s chat=%s search=%s attempt=%s",
                            session.trace_id,
                            chat_id,
                            session.session_id,
                            attempt_id,
                        )
                        if session.cancel_event.is_set():
                            raise
                        if session.cancel_event.wait(1.0):
                            raise
                        if session.cancel_event.is_set() or not self._is_current(
                            chat_id, session
                        ):
                            raise
                        sent_audio = self._bot.send_audio(
                            chat_id,
                            audio=file_id,
                            title=send_title,
                            performer=send_artist,
                            timeout=60,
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
                                    "artist": send_artist or "",
                                    "title": send_title,
                                    "canonical_artist": metadata.canonical_artist or "",
                                    "canonical_title": metadata.canonical_title,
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
            if not self._is_current(chat_id, session) or session.upload_delivery_confirmed:
                return

            self._enrich_missing_track_artist(track, session)
            metadata = self._track_metadata(track)
            send_title = metadata.display_title
            send_artist = clean_artist_name(metadata.display_artist)
            track = {
                **track,
                "title": send_title,
                "artist": send_artist,
                "canonical_title": metadata.canonical_title,
                "canonical_artist": metadata.canonical_artist,
                "display_title": send_title,
                "display_artist": send_artist,
            }

            with self._sessions_lock:
                if (
                    self._sessions.get(self._session_storage_key(chat_id, session))
                    is not session
                    or session.cancel_event.is_set()
                    or session.upload_delivery_confirmed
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

            title_component = self._safe_filename_component(
                track.get("display_title") or track.get("title"),
                "track",
            )
            artist_component = self._safe_filename_component(
                track.get("display_artist") or track.get("artist"),
                "artist",
            )
            base_path = Path(self._config.TEMP_DIR) / (
                f"dl_{chat_id}_{session.session_id}_{attempt_id}_"
                f"{title_component}_{artist_component}_{uuid.uuid4().hex[:8]}"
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
                        with session.ui_lock:
                            if (
                                not self._is_current(chat_id, session)
                                or session.cancel_event.is_set()
                            ):
                                return
                            session.results_message_id = None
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
                                        "[MUSIC][SESSION][CLUE_MODE_ACTIVATION_FAILED] "
                                        "chat=%s session=%s",
                                        chat_id,
                                        session.session_id,
                                        exc_info=True,
                                    )
                                    session.phase = "awaiting_clue"
                                    session.awaiting_clue_expires_at = (
                                        time.monotonic()
                                        + self._awaiting_clue_ttl_seconds
                                    )
                            else:
                                session.phase = "awaiting_clue"
                                session.awaiting_clue_expires_at = (
                                    time.monotonic()
                                    + self._awaiting_clue_ttl_seconds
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
                            track_results=False,
                        )
                return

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
                    with session.upload_lock:
                        with self._sessions_lock:
                            if (
                                self._sessions.get(
                                    self._session_storage_key(chat_id, session)
                                )
                                is not session
                                or session.cancel_event.is_set()
                                or session.upload_delivery_confirmed
                            ):
                                return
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
                            try:
                                sent_audio = self._bot.send_audio(
                                    chat_id,
                                    audio=audio,
                                    title=send_title,
                                    performer=send_artist,
                                    timeout=60,
                                )
                            except Exception as upload_error:
                                if not self._is_retryable_upload_error(upload_error):
                                    raise
                                if (
                                    session.cancel_event.is_set()
                                    or not self._is_current(chat_id, session)
                                ):
                                    raise
                                self._logger.warning(
                                    "[MUSIC][UPLOAD][NETWORK_RETRY] "
                                    "trace_id=%s chat=%s search=%s attempt=%s",
                                    session.trace_id,
                                    chat_id,
                                    session.session_id,
                                    attempt_id,
                                )
                                audio.seek(0)
                                if session.cancel_event.is_set():
                                    raise
                                if session.cancel_event.wait(1.0):
                                    raise
                                if session.cancel_event.is_set() or not self._is_current(
                                    chat_id, session
                                ):
                                    raise
                                sent_audio = self._bot.send_audio(
                                    chat_id,
                                    audio=audio,
                                    title=send_title,
                                    performer=send_artist,
                                    timeout=60,
                                )
                            if sent_audio is None:
                                raise RuntimeError(
                                    "Telegram did not return an upload confirmation."
                                )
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
                                    session.audio_results.clear()
                                    session.results_message_id = None
                                    session.candidates = [
                                        {
                                            "id": str(
                                                track.get("id")
                                                or track.get("track_id")
                                                or ""
                                            ),
                                            "artist": send_artist or "",
                                            "title": send_title,
                                            "canonical_artist": metadata.canonical_artist or "",
                                            "canonical_title": metadata.canonical_title,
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
            temp_dir = Path(self._config.TEMP_DIR)
            if temp_dir.is_dir():
                for prefix in download_prefixes:
                    try:
                        for candidate in temp_dir.iterdir():
                            if candidate.name.startswith(prefix.name) and (
                                candidate.is_file() or candidate.is_symlink()
                            ):
                                try:
                                    candidate.unlink(missing_ok=True)
                                except OSError:
                                    self._logger.warning(
                                        "Не удалось удалить временный музыкальный файл.",
                                    )
                    except OSError:
                        self._logger.warning(
                            "Не удалось очистить каталог временных музыкальных файлов.",
                        )
