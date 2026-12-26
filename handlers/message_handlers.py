"""Telegram text-message routing and AI/music request admission."""

import logging

from core.request_context import get_current_admission_context
from handlers.common import get_message_actor_id, log_incoming, process_ai_message
from handlers.keyboards import SYSTEM_REPLY_BUTTONS
from music.domain.direct_music_url import parse_direct_music_url

logger = logging.getLogger(__name__)
mode_logger = logging.getLogger("music.mode")
user_logger = logging.getLogger("neurovia.user")


def register_message_handlers(
    bot,
    ai_service,
    music_pending,
    execute_music_search,
    handle_music_refinement=None,
    cancel_music_search=None,
    request_guard=None,
) -> None:
    """Register the text-message handler and route accepted requests."""

    @bot.message_handler(content_types=["text"])
    def handle_text(message):
        chat_id = message.chat.id
        user_text = message.text or ""
        if not user_text.strip():
            return

        def log_accepted():
            user_logger.info(
                log_incoming(
                    message,
                    "текст",
                    message_content_override=user_text,
                )
            )

        user = getattr(message, "from_user", None)
        actor_id = get_message_actor_id(message)
        actor_name = (
            (getattr(user, "first_name", None) or getattr(user, "username", None))
            if actor_id is not None
            else None
        )
        actor_scope_id = (
            actor_id
            if isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
            else 0
        )
        scope_key = (chat_id, actor_scope_id)
        mode_state = music_pending.peek_state(scope_key)
        action = mode_state.mode if mode_state is not None else None

        # Punctuation-only input is not a usable query. Preserve the mode so
        # the next meaningful message is still routed to the selected workflow.
        if action in {"popular", "search", "lyrics"} and not any(
            character.isalnum() for character in user_text
        ):
            bot.send_message(
                chat_id,
                "Напиши название трека или имя исполнителя буквами (или нажми «Назад»)",
            )
            return

        # Dedicated command handlers run before this fallback. A slash command
        # reaching the generic text handler is unhandled; it must not consume a
        # pending music mode or silently turn the next message into AI chat.
        if user_text.startswith("/"):
            if action in {"popular", "search", "lyrics"}:
                bot.send_message(
                    chat_id,
                    "Введи название или имя исполнителя буквами, либо нажми «Назад».",
                )
            return

        if user_text in SYSTEM_REPLY_BUTTONS:
            if handle_music_refinement is not None:
                handle_music_refinement(
                    chat_id,
                    user_text,
                    actor_id=actor_id,
                )
            music_pending.pop(scope_key, None)
            return

        # Background MusicSearchSession objects do not own text routing.
        # Only an explicitly selected ModeManager mode may route text to music.
        if action == "popular" and user_text.strip().casefold() in {
            "назад",
            "отмена",
        }:
            # The dedicated Top-10 handler owns prompt invalidation and UI
            # cleanup. Do not consume the mode here or emit a duplicate notice.
            return

        if action == "popular":
            # The dedicated Top-10 handler owns artist text. Never send it to AI
            # if a generic text handler happens to be registered first.
            return

        if action == "search" and user_text.strip().casefold() in {
            "назад",
            "отмена",
        }:
            mode_logger.info("mode.cancelled | mode=%s", action)
            if cancel_music_search is not None:
                cancel_music_search(chat_id, actor_id=actor_scope_id)
            else:
                music_pending.pop(scope_key, None)
            ai_service.clear_session(chat_id, actor_scope_id)
            log_accepted()
            bot.send_message(chat_id, "Музыкальный режим завершён.")
            return

        if action == "clue":
            # Invalid clue length must not consume the one-shot prompt; the
            # user can correct the input without reopening the result keyboard.
            current_mode = music_pending.peek_state(scope_key)
            if (
                current_mode is None
                or current_mode.session_id != mode_state.session_id
            ):
                return
            clue_word_count = len(user_text.split())
            if not 1 <= clue_word_count <= 8:
                bot.send_message(
                    chat_id,
                    "Подсказка должна содержать от 1 до 8 слов. Попробуй ещё раз.",
                )
                return
            if len(user_text) > 500:
                bot.send_message(
                    chat_id,
                    "Подсказка слишком длинная. Максимальная длина — 500 символов.",
                )
                return
            # Only an explicit clue mode may route text into a passive result session.
            claimed_state = music_pending.consume_state(
                scope_key,
                expected_session_id=mode_state.session_id,
            )
            if claimed_state is None:
                return
            target_session_id = claimed_state.metadata.get("target_session_id")
            handled = False
            if handle_music_refinement is not None:
                handled = handle_music_refinement(
                    chat_id,
                    user_text,
                    actor_id=actor_id,
                    target_session_id=target_session_id,
                    admission_context=None,
                    on_admitted=log_accepted,
                )
            if not handled:
                # The clue route was consumed, but its target session may have
                # completed between routing and refinement. Preserve the user's
                # message by starting a regular music search instead of dropping it.
                execute_music_search(
                    chat_id,
                    user_text,
                    actor_id=actor_id,
                    on_admitted=log_accepted,
                    admission_context=None,
                )
            return

        if action == "lyrics":
            # Lyrics input is a dedicated one-shot music mode, not an AI prompt.
            # Reuse the presentation workflow so text and media share its atomic
            # generation check and lyrics-session creation path.
            route_active_input = getattr(execute_music_search, "route_media_input", None)
            if callable(route_active_input):
                route_active_input(message, user_text, mode_state)
            return

        if action == "search":
            # Search is a one-shot mode and belongs only to its selecting user.
            claimed_state = music_pending.consume_state(
                scope_key,
                expected_session_id=mode_state.session_id,
            )
            if claimed_state is None:
                return
            mode_logger.info("mode.consumed | mode=search")
            execute_music_search(
                chat_id,
                user_text,
                actor_id=actor_id,
                on_admitted=log_accepted,
                admission_context=get_current_admission_context(),
            )
            return

        # Direct links are an explicit music intent. Intercept them only
        # in ordinary chat; selected input modes retain their own routing.
        direct_music_url = parse_direct_music_url(user_text)
        if (
            action is None
            and direct_music_url is not None
            and direct_music_url[0]
        ):
            execute_music_search(
                chat_id,
                user_text,
                actor_id=actor_id,
                on_admitted=log_accepted,
                admission_context=get_current_admission_context(),
            )
            return

        # Keep the refinement callback in the text-routing contract, but
        # without a captured clue target it must decline and let ordinary chat
        # continue to the AI handler. Do not pass AdmissionContext here: the
        # refinement workflow owns and releases contexts only for claimed input.
        if handle_music_refinement is not None:
            if handle_music_refinement(
                chat_id,
                user_text,
                actor_id=actor_id,
                on_admitted=log_accepted,
            ):
                return

        context_parts = []
        quote = getattr(message, "quote", None)
        quote_text = getattr(quote, "text", None)
        if isinstance(quote_text, str) and quote_text.strip():
            context_parts.append(f"[Выделенная цитата]\n{quote_text.strip()}")
        else:
            reply_message = getattr(message, "reply_to_message", None)
            reply_text = getattr(reply_message, "text", None) or getattr(
                reply_message, "caption", None
            )
            if isinstance(reply_text, str) and reply_text.strip():
                context_parts.append(
                    f"[Ответ на сообщение]\n{reply_text.strip()[:2000]}"
                )

        if (
            getattr(message, "forward_origin", None) is not None
            or getattr(message, "forward_from", None) is not None
        ):
            forwarded_text = getattr(message, "text", None) or getattr(
                message, "caption", None
            )
            if isinstance(forwarded_text, str) and forwarded_text.strip():
                context_parts.append(
                    f"[Пересланное сообщение]\n{forwarded_text.strip()[:2000]}"
                )
        routing_context = "\n\n".join(context_parts) or None
        process_ai_message(
            bot,
            ai_service,
            chat_id,
            user_text,
            on_music_search=execute_music_search,
            request_guard=request_guard,
            actor_id=actor_id,
            actor_name=actor_name,
            admission_context=get_current_admission_context(),
            on_admitted=log_accepted,
            routing_context=routing_context,
            request_type="music" if action == "lyrics" else "text",
        )
