"""Song-candidate callback handling for the Telegram music router."""


class MusicSongCandidateCallbackMixin:
    """Handle one-time song candidate selection and audio search dispatch."""

    def handle_song_candidate(self, call):
        """Validate and dispatch one selected lyrics-derived song candidate."""
        self._safe_answer_callback_query(self._bot, call.id)
        chat_id = call.message.chat.id
        actor_id = getattr(call.from_user, "id", None)
        if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
            return

        try:
            parts = call.data.split(":")
            if len(parts) != 4 or parts[0] != "song":
                return
            _, session_raw, generation_raw, index_raw = parts
            session_id = int(session_raw)
            generation = int(generation_raw)
            index = int(index_raw)
        except (TypeError, ValueError):
            return

        session = self._current_session(
            chat_id,
            session_id,
            actor_id=actor_id,
        )
        if session is None:
            self._bot.send_message(chat_id, "Этот поиск уже отменён. Запусти новый.")
            return
        if session.ui_generation != generation:
            self._bot.send_message(
                chat_id, "Этот список уже устарел. Запусти поиск заново."
            )
            return

        session_key_value = self._session_storage_key(chat_id, session)
        original_candidates = []
        with self._sessions_lock:
            valid_owner = (
                isinstance(session.owner_id, int)
                and not isinstance(session.owner_id, bool)
                and session.owner_id > 0
                and session.owner_id == actor_id
            )
            if (
                self._sessions.get(session_key_value) is not session
                or session.cancel_event.is_set()
                or session.results_message_id != call.message.message_id
                or not valid_owner
            ):
                invalid_session = True
                already_selected = False
            elif session.phase in {
                "song_candidate_selecting",
                "audio_search",
                "audio_candidates",
                "download_queued",
                "downloading",
            }:
                invalid_session = False
                already_selected = True
            elif session.phase != "song_candidates" or not 0 <= index < len(
                session.candidates
            ):
                invalid_session = True
                already_selected = False
            else:
                invalid_session = False
                already_selected = False
                original_candidates = list(session.candidates)
                song = dict(session.candidates[index])
                attempt_token = self._session_store.transition(
                    chat_id,
                    session,
                    "song_candidates",
                    "song_candidate_selecting",
                    expected_message_id=call.message.message_id,
                    require_message_match=True,
                )
                if attempt_token is None:
                    invalid_session = True

        if already_selected:
            return
        if invalid_session:
            self._bot.send_message(chat_id, "Этот поиск уже отменён. Запусти новый.")
            return

        def restore_candidate_selection() -> None:
            """Restore the candidate list when admission or dispatch fails."""
            with self._sessions_lock:
                if (
                    self._sessions.get(session_key_value) is session
                    and session.phase == "song_candidate_selecting"
                ):
                    restored = self._session_store.rollback_transition(
                        chat_id,
                        session,
                        attempt_token=attempt_token,
                        expected_phase="song_candidate_selecting",
                        restore_phase="song_candidates",
                    )
                    if restored:
                        session.candidates = list(original_candidates)

        try:
            self._record_user_callback(call)
            guard_id, allowed = self._acquire_music_request(
                chat_id,
                actor_id,
                len(call.data or ""),
                check_min_interval=False,
            )
        except Exception:
            restore_candidate_selection()
            raise
        if not allowed:
            restore_candidate_selection()
            return

        with self._sessions_lock:
            selection_is_current = (
                self._sessions.get(session_key_value) is session
                and not session.cancel_event.is_set()
                and session.phase == "song_candidate_selecting"
            )
            if selection_is_current:
                session.guard_user_id = guard_id
                session.candidates = [song]

        if not selection_is_current:
            return

        self._logger.info(
            "Выбран вариант песни из списка совпадений. Чат: %s, поиск: %s, вариант: %s.",
            chat_id,
            session.session_id,
            index + 1,
        )
        artist = str(song.get("artist") or "").strip()
        title = str(song.get("title") or "").strip()
        query = (
            f"{self._clean_provider_query_part(artist)} "
            f"{self._clean_provider_query_part(title)}"
        ).strip()

        try:
            if not query:
                restore_candidate_selection()
                self._release_unowned_session_guard(session)
                return

            self._ai_service.remember_song(
                chat_id,
                {
                    "artist": artist or None,
                    "title": title,
                    "url": song.get("url", ""),
                },
                actor_id=actor_id,
            )

            if not self._is_current(chat_id, session):
                self._release_unowned_session_guard(session)
                return

            with session.ui_lock:
                if (
                    not self._is_current(chat_id, session)
                    or session.cancel_event.is_set()
                    or session.phase != "song_candidate_selecting"
                ):
                    self._release_unowned_session_guard(session)
                    return
                message_id = call.message.message_id
                edit_message_text = getattr(self._bot, "edit_message_text", None)
                if (
                    callable(edit_message_text)
                    and session.results_message_id == message_id
                ):
                    try:
                        status_text = (
                            f"Ищу аудио: {artist} — {title}"
                            if artist
                            else f"Ищу аудио: {title}"
                        )
                        edit_message_text(
                            status_text,
                            chat_id=chat_id,
                            message_id=message_id,
                            reply_markup=None,
                        )
                    except Exception:
                        # An edit timeout is ambiguous. Keep the old message ID
                        # so the next session-owned status can safely replace it.
                        self._logger.warning(
                            "[MUSIC][UI][CANDIDATE_STATUS_EDIT_FAILED] "
                            "chat=%s search=%s message_id=%s",
                            chat_id,
                            session.session_id,
                            message_id,
                            exc_info=True,
                        )
                    else:
                        session.ui_message_ids.add(message_id)
                        session.status_message_id = message_id
                        session.results_message_id = None
            self._search_audio(
                chat_id,
                session,
                query,
                song_candidates=[
                    {
                        "artist": artist,
                        "title": title,
                    }
                ],
            )
        except Exception:
            restore_candidate_selection()
            self._release_unowned_session_guard(session)
            raise
