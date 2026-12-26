"""Telegram-интерфейс популярных треков выбранного исполнителя."""

import html
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from telebot import types

from core.request_context import (
    defer_until_after_handler,
    get_current_admission_context,
)
from handlers.common import log_incoming, record_user_callback
from handlers.keyboards import POPULAR_BUTTON, SYSTEM_REPLY_BUTTONS
from music.domain.errors import SingleFlightTimeout
from music.domain.session_fsm import MusicSessionPhase
from music.ports.artist_popular_catalog import ArtistPopularCatalog
from music.ports.pending_music_state import PendingMusicState
from music.presentation.telegram.popular_state_store import PopularArtistStateStore
from presentation.telegram_delivery import safe_answer_callback_query


logger = logging.getLogger("music.artist_popular")
user_logger = logging.getLogger("neurovia.user")

TRACK_LIMIT = 10
POPULAR_STATE_TTL_SECONDS = 30 * 60
MAX_TRACKED_CHATS = 5000
MAX_POPULAR_WORKERS = 4
MAX_POPULAR_PENDING = 8


def _valid_actor_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _queue_owner_id(scope_key: tuple[int, int]) -> int:
    """Map a signed chat/actor pair to a collision-free positive queue owner."""
    chat_id, actor_id = scope_key
    zigzag_chat = chat_id * 2 if chat_id >= 0 else -chat_id * 2 - 1
    total = zigzag_chat + actor_id
    return total * (total + 1) // 2 + actor_id + 1


