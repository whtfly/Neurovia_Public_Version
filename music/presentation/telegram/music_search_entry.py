"""Entry workflow for accepted Telegram music search requests."""

from __future__ import annotations

import html
import logging
import re
from collections.abc import Callable

from music.application.search_intent import (
    MAX_MUSIC_CLUE_LENGTH,
    is_gibberish_or_spam_input,
    is_keyboard_spam_input,
)
from music.domain.direct_music_url import (
    is_direct_music_playlist_url,
    parse_direct_music_url,
)
from music.presentation.telegram.session import MusicSearchSession


_INVALID_MUSIC_INPUT_MESSAGE = "Напиши название трека или имя исполнителя буквами."
_UNSUPPORTED_MUSIC_SITE_MESSAGE = (
    "Этот сайт не поддерживается — отправь название трека или ссылку с YouTube / SoundCloud"
)
_DIRECT_PLAYLIST_MESSAGE = (
    "Ролик слишком длинный (больше 15 минут) или это плейлист — пришли ссылку на конкретный трек"
)


def _is_direct_playlist_url(url: str, provider: str) -> bool:
    """Keep the Telegram entry API while delegating URL policy to domain."""
    return is_direct_music_playlist_url(url, provider)


def _parse_direct_music_url(value: str) -> tuple[str, str] | None:
    """Keep the Telegram entry API while delegating URL policy to domain."""
    return parse_direct_music_url(value)


