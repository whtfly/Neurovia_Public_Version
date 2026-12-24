"""Lyrics callback actions for the Telegram music router."""

from music.presentation.telegram.session_store import SessionStore


class MusicLyricsCallbackMixin:
    """Implement guarded Telegram callbacks for lyrics interactions."""

    def _lyrics_session_store(self):
        """Return the shared store, with a compatibility adapter for legacy routers."""
        store = getattr(self, "_session_store", None)
        if store is not None:
            return store
        store = SessionStore(
            session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0),
            anonymous_key_offset=0,
        )
        store.sessions = self._sessions
        store.lock = self._sessions_lock
        self._session_store = store
        return store

    def _handle_lyrics_candidate(self, call, action, chat_id, actor_id, scope_key):
        try:
            parts = action.removeprefix("lyrics:candidate:").split(":")
            if len(parts) != 4:
                raise ValueError("invalid lyrics candidate callback")
            session_raw, generation_raw, index_raw, owner_raw = parts
            generation = int(generation_raw)
            session_id = int(session_raw)
            candidate_index = int(index_raw)
            owner_id = int(owner_raw)
        except (TypeError, ValueError):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        if owner_id != actor_id:
            self._safe_answer_callback_query(self._bot, call.id)
            return
        session = self._current_session(chat_id, session_id, actor_id=actor_id)
        if (
            session is None
            or session.ui_generation != generation
            or session.phase != "lyrics_candidates"
            or session.results_message_id != call.message.message_id
            or not 0 <= candidate_index < len(session.candidates)
        ):
            self._safe_answer_callback_query(
                self._bot,
                call.id,
                text="Этот список уже устарел. Запусти поиск заново.",
            )
            return

        candidate = session.candidates[candidate_index]
        record = candidate.get("record")
        if not isinstance(record, dict):
            self._safe_answer_callback_query(
                self._bot, call.id, text="Не удалось открыть этот вариант."
            )
            return
        attempt_token = self._lyrics_session_store().transition(
            chat_id,
            session,
            "lyrics_candidates",
            "lyrics_candidate_selected",
            expected_message_id=call.message.message_id,
            require_message_match=True,
        )
        if attempt_token is None:
            self._safe_answer_callback_query(
                self._bot, call.id, text="Этот список уже устарел."
            )
            return

        def restore_selection() -> None:
            self._lyrics_session_store().rollback_transition(
                chat_id,
                session,
                attempt_token=attempt_token,
                expected_phase="lyrics_candidate_selected",
                restore_phase="lyrics_candidates",
            )

        self._safe_answer_callback_query(self._bot, call.id)
        self._record_user_callback(call)
        try:
            delivered = self._deliver_lyrics_record(
                chat_id,
                actor_id,
                scope_key,
                session,
                record,
                session.lyrics_mode,
                message_id=call.message.message_id,
            )
            if not delivered:
                restore_selection()
        except Exception as exc:
            restore_selection()
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_lookup"
                if session.lyrics_mode == "lyrics"
                else "lyrics_continue_lookup",
                "failed",
                session=session,
                track_id=str(record.get("id") or "-"),
                reason="selected_candidate_delivery_uncertain",
                error_type=type(exc).__name__,
            )
            self._logger.warning(
                "[MUSIC][LYRICS][CANDIDATE_DELIVERY_UNCERTAIN] "
                "trace_id=%s chat=%s session=%s",
                session.trace_id,
                chat_id,
                session.session_id,
                exc_info=True,
            )
        return

    def _handle_audio_lyrics(self, call, action, chat_id, actor_id):
        """Show lyrics for the delivered audio or a still-visible search result."""
        parts = action.removeprefix("audio:lyrics:").split(":")
        if len(parts) == 2:
            try:
                session_id, owner_id = map(int, parts)
            except (TypeError, ValueError):
                self._safe_answer_callback_query(self._bot, call.id)
                return
            if owner_id != actor_id:
                self._safe_answer_callback_query(self._bot, call.id)
                return
            session = self._current_session(
                chat_id, session_id, actor_id=actor_id
            )
            if session is None:
                self._safe_answer_callback_query(
                    self._bot, call.id,
                    text="Этот трек больше недоступен. Запусти новый поиск.",
                )
                return
            with session.ui_lock:
                candidate = session.candidates[0] if session.candidates else None
                if (
                    not self._is_current(chat_id, session)
                    or session.phase != "completed"
                    or session.completed_audio_message_id != call.message.message_id
                    or not isinstance(candidate, dict)
                    or not str(candidate.get("title") or "").strip()
                    or self._run_audio_lyrics_search is None
                ):
                    self._safe_answer_callback_query(
                        self._bot, call.id,
                        text="Этот трек больше недоступен. Запусти новый поиск.",
                    )
                    return
                try:
                    started = self._run_audio_lyrics_search(
                        chat_id, actor_id, session, candidate
                    )
                except Exception:
                    self._logger.warning(
                        "[MUSIC][RELATED][DELIVERED_AUDIO_LYRICS_START_FAILED] "
                        "chat=%s session=%s",
                        chat_id,
                        session.session_id,
                        exc_info=True,
                    )
                    started = False
            if not started:
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Не удалось запустить поиск текста."
                )
                return
            self._record_user_callback(call)
            self._safe_answer_callback_query(
                self._bot, call.id, text="Ищу текст песни…"
            )
            return

        try:
            session_raw, generation_raw, index_raw, owner_raw = parts
            session_id = int(session_raw)
            generation = int(generation_raw)
            index = int(index_raw)
            owner_id = int(owner_raw)
        except (TypeError, ValueError):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        if owner_id != actor_id:
            self._safe_answer_callback_query(self._bot, call.id)
            return
        session = self._current_session(chat_id, session_id, actor_id=actor_id)
        if session is None:
            self._safe_answer_callback_query(
                self._bot,
                call.id,
                text="Этот список уже устарел. Запусти поиск заново.",
            )
            return

        with session.ui_lock:
            if (
                session.phase != "audio_candidates"
                or session.ui_generation != generation
                or session.results_message_id != call.message.message_id
                or not 0 <= index < len(session.audio_results)
            ):
                self._safe_answer_callback_query(
                    self._bot,
                    call.id,
                    text="Этот список уже устарел. Запусти поиск заново.",
                )
                return
            track = session.audio_results[index]
            if (
                not isinstance(track, dict)
                or not str(track.get("artist") or "").strip()
                or not str(track.get("title") or "").strip()
                or self._run_audio_lyrics_search is None
            ):
                self._safe_answer_callback_query(
                    self._bot,
                    call.id,
                    text="Для этой записи не удалось определить песню.",
                )
                return
            try:
                started = self._run_audio_lyrics_search(
                    chat_id, actor_id, session, track
                )
            except Exception:
                self._logger.warning(
                    "[MUSIC][RELATED][AUDIO_TO_LYRICS_START_FAILED] chat=%s session=%s",
                    chat_id,
                    session.session_id,
                    exc_info=True,
                )
                started = False
        if not started:
            self._safe_answer_callback_query(
                self._bot, call.id, text="Не удалось запустить поиск текста."
            )
            return
        self._record_user_callback(call)
        self._safe_answer_callback_query(self._bot, call.id, text="Ищу текст песни…")

    def _handle_lyrics_audio(self, call, action, chat_id, actor_id, scope_key):
        """Search audio for the exact track currently shown in the lyrics screen."""
        try:
            track_id, owner_raw = action.removeprefix("lyrics:audio:").rsplit(":", 1)
            owner_id = int(owner_raw)
        except (TypeError, ValueError):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        if owner_id != actor_id:
            self._safe_answer_callback_query(self._bot, call.id)
            return
        session = self._current_session(chat_id, actor_id=actor_id)
        if session is None:
            self._safe_answer_callback_query(
                self._bot,
                call.id,
                text="Эта песня уже не активна. Открой текст заново.",
            )
            return

        with session.ui_lock:
            active_track_id = self._get_active_lyrics_track(scope_key)
            candidate = session.candidates[0] if session.candidates else None
            if (
                not self._is_current(chat_id, session)
                or session.phase != "completed"
                or active_track_id is None
                or str(active_track_id) != track_id
                or not isinstance(candidate, dict)
                or str(candidate.get("id") or "") != track_id
            ):
                self._safe_answer_callback_query(
                    self._bot,
                    call.id,
                    text="Эта песня уже не активна. Открой текст заново.",
                )
                return
            artist = str(candidate.get("artist") or "").strip()
            title = str(candidate.get("title") or "").strip()
            if not artist or not title:
                self._safe_answer_callback_query(
                    self._bot,
                    call.id,
                    text="Не удалось определить исполнителя и название.",
                )
                return
            try:
                self._search_audio(
                    chat_id,
                    session,
                    f"{artist} {title}",
                    expected={"artist": artist, "title": title},
                )
            except Exception:
                self._logger.warning(
                    "[MUSIC][RELATED][LYRICS_TO_AUDIO_FAILED] chat=%s session=%s",
                    chat_id,
                    session.session_id,
                    exc_info=True,
                )
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Не удалось запустить поиск аудио."
                )
                return
        self._record_user_callback(call)
        self._safe_answer_callback_query(self._bot, call.id, text="Ищу аудио…")

    def _handle_lyrics_audio_back(self, call, action, chat_id, actor_id, scope_key):
        """Restore the preserved audio result page from the lyrics screen."""
        try:
            track_id, owner_raw = action.removeprefix("lyrics:audio:back:").rsplit(
                ":", 1
            )
            owner_id = int(owner_raw)
        except (TypeError, ValueError):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        if owner_id != actor_id:
            self._safe_answer_callback_query(self._bot, call.id)
            return
        session = self._current_session(chat_id, actor_id=actor_id)
        if session is None:
            self._safe_answer_callback_query(
                self._bot, call.id, text="Аудиорезультаты больше недоступны."
            )
            return

        with session.ui_lock:
            candidate = session.candidates[0] if session.candidates else None
            if (
                not self._is_current(chat_id, session)
                or session.phase not in {"completed", "audio_candidates"}
                or not session.audio_results
                or not isinstance(candidate, dict)
                or str(candidate.get("id") or "") != track_id
                or str(self._get_active_lyrics_track(scope_key) or "") != track_id
                or self._send_audio_results is None
            ):
                self._safe_answer_callback_query(
                    self._bot, call.id, text="Аудиорезультаты больше недоступны."
                )
                return
            self._safe_answer_callback_query(self._bot, call.id)
            try:
                self._send_audio_results(chat_id, session, list(session.audio_results))
                try:
                    self._bot.delete_message(chat_id, call.message.message_id)
                except Exception:
                    self._logger.debug(
                        "[MUSIC][RELATED][LYRICS_SCREEN_DELETE_FAILED] chat=%s",
                        chat_id,
                        exc_info=True,
                    )
            except Exception:
                self._logger.warning(
                    "[MUSIC][RELATED][RESTORE_AUDIO_RESULTS_FAILED] chat=%s session=%s",
                    chat_id,
                    session.session_id,
                    exc_info=True,
                )
                return
        self._record_user_callback(call)

    def _handle_lyrics_page(
        self,
        call,
        action,
        chat_id,
        actor_id,
        scope_key,
        current_message_id,
        current_ui_state,
    ):
        try:
            track_id, page_value, owner_value = action.removeprefix(
                "lyrics:page:"
            ).rsplit(":", 2)
            page_index = int(page_value)
        except (ValueError, TypeError):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        if owner_value != str(actor_id):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        track_id = str(track_id).strip()
        active_track_id = self._get_active_lyrics_track(scope_key)
        if active_track_id is not None and str(active_track_id) != track_id:
            self._handle_stale_lyrics_callback(call, chat_id, track_id)
            return
        pages = self._restore_lyrics_track(scope_key, track_id) if track_id else []
        if not pages or not 0 <= page_index < len(pages):
            self._handle_stale_lyrics_callback(call, chat_id, track_id)
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_page",
                "stale",
                track_id=track_id,
                page=page_index + 1,
                total_pages=len(pages) or None,
                reason="cache_miss_or_invalid_page",
            )
            return
        self._safe_answer_callback_query(self._bot, call.id)
        self._record_user_callback(call)
        try:
            self._show_lyrics_page(
                chat_id,
                scope_key,
                track_id,
                page_index,
                call.message.message_id,
            )
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_page",
                "success",
                track_id=track_id,
                page=page_index + 1,
                total_pages=len(pages),
            )
        except Exception as exc:
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_page",
                "failed",
                track_id=track_id,
                page=page_index + 1,
                total_pages=len(pages),
                reason="telegram_edit_failed",
                error_type=type(exc).__name__,
            )
            self._logger.warning(
                "[MUSIC][LYRICS][PAGE_FAILED] trace_id=%s chat=%s",
                self._get_trace_id(),
                chat_id,
                exc_info=True,
            )
        return

    def _handle_lyrics_continue(
        self,
        call,
        action,
        chat_id,
        actor_id,
        scope_key,
        current_message_id,
        current_ui_state,
    ):
        if (
            current_message_id != call.message.message_id
            or current_ui_state != "lyrics_page"
        ):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        try:
            track_id, page_value, owner_value = action.removeprefix(
                "lyrics:continue:"
            ).rsplit(":", 2)
            current_page = int(page_value)
        except (ValueError, TypeError):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        if owner_value != str(actor_id):
            self._safe_answer_callback_query(self._bot, call.id)
            return
        active_track_id = self._get_active_lyrics_track(scope_key)
        if active_track_id is not None and str(active_track_id) != track_id:
            self._handle_stale_lyrics_callback(call, chat_id, track_id)
            return
        pages = self._restore_lyrics_track(scope_key, track_id)
        if not pages:
            self._handle_stale_lyrics_callback(call, chat_id, track_id)
            return
        self._safe_answer_callback_query(self._bot, call.id)
        self._record_user_callback(call)
        next_page = current_page + 1
        if next_page >= len(pages):
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_continue",
                "not_sent",
                track_id=track_id,
                page=current_page + 1,
                total_pages=len(pages),
                reason="end_of_available_lyrics",
            )
            return
        try:
            self._show_lyrics_page(
                chat_id,
                scope_key,
                track_id,
                next_page,
                call.message.message_id,
            )
        except Exception as exc:
            self._log_lyrics_event(
                chat_id,
                actor_id,
                "lyrics_continue",
                "failed",
                track_id=track_id,
                page=next_page + 1,
                total_pages=len(pages),
                reason="telegram_edit_failed",
                error_type=type(exc).__name__,
            )
            self._logger.warning(
                "[MUSIC][LYRICS][CONTINUE_FAILED] trace_id=%s chat=%s",
                self._get_trace_id(),
                chat_id,
                exc_info=True,
            )
            return
        self._log_lyrics_event(
            chat_id,
            actor_id,
            "lyrics_continue",
            "success",
            track_id=track_id,
            page=next_page + 1,
            total_pages=len(pages),
        )
        return