def register_popular_handlers(
    bot,
    execute_music_search,
    artist_service: ArtistPopularCatalog | None = None,
    request_guard=None,
    music_pending: PendingMusicState | None = None,
    *,
    task_queue_factory: Callable[..., Any] | None = None,
) -> Callable[..., bool]:
    """Регистрирует поиск популярных песен и возвращает остановку worker-потоков."""
    if artist_service is None:
        raise ValueError(
            "artist_service must be supplied by the application composition root"
        )
    service = artist_service
    state_store = PopularArtistStateStore(
        ttl_seconds=POPULAR_STATE_TTL_SECONDS,
        max_entries=MAX_TRACKED_CHATS,
    )
    state_lock = state_store.lock
    if task_queue_factory is None:
        raise ValueError(
            "task_queue_factory must be supplied by the application composition root"
        )
    worker_queue = task_queue_factory(
        max_workers=MAX_POPULAR_WORKERS,
        max_pending=MAX_POPULAR_PENDING,
    )
    def begin_prompt_for_artist(
        chat_id: int,
        actor_id: int | None,
        *,
        expected_generation: int | None = None,
    ):
        """Invalidate the prior generation and publish a fresh prompt atomically."""
        scope_key = _scope_key(chat_id, actor_id)
        with state_lock:
            if expected_generation is not None:
                current = state_store.snapshot(scope_key)
                if current is None or current.generation != expected_generation:
                    return None
            previous = state_store.get_scope(scope_key)
            new_scope_key, generation = state_store.begin_prompt_with_generation(
                chat_id,
                actor_id,
            )
            if music_pending is not None:
                music_pending.set(new_scope_key, "popular")
        if previous is not None:
            worker_queue.cancel_session(previous)
        return new_scope_key, generation

    def cancel_chat_workers(
        chat_id: int,
        actor_id: int | None = None,
        *,
        expected_generation: int | None = None,
    ) -> int:
        if actor_id is not None:
            scope_key = _scope_key(chat_id, actor_id)
            with state_lock:
                if expected_generation is not None:
                    current = state_store.snapshot(scope_key)
                    if current is None or current.generation != expected_generation:
                        return 0
                owned = state_store.get_scope(scope_key)
                invalidated = state_store.cancel_scope(scope_key)
                if music_pending is not None:
                    music_pending.pop(scope_key, None)
            if owned is not None:
                worker_queue.cancel_session(owned)
            return 1 if invalidated else 0

        with state_lock:
            owned = state_store.scopes_for_chat(chat_id)
            invalidated = state_store.invalidate_chat(chat_id, actor_id=None)
            if music_pending is not None:
                music_pending.pop_chat(chat_id)
        for session in owned:
            worker_queue.cancel_session(session)
        return max(len(owned), invalidated)

    def cancel_all_worker_results() -> int:
        with state_lock:
            owned = state_store.all_scopes()
            invalidated = state_store.invalidate_all()
            if music_pending is not None:
                music_pending.clear()
        for session in owned:
            worker_queue.cancel_session(session)
        return max(len(owned), invalidated)

    def begin_shutdown_workers() -> None:
        """Stop queue admission before invalidating Top-10 scopes."""
        worker_queue.begin_shutdown()
        cancel_all_worker_results()

    def wait_for_shutdown(wait_timeout: float = 5.0) -> bool:
        """Wait for Top-10 workers after shutdown has been signalled."""
        return worker_queue.wait_for_shutdown(wait_timeout)

    def shutdown_workers(
        wait_timeout: float = 5.0,
        *,
        chat_id: int | None = None,
        actor_id: int | None = None,
        cancel_all: bool = False,
    ) -> bool | None:
        if chat_id is not None:
            cancel_chat_workers(chat_id, actor_id=actor_id)
            return True
        if cancel_all:
            cancel_all_worker_results()
            return True
        begin_shutdown_workers()
        if wait_timeout == 0:
            return None
        return wait_for_shutdown(wait_timeout)

    shutdown_workers.begin_shutdown = begin_shutdown_workers
    shutdown_workers.wait_for_shutdown = wait_for_shutdown

    _scope_key = state_store.scope_key
    _prune_scope_state = state_store.prune
    _touch_scope = state_store.touch

    def acquire_artist_request(
        chat_id: int,
        actor_id: int | None,
        content_length: int,
        admission_context=None,
    ):
        """Apply shared request-rate limits to one Top-10 lookup."""
        if admission_context is None:
            current_context = get_current_admission_context()
            valid_actor_id = (
                actor_id
                if isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
                else None
            )
            if current_context is not None and (
                current_context.chat_id != chat_id
                or current_context.actor_id != valid_actor_id
            ):
                current_context = None
            admission_context = current_context
        if request_guard is None:
            if admission_context is not None:
                admission_context.flush_deferred_warning(None)
            return None, True, None, admission_context
        guard_id = (
            actor_id
            if isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
            else max(1, abs(chat_id))
        )
        if admission_context is not None:
            if admission_context.concurrency_reserved:
                decision = admission_context.reclassify(
                    request_guard,
                    target_category="music",
                    content_length=content_length,
                )
            else:
                decision = admission_context.acquire_category(
                    request_guard,
                    category="music",
                    content_length=content_length,
                    count_request=True,
                    reserve_concurrency=False,
                    defer_limit_warning=True,
                )
            guard_id = admission_context.guard_user_id or guard_id
        else:
            decision = request_guard.try_acquire(
                guard_id,
                content_length=content_length,
                category="music",
                reserve_concurrency=False,
                defer_limit_warning=True,
                chat_id=chat_id,
            )
        if not decision.allowed:
            if admission_context is not None:
                if admission_context.transferred_to_background:
                    admission_context.release_background(request_guard)
                else:
                    admission_context.release(request_guard)
            logger.warning(
                "Поиск Top-10 отклонён RequestGuard. Чат: %s, пользователь: %s, причина: %s.",
                chat_id,
                guard_id,
                decision.reason,
            )
            if not getattr(decision, "moderation_handled", False):
                limit = getattr(decision, "limit_value", None) or 9
                count = getattr(decision, "limit_count", None) or limit + 1
                message = (
                    f"Использовано {count} из {limit} музыкальных действий за минуту. "
                    "Попробуй снова после обновления лимита."
                )
                defer_until_after_handler(
                    lambda: bot.send_message(chat_id, message),
                    preserve_on_rejection=True,
                )
            return guard_id, False, decision, admission_context
        if admission_context is not None:
            # Rate-limit warnings are flushed while the Telegram handler still
            # owns the context; background workers only release transferred slots.
            admission_context.flush_deferred_warning(request_guard)
        return guard_id, True, decision, admission_context


    def release_artist_request(guard_id, decision, admission_context) -> None:
        try:
            if admission_context is not None:
                try:
                    admission_context.flush_deferred_warning(request_guard)
                finally:
                    if admission_context.transferred_to_background:
                        admission_context.release_background(request_guard)
                    else:
                        admission_context.release(request_guard)
            elif request_guard is not None and guard_id is not None:
                if decision is not None and decision.limit_warning:
                    request_guard.notify_limit_warning(guard_id, decision)
        except Exception:
            logger.exception("popular.request_release_failed | user=%s", guard_id)


    def prompt_for_artist(
        chat_id: int,
        actor_id: int | None,
        *,
        expected_generation: int | None = None,
    ) -> int | None:
        """Ask the actor for the artist name to search."""
        prompt_state = begin_prompt_for_artist(
            chat_id,
            actor_id,
            expected_generation=expected_generation,
        )
        if prompt_state is None:
            return None
        scope_key, generation = prompt_state
        try:
            prompt_message = bot.send_message(
                chat_id,
                "<b>Чей топ треков показать?</b>\n"
                "Напиши имя исполнителя или название группы — покажу 10 популярных песен.",
                parse_mode="HTML",
            )
            prompt_message_id = getattr(prompt_message, "message_id", None)
            with state_lock:
                is_current = generation == state_store.generation(scope_key)
                if is_current and isinstance(prompt_message_id, int):
                    state_store.attach_prompt_message(
                        scope_key, generation, prompt_message_id
                    )
            if not is_current and isinstance(prompt_message_id, int):
                try:
                    bot.delete_message(chat_id, prompt_message_id)
                except Exception:
                    logger.debug(
                        "[MUSIC][ARTIST_POPULAR][STALE_PROMPT_CLEANUP_FAILED] chat=%s message_id=%s",
                        chat_id,
                        prompt_message_id,
                        exc_info=True,
                    )
                return None
            return prompt_message_id if isinstance(prompt_message_id, int) else None
        except Exception:
            # A failed older send must not clear a newer prompt for this user.
            with state_lock:
                if generation == state_store.generation(scope_key):
                    state_store.cancel_scope(scope_key)
                    state_store.clear_prompt_message(scope_key, generation)
                    if music_pending is not None:
                        music_pending.pop(scope_key, None)
            logger.exception("Не удалось открыть запрос Top-10.")
            return None

    def build_error_keyboard(generation: int):
        """Offer retry, artist replacement and cancellation for a failed lookup."""
        keyboard = types.InlineKeyboardMarkup(row_width=2)
        keyboard.row(
            types.InlineKeyboardButton(
                "Повторить",
                callback_data=f"artist:retry:{generation}",
            ),
            types.InlineKeyboardButton(
                "Другой артист",
                callback_data=f"artist:again:{generation}",
            ),
        )
        keyboard.row(
            types.InlineKeyboardButton(
                "Отмена",
                callback_data=f"artist:cancel:{generation}",
            )
        )
        return keyboard

    def build_keyboard(scope_key: tuple[int, int]):
        """Build generation-scoped buttons for the current Top-10 result."""
        result = state_store.result(scope_key)
        keyboard = types.InlineKeyboardMarkup(row_width=1)
        if result is None:
            return keyboard

        generation = state_store.generation(scope_key, 0)
        for index, track in enumerate(result.tracks[:TRACK_LIMIT]):
            duration = ""
            if getattr(track, "duration_seconds", None):
                minutes, seconds = divmod(track.duration_seconds, 60)
                duration = f" · {minutes}:{seconds:02d}"
            prefix = f"{index + 1}. "
            title = track.title
            max_title_length = 48 - len(prefix) - len(duration)
            if len(prefix) + len(title) + len(duration) > 48:
                title = title[: max(1, max_title_length - 3)] + "..."
            label = f"{prefix}{title}{duration}"
            keyboard.add(
                types.InlineKeyboardButton(
                    label,
                    callback_data=f"artist:track:{generation}:{index}",
                )
            )

        keyboard.row(
            types.InlineKeyboardButton(
                "Другой артист",
                callback_data=f"artist:again:{generation}",
            ),
            types.InlineKeyboardButton(
                "Закрыть",
                callback_data=f"artist:cancel:{generation}",
            ),
        )
        return keyboard

    def is_definitive_message_edit_rejection(exc: Exception) -> bool:
        error_text = str(exc).casefold()
        return any(
            marker in error_text
            for marker in (
                "message can't be edited",
                "message cannot be edited",
                "message to edit not found",
                "message to edit was deleted",
                "message is too old to edit",
            )
        )

    def delete_message_if_stale(
        chat_id: int,
        message_id: int,
        scope_key: tuple[int, int],
        generation: int,
        *,
        event: str,
    ) -> bool:
        """Delete a Telegram message if its generation lost ownership during I/O."""
        if state_store.snapshot(scope_key, generation) is not None:
            return False
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            logger.debug(
                "[MUSIC][ARTIST_POPULAR][STALE_MESSAGE_CLEANUP_FAILED] "
                "chat=%s event=%s message_id=%s",
                chat_id,
                event,
                message_id,
                exc_info=True,
            )
        return True

    def replace_loading_message(
        chat_id: int,
        message_id: int,
        text: str,
        *,
        event: str,
        scope_key: tuple[int, int],
        generation: int,
        reply_markup=None,
        parse_mode: str | None = None,
    ) -> bool:
        """Send a replacement before deleting the old message."""
        try:
            replacement = bot.send_message(
                chat_id,
                text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
            )
        except Exception:
            logger.exception(
                "[MUSIC][ARTIST_POPULAR][REPLACE_SEND_FAILED] chat=%s event=%s",
                chat_id,
                event,
            )
            return False
        replacement_id = getattr(replacement, "message_id", None)
        if isinstance(replacement_id, int) and delete_message_if_stale(
            chat_id,
            replacement_id,
            scope_key,
            generation,
            event=f"{event}_REPLACEMENT",
        ):
            delete_message_if_stale(
                chat_id, message_id, scope_key, generation, event=f"{event}_OLD"
            )
            return False
        try:
            bot.delete_message(chat_id, message_id)
        except Exception as exc:
            if "message to delete not found" not in str(exc).casefold():
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][REPLACE_DELETE_FAILED] "
                    "chat=%s event=%s message_id=%s",
                    chat_id,
                    event,
                    message_id,
                    exc_info=True,
                )
        if isinstance(replacement_id, int) and delete_message_if_stale(
            chat_id,
            replacement_id,
            scope_key,
            generation,
            event=f"{event}_POST_DELETE",
        ):
            return False
        logger.info(
            "[MUSIC][ARTIST_POPULAR][MESSAGE_REPLACED] chat=%s event=%s",
            chat_id,
            event,
        )
        return True

    def render_result(
        chat_id: int,
        scope_key: tuple[int, int],
        message_id: int,
        generation: int,
    ) -> None:
        """Render only the result owned by the captured prompt generation."""
        # Snapshot state under the lock; never hold a process lock during Telegram I/O.
        with state_lock:
            if generation != state_store.generation(scope_key):
                return
            result = state_store.result(scope_key)
            if result is None:
                return
            markup = build_keyboard(scope_key)
            artist_name = html.escape(result.artist)
            text = (
                f"<b>Топ треков · {artist_name}</b>\n"
                "Жми на нужный трек — подберу аудиоверсию."
            )

        try:
            bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
                parse_mode="HTML",
            )
            if delete_message_if_stale(
                chat_id, message_id, scope_key, generation, event="RENDER_RESULT"
            ):
                return
        except Exception as exc:
            error_text = str(exc).casefold()
            if "message is not modified" in error_text:
                delete_message_if_stale(
                    chat_id, message_id, scope_key, generation, event="RENDER_UNCHANGED"
                )
                return
            if not is_definitive_message_edit_rejection(exc):
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][RENDER_DELIVERY_UNCERTAIN] "
                    "chat=%s message_id=%s",
                    chat_id,
                    message_id,
                    exc_info=True,
                )
                # Telegram may have applied the edit even though its response
                # timed out. Keep the message: deleting it could erase a result
                # that was successfully delivered remotely.
                return
            logger.debug(
                "[MUSIC][ARTIST_POPULAR][RENDER_EDIT_REJECTED] "
                "chat=%s message_id=%s reason=%s",
                chat_id,
                message_id,
                str(exc)[:160],
            )
            if delete_message_if_stale(
                chat_id, message_id, scope_key, generation, event="RENDER_REJECTED"
            ):
                return
            replace_loading_message(
                chat_id,
                message_id,
                text,
                event="render_result",
                scope_key=scope_key,
                generation=generation,
                reply_markup=markup,
                parse_mode="HTML",
            )

    def render_terminal_message(
        chat_id: int,
        scope_key: tuple[int, int],
        message_id: int,
        generation: int,
        text: str,
        *,
        event: str,
        reply_markup=None,
        propagate_delivery_error: bool = False,
    ) -> None:
        """Publish a terminal provider outcome only while its prompt still owns the scope."""
        with state_lock:
            if generation != state_store.generation(scope_key):
                return
        try:
            bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
            if delete_message_if_stale(
                chat_id, message_id, scope_key, generation, event=f"{event}_TERMINAL"
            ):
                return
        except Exception as exc:
            error_text = str(exc).casefold()
            if "message is not modified" in error_text:
                delete_message_if_stale(
                    chat_id,
                    message_id,
                    scope_key,
                    generation,
                    event=f"{event}_TERMINAL_UNCHANGED",
                )
                return
            if not is_definitive_message_edit_rejection(exc):
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][%s_DELIVERY_UNCERTAIN] "
                    "chat=%s message_id=%s",
                    event,
                    chat_id,
                    message_id,
                    exc_info=True,
                )
                delete_message_if_stale(
                    chat_id,
                    message_id,
                    scope_key,
                    generation,
                    event=f"{event}_TERMINAL_UNCERTAIN",
                )
                if propagate_delivery_error:
                    raise
                return
            logger.debug(
                "[MUSIC][ARTIST_POPULAR][%s_EDIT_REJECTED] "
                "chat=%s message_id=%s reason=%s",
                event,
                chat_id,
                message_id,
                str(exc)[:160],
            )
            if delete_message_if_stale(
                chat_id,
                message_id,
                scope_key,
                generation,
                event=f"{event}_TERMINAL_REJECTED",
            ):
                return
            replace_loading_message(
                chat_id,
                message_id,
                text,
                event=event,
                scope_key=scope_key,
                generation=generation,
                reply_markup=reply_markup,
            )

    def load_artist_tracks(
        chat_id: int,
        scope_key: tuple[int, int],
        message_id: int,
        query: str,
        generation: int,
        guard_id: int | None,
        guard_decision=None,
        admission_context=None,
    ) -> None:
        """Queue one generation-gated provider lookup in the shared music queue."""
        task_session = state_store.get_scope(scope_key, generation)
        if task_session is None:
            # The prompt can become stale between its final UI check and queue
            # submission. No worker will own this foreground reservation.
            release_artist_request(
                guard_id,
                guard_decision,
                admission_context,
            )
            return
        release_lock = threading.Lock()
        released = False
        cancel_event = task_session.cancel_event

        def release_guard_once():
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            try:
                if admission_context is not None:
                    if admission_context.transferred_to_background:
                        admission_context.release_background(request_guard)
                elif request_guard is not None and guard_id is not None:
                    if guard_decision is not None and guard_decision.limit_warning:
                        request_guard.notify_limit_warning(guard_id, guard_decision)
            except Exception:
                logger.exception("popular.request_release_failed | user=%s", guard_id)

        def worker():
            try:
                with state_lock:
                    _prune_scope_state(time.monotonic())
                    if generation != state_store.generation(scope_key):
                        return
                result = service.get_popular_tracks(query, cancel_event=cancel_event)
                if cancel_event.is_set():
                    return
                if not state_store.complete_search(scope_key, generation, result):
                    return
                render_result(chat_id, scope_key, message_id, generation)
            except SingleFlightTimeout:
                if cancel_event.is_set():
                    return
                if not state_store.fail_search(scope_key, generation):
                    return
                render_terminal_message(
                    chat_id, scope_key, message_id, generation,
                    f"Не удалось загрузить треки «{query}» из-за задержки каталога.",
                    event="TIMEOUT_RENDER_FAILED",
                    reply_markup=build_error_keyboard(generation),
                )
            except LookupError as exc:
                if cancel_event.is_set():
                    return
                if not state_store.fail_search(scope_key, generation):
                    return
                logger.info(
                    "[MUSIC][ARTIST_POPULAR][NOT_FOUND] chat=%s query_len=%s reason=%s",
                    chat_id, len(query), getattr(exc, "reason", "artist_not_found"),
                )
                render_terminal_message(
                    chat_id, scope_key, message_id, generation,
                    f"Исполнитель «{query}» не найден.",
                    event="NOT_FOUND_RENDER_FAILED",
                    reply_markup=build_error_keyboard(generation),
                )
            except Exception:
                if cancel_event.is_set():
                    logger.debug("[MUSIC][ARTIST_POPULAR][CANCELLED] chat=%s", chat_id)
                    return
                if not state_store.fail_search(scope_key, generation):
                    return
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][ERROR] chat=%s query_len=%s",
                    chat_id, len(query), exc_info=True,
                )
                render_terminal_message(
                    chat_id, scope_key, message_id, generation,
                    f"Не удалось загрузить треки «{query}». Попробуйте позже.",
                    event="ERROR_RENDER_FAILED",
                    reply_markup=build_error_keyboard(generation),
                )
            finally:
                release_guard_once()

        def finish_task():
            release_guard_once()

        try:
            if admission_context is not None and admission_context.concurrency_reserved:
                admission_context.handoff_to_background()
            accepted, reason, _position = worker_queue.submit(
                _queue_owner_id(scope_key),
                task_session,
                worker,
                name=f"music-artist-popular-{chat_id}-{scope_key[1]}",
                on_finish=finish_task,
            )
            if not accepted:
                release_guard_once()
                if not state_store.fail_search(scope_key, generation):
                    return
                render_terminal_message(
                    chat_id, scope_key, message_id, generation,
                    f"Не удалось поставить поиск треков «{query}» в очередь ({reason}). Попробуйте ещё раз.",
                    event="QUEUE_REJECTED_RENDER_FAILED",
                    reply_markup=build_error_keyboard(generation),
                    propagate_delivery_error=True,
                )
        except Exception:
            cancel_event.set()
            release_guard_once()
            if state_store.fail_search(scope_key, generation):
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][QUEUE_SUBMIT_FAILED] "
                    "chat=%s query_len=%s",
                    chat_id,
                    len(query),
                    exc_info=True,
                )
                render_terminal_message(
                    chat_id,
                    scope_key,
                    message_id,
                    generation,
                    f"Не удалось поставить поиск треков «{query}» в очередь. Попробуйте ещё раз.",
                    event="QUEUE_SUBMIT_FAILED_RENDER_FAILED",
                    reply_markup=build_error_keyboard(generation),
                )

    @bot.message_handler(func=lambda message: message.text == POPULAR_BUTTON)
    def open_popular_tracks(message):
        """Open the Top-10 artist prompt for the invoking user."""
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            bot.reply_to(
                message,
                "Не удалось определить пользователя Telegram. Открой поиск Top-10 от своего аккаунта.",
            )
            return
        # The Top-10 button switches this user's input mode before opening
        # the artist prompt. Other group participants remain untouched.
        user_logger.info(log_incoming(message, "поиск популярных треков исполнителя"))
        prompt_for_artist(chat_id, actor_id)

    @bot.message_handler(
        func=lambda message: bool(
            message.text
            and not message.text.startswith("/")
            and message.text.strip().casefold() not in {"отмена", "назад"}
            and message.text not in SYSTEM_REPLY_BUTTONS
            and message.chat
            and (
                music_pending is None
                or music_pending.get(
                    _scope_key(
                        message.chat.id,
                        getattr(message.from_user, "id", None),
                    )
                )
                == "popular"
            )
            and state_store.is_waiting(
                message.chat.id,
                getattr(message.from_user, "id", None),
            )
        )
    )
    def receive_artist_name(message, admission_context=None):
        """Validate and queue the artist lookup requested by the user."""
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            return
        scope_key = _scope_key(chat_id, actor_id)
        query = " ".join(message.text.split())
        if not query or not any(character.isalnum() for character in query):
            bot.reply_to(
                message,
                "Напиши название трека или имя исполнителя буквами (или нажми «Назад»)",
            )
            return
        if len(query) > 500:
            bot.reply_to(
                message,
                "Запрос слишком длинный. Максимальная длина — 500 символов.",
            )
            return

        user_logger.info(log_incoming(message, "имя исполнителя для поиска Top-10"))
        guard_id, allowed, guard_decision, admission_context = acquire_artist_request(
            chat_id,
            actor_id,
            len(query),
            admission_context=admission_context,
        )
        if not allowed:
            return

        with state_lock:
            _prune_scope_state(time.monotonic())
            claim = state_store.claim_prompt_for_search(scope_key, query)
            prompt_is_active = claim is not None
            if claim is not None:
                generation, prompt_message_id = claim
                if music_pending is not None:
                    music_pending.pop(scope_key, None)

        if not prompt_is_active:
            release_artist_request(guard_id, guard_decision, admission_context)
            return

        loading_text = f"Ищу популярные треки «{query}»…"
        try:
            if isinstance(prompt_message_id, int):
                try:
                    bot.delete_message(chat_id, prompt_message_id)
                except Exception as delete_exc:
                    if "message to delete not found" not in str(delete_exc).casefold():
                        logger.warning(
                            "[MUSIC][ARTIST_POPULAR][PROMPT_DELETE_FAILED] "
                            "chat=%s message_id=%s",
                            chat_id,
                            prompt_message_id,
                            exc_info=True,
                        )
            # Always publish progress below the user's message. The old
            # question sits above it and must never be edited into a status.
            sent = bot.send_message(chat_id, loading_text)
        except Exception:
            restore_prompt = state_store.rollback_prompt_claim(
                scope_key,
                generation,
                prompt_message_id,
            )
            if restore_prompt and music_pending is not None:
                music_pending.set(scope_key, "popular")
            if restore_prompt:
                try:
                    restored_prompt = bot.send_message(
                        chat_id,
                        "<b>Чей топ треков показать?</b>\\n"
                        "Напиши имя исполнителя или название группы — покажу 10 популярных песен.",
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.warning(
                        "[MUSIC][ARTIST_POPULAR][PROMPT_RESTORE_FAILED] chat=%s",
                        chat_id,
                        exc_info=True,
                    )
                else:
                    restored_prompt_id = getattr(restored_prompt, "message_id", None)
                    if isinstance(restored_prompt_id, int):
                        with state_lock:
                            is_current = generation == state_store.generation(scope_key)
                            if is_current:
                                state_store.attach_prompt_message(
                                    scope_key, generation, restored_prompt_id
                                )
                        if not is_current:
                            delete_message_if_stale(
                                chat_id,
                                restored_prompt_id,
                                scope_key,
                                generation,
                                event="RESTORED_PROMPT",
                            )
            release_artist_request(guard_id, guard_decision, admission_context)
            logger.warning(
                "[MUSIC][ARTIST_POPULAR][STATUS_SEND_FAILED] chat=%s",
                chat_id,
                exc_info=True,
            )
            raise

        if delete_message_if_stale(
            chat_id,
            sent.message_id,
            scope_key,
            generation,
            event="LOADING_STATUS",
        ):
            release_artist_request(guard_id, guard_decision, admission_context)
            return

        load_artist_tracks(
            chat_id,
            scope_key,
            sent.message_id,
            query,
            generation,
            guard_id,
            guard_decision,
            admission_context,
        )

    @bot.message_handler(
        func=lambda message: bool(
            message.text
            and message.text.strip().casefold() in {"отмена", "назад"}
            and message.chat
            and state_store.is_waiting(
                message.chat.id,
                getattr(message.from_user, "id", None),
            )
        )
    )
    def cancel_artist_prompt(message):
        """Cancel only the invoking user's pending Top-10 prompt."""
        chat_id = message.chat.id
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            return
        scope_key = _scope_key(chat_id, actor_id)
        snapshot = state_store.snapshot(scope_key)
        if (
            snapshot is None
            or snapshot.phase is not MusicSessionPhase.POPULAR_AWAITING_ARTIST
        ):
            return
        prompt_message_id = snapshot.prompt_message_id
        if not cancel_chat_workers(
            chat_id,
            actor_id,
            expected_generation=snapshot.generation,
        ):
            return
        if isinstance(prompt_message_id, int):
            try:
                bot.edit_message_text(
                    "Поиск Top-10 отменён.",
                    chat_id=chat_id,
                    message_id=prompt_message_id,
                    reply_markup=None,
                )
            except Exception:
                logger.debug(
                    "[MUSIC][ARTIST_POPULAR][CANCEL_RENDER_FAILED] chat=%s",
                    chat_id,
                    exc_info=True,
                )

    @bot.callback_query_handler(
        func=lambda call: bool(call.data and call.data.startswith("artist:"))
    )
    def handle_artist_callback(call):
        """Handle a generation-checked Top-10 selection callback."""
        safe_answer_callback_query(bot, call.id)
        chat_id = call.message.chat.id
        actor_id = getattr(getattr(call, "from_user", None), "id", None)
        if not _valid_actor_id(actor_id):
            return
        scope_key = _scope_key(chat_id, actor_id)
        parts = call.data.split(":")

        if len(parts) == 3 and parts[1] in {"again", "retry", "cancel"}:
            try:
                generation = int(parts[2])
            except ValueError:
                return

            with state_lock:
                _prune_scope_state(time.monotonic())
                owns_prompt = generation == state_store.generation(scope_key)

            if not owns_prompt:
                bot.send_message(
                    chat_id, "Это меню другого пользователя или оно уже устарело."
                )
                return

            record_user_callback(call)
            if parts[1] == "again":
                new_prompt_id = prompt_for_artist(
                    chat_id,
                    actor_id,
                    expected_generation=generation,
                )
                if (
                    isinstance(new_prompt_id, int)
                    and new_prompt_id != call.message.message_id
                ):
                    try:
                        bot.delete_message(chat_id, call.message.message_id)
                    except Exception:
                        logger.warning(
                            "[MUSIC][ARTIST_POPULAR][OLD_MENU_DELETE_FAILED] chat=%s",
                            chat_id,
                            exc_info=True,
                        )
                return
            if parts[1] == "cancel":
                cancel_chat_workers(
                    chat_id,
                    actor_id,
                    expected_generation=generation,
                )
                try:
                    bot.delete_message(chat_id, call.message.message_id)
                except Exception:
                    logger.warning(
                        "[MUSIC][ARTIST_POPULAR][CLOSE_FAILED] chat=%s",
                        chat_id,
                        exc_info=True,
                    )
                return
            with state_lock:
                _prune_scope_state(time.monotonic())
                query = state_store.begin_retry(scope_key, generation)
                if not query:
                    return
            guard_id, allowed, _guard_decision, admission_context = acquire_artist_request(
                chat_id, actor_id, len(query)
            )
            if not allowed:
                state_store.fail_search(scope_key, generation)
                return
            if state_store.snapshot(scope_key, generation) is None:
                release_artist_request(guard_id, _guard_decision, admission_context)
                return
            try:
                bot.edit_message_text(
                    f"Ищу популярные треки «{query}»...",
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                    reply_markup=None,
                )
                if delete_message_if_stale(
                    chat_id,
                    call.message.message_id,
                    scope_key,
                    generation,
                    event="RETRY_LOADING",
                ):
                    release_artist_request(
                        guard_id,
                        _guard_decision,
                        admission_context,
                    )
                    return
            except Exception:
                state_store.fail_search(scope_key, generation)
                release_artist_request(guard_id, _guard_decision, admission_context)
                logger.warning(
                    "[MUSIC][ARTIST_POPULAR][RETRY_STATUS_FAILED] chat=%s",
                    chat_id,
                    exc_info=True,
                )
                return
            load_artist_tracks(
                chat_id,
                scope_key,
                call.message.message_id,
                query,
                generation,
                guard_id,
                _guard_decision,
                admission_context,
            )
            return

        if len(parts) != 4 or parts[1] != "track":
            return

        try:
            generation = int(parts[2])
            index = int(parts[3])
        except ValueError:
            return

        with state_lock:
            _prune_scope_state(time.monotonic())
            if generation != state_store.generation(scope_key):
                track = None
            else:
                result = state_store.result(scope_key)
                track = (
                    result.tracks[index]
                    if result and 0 <= index < len(result.tracks)
                    else None
                )
                if track is not None:
                    _touch_scope(scope_key)

        if track is None:
            bot.send_message(
                chat_id, "Список уже устарел. Запроси исполнителя ещё раз."
            )
            return

        record_user_callback(call)

        query = f"{track.artist} {track.title}".strip()
        execute_music_search(
            chat_id,
            query,
            actor_id=actor_id,
        )

    def route_media_input(message, user_text, mode_state, admission_context=None):
        """Route recognized voice/photo text to the captured Top-10 prompt."""
        actor_id = getattr(getattr(message, "from_user", None), "id", None)
        chat = getattr(message, "chat", None)
        if (
            chat is None
            or not _valid_actor_id(actor_id)
            or mode_state is None
            or mode_state.mode != "popular"
            or not user_text.strip()
            or len(user_text.strip()) > 500
        ):
            return False

        scope_key = _scope_key(chat.id, actor_id)
        current_mode = music_pending.peek_state(scope_key) if music_pending is not None else None
        if (
            current_mode is None
            or current_mode.session_id != mode_state.session_id
            or current_mode.mode != "popular"
        ):
            return False
        claimed_mode = music_pending.consume_state(
            scope_key,
            expected_session_id=mode_state.session_id,
        )
        if claimed_mode is None:
            return False

        import copy

        routed_message = copy.copy(message)
        routed_message.text = user_text.strip()
        receive_artist_name(
            routed_message,
            admission_context=admission_context,
        )
        return True, bool(
            admission_context is not None
            and admission_context.transferred_to_background
        )

    shutdown_workers.route_media_input = route_media_input

    logger.info("Обработчик популярных треков исполнителя зарегистрирован.")
    return shutdown_workers


# Preserve the public callable's historical module identity.