class MusicSearchEntryWorkflow:
    """Validate/admit a request, create its session, and dispatch a search path."""

    def __init__(
        self,
        *,
        bot,
        request_guard,
        is_shutdown: Callable[[], bool],
        acquire_music_request: Callable[..., tuple[object, bool]],
        delete_music_screen: Callable[..., None],
        cancel_music_search: Callable[..., bool],
        create_session: Callable[..., MusicSearchSession],
        set_session_id: Callable[[int], None],
        music_service,
        clean_provider_query_part: Callable[[object], str],
        clear_session_guard: Callable[[MusicSearchSession], None],
        release_unowned_session_guard: Callable[[MusicSearchSession], None],
        send_session_message: Callable[..., object],
        search_audio: Callable[..., None],
        extract_artist_search_query: Callable[[str], str | None],
        run_lyrics_search: Callable[[int, MusicSearchSession, str], None],
        clean_music_clue: Callable[[str], str],
        is_music_feedback_only: Callable[[str], bool],
        logger: logging.Logger,
        defer_until_after_handler: Callable[..., None] | None = None,
    ) -> None:
        self._bot = bot
        self._request_guard = request_guard
        self._is_shutdown = is_shutdown
        self._acquire_music_request = acquire_music_request
        self._delete_music_screen = delete_music_screen
        self._cancel_music_search = cancel_music_search
        self._create_session = create_session
        self._set_session_id = set_session_id
        self._music_service = music_service
        self._clean_provider_query_part = clean_provider_query_part
        self._clear_session_guard = clear_session_guard
        self._release_unowned_session_guard = release_unowned_session_guard
        self._send_session_message = send_session_message
        self._search_audio = search_audio
        self._extract_artist_search_query = extract_artist_search_query
        self._run_lyrics_search = run_lyrics_search
        self._clean_music_clue = clean_music_clue
        self._is_music_feedback_only = is_music_feedback_only
        self._logger = logger
        self._defer_until_after_handler = defer_until_after_handler

    def _defer_action(self, action: Callable[..., object], **kwargs) -> None:
        """Defer Telegram side effects through the outer request integration."""
        if not callable(self._defer_until_after_handler):
            raise RuntimeError(
                "defer_until_after_handler must be provided by the Telegram integration"
            )
        self._defer_until_after_handler(action, **kwargs)

    def execute_music_search(
        self,
        chat_id: int,
        raw_query: str,
        *,
        direct_track: dict[str, str] | None = None,
        actor_id: int | None = None,
        guard_checked: bool = False,
        on_admitted: Callable[[], None] | None = None,
        on_rejected: Callable[[], None] | None = None,
        admission_context=None,
    ) -> None:
        """Begin a lyric-led search or a direct search for a known track.

        When an AdmissionContext is supplied, it owns category admission
        and any transferred RequestGuard slot. The workflow adds the
        music_search sublimit without replacing the primary decision. Without
        a context, guard_checked preserves the legacy transferred-reservation
        contract. MusicTaskQueue owns worker concurrency and does not reserve
        the general RequestGuard slot again.
        """
        # None previously meant "cancel every user's session" inside
        # cancel_music_search. Use a dedicated anonymous scope instead.
        if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
            actor_id = 0

        def notify_admitted() -> None:
            """Log the incoming message only after the music request is accepted."""
            if callable(on_admitted):
                try:
                    on_admitted()
                except Exception:
                    self._logger.exception(
                        "Не удалось записать принятое входящее сообщение."
                    )

        def notify_rejected() -> None:
            """Return a callback selection lease when request admission fails."""
            if callable(on_rejected):
                try:
                    on_rejected()
                except Exception:
                    self._logger.exception(
                        "Не удалось восстановить отклонённый callback музыкального поиска."
                    )

        guard_id = None
        if guard_checked and self._request_guard is not None:
            guard_id = actor_id if actor_id > 0 else abs(chat_id)

        def release_transferred_guard() -> None:
            """Release the upstream request reservation exactly once."""
            nonlocal guard_id
            if admission_context is not None:
                if getattr(admission_context, "transferred_to_background", False):
                    admission_context.release_background(self._request_guard)
                else:
                    admission_context.release(self._request_guard)
                guard_id = None
            elif guard_id is not None and self._request_guard is not None:
                self._request_guard.release(guard_id)
                guard_id = None

        direct_url = _parse_direct_music_url(raw_query)
        if is_gibberish_or_spam_input(raw_query) and direct_url is None:
            notify_rejected()
            release_transferred_guard()
            self._bot.send_message(chat_id, _INVALID_MUSIC_INPUT_MESSAGE)
            return

        if self._is_shutdown():
            notify_rejected()
            release_transferred_guard()
            self._bot.send_message(
                chat_id, "Музыкальный поиск сейчас завершает работу. Попробуй позже."
            )
            return
        query = self._clean_music_clue(raw_query)
        if not query:
            notify_rejected()
            release_transferred_guard()
            self._logger.info(
                "Поиск музыки не запущен: пустой запрос. Чат: %s.", chat_id
            )
            self._bot.send_message(
                chat_id, _INVALID_MUSIC_INPUT_MESSAGE
            )
            return

        direct_url = _parse_direct_music_url(raw_query)
        has_url_scheme = bool(re.search(r"https?://", raw_query or "", re.IGNORECASE))
        if has_url_scheme and (direct_url is None or not direct_url[0]):
            notify_rejected()
            release_transferred_guard()
            self._bot.send_message(chat_id, _UNSUPPORTED_MUSIC_SITE_MESSAGE)
            return
        if direct_url is not None and _is_direct_playlist_url(*direct_url):
            notify_rejected()
            release_transferred_guard()
            self._bot.send_message(chat_id, _DIRECT_PLAYLIST_MESSAGE)
            return

        if not any(character.isalnum() for character in query):
            notify_rejected()
            release_transferred_guard()
            self._logger.info(
                "[MUSIC][SESSION][REJECTED] chat=%s reason=no_alphanumeric_input",
                chat_id,
            )
            self._bot.send_message(chat_id, _INVALID_MUSIC_INPUT_MESSAGE)
            return

        if len(query) > MAX_MUSIC_CLUE_LENGTH:
            notify_rejected()
            release_transferred_guard()
            self._logger.info(
                "[MUSIC][SESSION][REJECTED] chat=%s reason=query_too_long query_len=%s",
                chat_id,
                len(query),
            )
            self._bot.send_message(
                chat_id,
                "Запрос слишком длинный. Максимальная длина — 500 символов.",
            )
            return

        if self._is_music_feedback_only(query):
            notify_rejected()
            release_transferred_guard()
            self._logger.info(
                "Запрос на поиск не запущен: сообщение распознано как отказ от варианта. Чат: %s.",
                chat_id,
            )
            self._bot.send_message(
                chat_id,
                "Понял, это отказ от предыдущего варианта. Пришли ещё одну строчку или имя исполнителя.",
            )
            return

        if admission_context is not None:
            try:
                primary_decision = admission_context.guard_decision
                if primary_decision is None:
                    primary_decision = admission_context.acquire_category(
                        self._request_guard,
                        category="music",
                        content_length=len(raw_query or ""),
                        count_request=True,
                        # The bounded MusicTaskQueue owns worker concurrency;
                        # this direct entry only needs category admission.
                        reserve_concurrency=False,
                        defer_limit_warning=True,
                    )
                elif admission_context.category != "music":
                    primary_decision = admission_context.reclassify(
                        self._request_guard,
                        target_category="music",
                        content_length=len(raw_query or ""),
                    )
                if not primary_decision.allowed:
                    notify_rejected()
                    release_transferred_guard()
                    if not getattr(primary_decision, "moderation_handled", False):
                        limit = getattr(primary_decision, "limit_value", None) or 9
                        count = getattr(primary_decision, "limit_count", None) or limit + 1
                        message = (
                            f"Использовано {count} из {limit} музыкальных действий за минуту. "
                            "Попробуй снова после обновления лимита."
                        )
                        self._defer_action(
                            lambda: self._bot.send_message(chat_id, message),
                            preserve_on_rejection=True,
                        )
                    return
                search_decision = admission_context.acquire_additional_category(
                    self._request_guard,
                    category="music_search",
                    content_length=len(raw_query or ""),
                    defer_limit_warning=True,
                )
            except Exception:
                notify_rejected()
                release_transferred_guard()
                raise
            if not search_decision.allowed:
                notify_rejected()
                try:
                    admission_context.flush_deferred_warning(self._request_guard)
                finally:
                    release_transferred_guard()
                if not getattr(search_decision, "moderation_handled", False):
                    limit = getattr(search_decision, "limit_value", None) or 3
                    count = getattr(search_decision, "limit_count", None) or limit + 1
                    message = (
                        f"Использовано {count} из {limit} поисков музыки за минуту. "
                        "Попробуй снова после обновления лимита."
                    )
                    self._defer_until_after_handler(
                        lambda: self._bot.send_message(chat_id, message),
                        preserve_on_rejection=True,
                    )
                return
            admission_context.flush_deferred_warning(self._request_guard)
        elif guard_checked:
            # Compatibility path for callers that transfer a raw RequestGuard
            # reservation without an AdmissionContext.
            try:
                _, allowed = self._acquire_music_request(
                    chat_id,
                    actor_id,
                    len(raw_query or ""),
                    transferred_reservation=True,
                )
            except Exception:
                notify_rejected()
                release_transferred_guard()
                raise
            if not allowed:
                notify_rejected()
                release_transferred_guard()
                return
        else:
            try:
                guard_id, allowed = self._acquire_music_request(
                    chat_id, actor_id, len(raw_query or "")
                )
            except Exception:
                notify_rejected()
                raise
            if not allowed:
                notify_rejected()
                return

        notify_admitted()
        upload_may_complete = False

        try:
            self._delete_music_screen(chat_id, actor_id=actor_id)
            if actor_id > 0:
                upload_may_complete = bool(
                    self._cancel_music_search(chat_id, actor_id=actor_id)
                )
            session = self._create_session(chat_id, [query], actor_id=actor_id)
        except Exception:
            # A transferred lease must not leak if session initialization
            # fails before a worker can take ownership of it.
            release_transferred_guard()
            raise

        if admission_context is not None:
            # AdmissionContext owns the slot regardless of whether it was
            # acquired here or transferred from the AI classification path.
            # MusicTaskQueue has its own bounded worker capacity.
            if admission_context.transferred_to_background:
                admission_context.release_background(self._request_guard)
            else:
                admission_context.release(self._request_guard)
        elif guard_checked and guard_id is not None and self._request_guard is not None:
            # Legacy callers transfer a raw RequestGuard reservation.
            self._request_guard.release(guard_id)

        session.guard_user_id = guard_id
        # Ownership has moved from this function to the new session.
        guard_id = None
        self._set_session_id(session.session_id)
        self._logger.info(
            "Создана сессия поиска музыки. Чат: %s, поиск: %s.",
            chat_id,
            session.session_id,
        )

        upload_warning = (
            "Предыдущая отправка аудио уже началась и может завершиться отдельно.\n\n"
            if upload_may_complete
            else ""
        )

        if is_keyboard_spam_input(query):
            self._logger.info(
                "[MUSIC][SEARCH][KEYBOARD_SPAM_DIRECT_AUDIO] chat=%s search=%s",
                chat_id,
                session.session_id,
            )
            try:
                status_message = self._send_session_message(
                    chat_id,
                    session,
                    f"{upload_warning}Ищу «{query}»…",
                    track_status=True,
                )
                if status_message is None:
                    self._release_unowned_session_guard(session)
                    return
            except Exception:
                self._release_unowned_session_guard(session)
                raise
            # MusicSearch applies the strict 900-second candidate duration cap.
            self._search_audio(chat_id, session, query)
            return

        if direct_url is not None:
            url, provider = direct_url
            try:
                status_message = self._send_session_message(
                    chat_id,
                    session,
                    f"{upload_warning}Проверяю ссылку {provider}…",
                    track_status=True,
                )
                if status_message is None:
                    self._release_unowned_session_guard(session)
                    return
            except Exception:
                self._release_unowned_session_guard(session)
                raise
            self._search_audio(
                chat_id,
                session,
                url,
                song_candidates=[
                    {
                        "_direct_track": True,
                        "_direct_url": True,
                        "url": url,
                        "source": provider,
                    }
                ],
            )
            return

        if direct_track:
            artist = str(direct_track.get("artist") or "").strip()
            title = str(direct_track.get("title") or "").strip()
            provider_artist = self._clean_provider_query_part(artist)
            provider_title = self._clean_provider_query_part(title)
            if not artist or not title or not provider_artist or not provider_title:
                self._logger.warning(
                    "[MUSIC][ARTIST_POPULAR][INVALID_TRACK] chat=%s search=%s",
                    chat_id,
                    session.session_id,
                )
                self._clear_session_guard(session)
                self._send_session_message(
                    chat_id,
                    session,
                    "Не удалось определить исполнителя или название выбранной песни.",
                )
                return

            exact_track = {
                "artist": artist,
                "title": title,
                "_direct_track": True,
            }
            direct_query = f"{provider_artist} — {provider_title}"
            self._logger.info(
                "[MUSIC][ARTIST_POPULAR][DIRECT_AUDIO_SEARCH] artist_len=%s title_len=%s chat=%s search=%s",
                len(artist),
                len(title),
                chat_id,
                session.session_id,
            )
            track_label = html.escape(f"{artist} — {title}")
            try:
                status_message = self._send_session_message(
                    chat_id,
                    session,
                    f"{upload_warning}<b> Ищу аудио:</b> <code>{track_label}</code>\n\n",
                    parse_mode="HTML",
                    track_status=True,
                )
                if status_message is None:
                    self._release_unowned_session_guard(session)
                    return
            except Exception:
                self._release_unowned_session_guard(session)
                raise
            self._search_audio(
                chat_id,
                session,
                direct_query,
                song_candidates=[exact_track],
            )
            return

        split_artist_title = getattr(self._music_service, "_split_artist_title", None)
        explicit_track = (
            split_artist_title(query) if callable(split_artist_title) else None
        )
        if isinstance(explicit_track, dict):
            artist = str(explicit_track.get("artist") or "").strip()
            title = str(explicit_track.get("title") or "").strip()
            provider_query = f"{artist} {title}".strip()
            if artist and title:
                track_label = html.escape(f"{artist} — {title}")
                try:
                    status_message = self._send_session_message(
                        chat_id,
                        session,
                        f"{upload_warning}<b>Ищу аудио:</b> <code>{track_label}</code>\n\n",
                        parse_mode="HTML",
                        track_status=True,
                    )
                    if status_message is None:
                        self._release_unowned_session_guard(session)
                        return
                except Exception:
                    self._clear_session_guard(session)
                    raise
                self._search_audio(
                    chat_id,
                    session,
                    provider_query,
                    expected={"artist": artist, "title": title},
                )
                return

        # A compact single token is much more likely to be an artist name
        # than a lyric fragment. Avoid the slow Genius/LRCLIB lyric-search path.
        if (
            len(query) <= 25
            and len(query.split()) == 1
            and not any(separator in query for separator in ("-", "—", "–"))
        ):
            self._logger.info(
                "[MUSIC][ARTIST][SINGLE_WORD_DIRECT_SEARCH] query_len=%s chat=%s search=%s",
                len(query),
                chat_id,
                session.session_id,
            )
            try:
                sent_message = self._send_session_message(
                    chat_id,
                    session,
                    f"{upload_warning}Ищу «{query}»…",
                    track_status=True,
                )
                if sent_message is None:
                    self._release_unowned_session_guard(session)
                    return
            except Exception:
                self._clear_session_guard(session)
                raise
            self._search_audio(
                chat_id,
                session,
                query,
                expected={"artist": query},
            )
            return

        artist_query = self._extract_artist_search_query(query)
        if artist_query:
            self._logger.info(
                "[MUSIC][ARTIST][DIRECT_SEARCH] artist_len=%s chat=%s search=%s",
                len(artist_query),
                chat_id,
                session.session_id,
            )
            try:
                sent_message = self._send_session_message(
                    chat_id,
                    session,
                    f"{upload_warning}Ищу «{artist_query}»…",
                    track_status=True,
                )
                if sent_message is None:
                    self._release_unowned_session_guard(session)
                    return
            except Exception:
                self._clear_session_guard(session)
                raise
            self._search_audio(
                chat_id,
                session,
                artist_query,
                expected={"artist": artist_query},
            )
            return

        try:
            sent_message = self._send_session_message(
                chat_id,
                session,
                f"{upload_warning}Ищу «{query}»…",
                track_status=True,
            )
            if sent_message is None:
                self._release_unowned_session_guard(session)
                return
        except Exception:
            self._clear_session_guard(session)
            raise
        self._run_lyrics_search(chat_id, session, query)
