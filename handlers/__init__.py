"""Регистрация пользовательских Telegram-обработчиков Neurovia."""

import inspect
import logging
import math
import threading
import time

from core.maintenance import get_maintenance_state
from security.admission import (
    is_allowed_silent_admin_command,
    is_allowed_silent_callback,
)

from handlers.admin_handlers import register_admin_handlers
from handlers.media_handlers import register_media_handlers
from handlers.message_handlers import register_message_handlers
from music.presentation.telegram.popular_handlers import register_popular_handlers
from handlers.user_handlers import register_user_handlers
from music.infrastructure.task_queue import MusicTaskQueue
from music.infrastructure.providers.artist_popular_catalog import (
    ArtistPopularTracksService,
)
from services.mode_manager import ModeManager

logger = logging.getLogger(__name__)


def register_music_handlers(*args, **kwargs):
    """Load the music presentation adapter lazily to avoid package cycles."""
    from music.presentation.telegram.music_handlers import (
        register_music_handlers as register,
    )

    return register(*args, **kwargs)


def register_handlers(
    bot,
    ai_service,
    groq_client,
    music_service,
    lyrics_service,
    user_repository,
    request_guard=None,
    moderation_repository=None,
    subscription_handlers=None,
    *,
    admission_pipeline,
):
    """Подключает музыкальные, мультимедийные и пользовательские обработчики."""
    music_pending = ModeManager()

    if admission_pipeline is None:
        raise ValueError("admission_pipeline must be configured before handler registration")

    register_admin_handlers(
        bot,
        groq_client=groq_client,
        moderation_repository=moderation_repository,
    )

    shutdown_popular_search = None
    subscription_service = getattr(subscription_handlers, "service", None)

    def cancel_popular_search(*, chat_id: int, actor_id: int | None = None) -> None:
        """Invalidate Top-10 results for the requested chat and actor."""
        # Музыкальные и пользовательские обработчики используют общую отложенную
        # ссылку: регистрация Top-10 зависит от execute_music_search из музыкального модуля.
        if shutdown_popular_search is not None:
            shutdown_popular_search(chat_id=chat_id, actor_id=actor_id)

    (
        execute_music_search,
        handle_music_refinement,
        cancel_music_search,
    ) = register_music_handlers(
        bot,
        ai_service,
        music_service,
        lyrics_service,
        music_pending,
        request_guard=request_guard,
        cancel_popular_search=cancel_popular_search,
        task_queue_factory=lambda: MusicTaskQueue(max_workers=4, max_pending=100),
    )

    start_handler = register_user_handlers(
        bot,
        ai_service,
        user_repository,
        music_pending,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )
    if subscription_handlers is not None:
        subscription_handlers.set_start_handler(start_handler)

    shutdown_popular_search = register_popular_handlers(
        bot,
        execute_music_search,
        artist_service=ArtistPopularTracksService(
            cache=getattr(music_service, "_music_cache", None),
        ),
        request_guard=request_guard,
        music_pending=music_pending,
        task_queue_factory=lambda **options: MusicTaskQueue(**options),
    )

    def route_media_input(message, user_text, mode_state, admission_context=None, on_admitted=None):
        """Dispatch recognized media text through the active music mode owner."""
        if mode_state is not None and mode_state.mode == "popular":
            popular_route = getattr(shutdown_popular_search, "route_media_input", None)
            if callable(popular_route):
                return popular_route(
                    message,
                    user_text,
                    mode_state,
                    admission_context=admission_context,
                )
            return False
        music_route = getattr(execute_music_search, "route_media_input", None)
        if not callable(music_route):
            return False
        return music_route(
            message,
            user_text,
            mode_state,
            admission_context=admission_context,
            on_admitted=on_admitted,
        )

    shutdown_media_workers = register_media_handlers(
        bot,
        ai_service,
        groq_client,
        on_music_search=execute_music_search,
        cancel_music_search=cancel_music_search,
        request_guard=request_guard,
        cancel_popular_search=cancel_popular_search,
        music_pending=music_pending,
        route_music_input=route_media_input,
    )

    register_message_handlers(
        bot,
        ai_service,
        music_pending,
        execute_music_search,
        handle_music_refinement=handle_music_refinement,
        cancel_music_search=cancel_music_search,
        request_guard=request_guard,
    )

    shutdown_begin_errors = []
    legacy_shutdown_results = {}
    shutdown_timeout = 5.0

    def callback_shutdown_method(callback, name: str):
        """Return only explicitly attached callback lifecycle methods."""
        namespace = getattr(callback, "__dict__", None)
        method = namespace.get(name) if isinstance(namespace, dict) else None
        return method if callable(method) else None

    def service_shutdown_method(service, name: str):
        """Avoid treating dynamically fabricated Mock attributes as real APIs."""
        method = getattr(type(service), name, None)
        return getattr(service, name) if callable(method) else None

    def invoke_legacy_shutdown(callback, **kwargs):
        """Pass only lifecycle keywords supported by a legacy callback."""
        try:
            parameters = inspect.signature(callback).parameters
        except (TypeError, ValueError):
            return callback(**kwargs)
        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        ):
            return callback(**kwargs)
        supported = {
            name: value
            for name, value in kwargs.items()
            if name in parameters
            and parameters[name].kind
            in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
        }
        return callback(**supported)

    def cancel_all_music_searches(
        chat_id: int | None = None,
        *,
        actor_id: int | None = None,
        shutdown: bool = False,
        wait_timeout: float = 5.0,
    ) -> bool | None:
        """Cancel scoped music work or run the explicit two-phase shutdown."""
        if (
            isinstance(wait_timeout, bool)
            or not isinstance(wait_timeout, (int, float))
        ):
            raise ValueError("wait_timeout must be finite and non-negative")
        try:
            timeout = float(wait_timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "wait_timeout must be finite and non-negative"
            ) from exc
        if (
            not math.isfinite(timeout)
            or timeout < 0
            or timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("wait_timeout must be finite and non-negative")

        if shutdown:
            nonlocal shutdown_timeout
            shutdown_timeout = timeout
            begin_background_shutdown()
            return wait_background_shutdown(timeout)

        if chat_id is not None:
            cancel_music_search(chat_id, actor_id=actor_id)
            shutdown_popular_search(chat_id=chat_id, actor_id=actor_id)
        else:
            cancel_music_search(None, actor_id=actor_id)
            # Maintenance invalidates Top-10 state without stopping the queue.
            shutdown_popular_search(cancel_all=True)
        return None

    def begin_background_shutdown() -> None:
        """Signal every worker pool before waiting for any split-phase worker."""
        shutdown_begin_errors.clear()
        legacy_shutdown_results.clear()

        popular_signal = callback_shutdown_method(
            shutdown_popular_search, "begin_shutdown"
        )
        if callable(popular_signal):
            try:
                popular_signal()
            except Exception:
                shutdown_begin_errors.append("popular")
                logger.exception("popular.shutdown_signal_failed")
        elif callable(shutdown_popular_search):
            try:
                invoke_legacy_shutdown(shutdown_popular_search, wait_timeout=0.0)
            except Exception:
                shutdown_begin_errors.append("popular")
                logger.exception("popular.shutdown_signal_failed")

        music_signal = callback_shutdown_method(
            cancel_music_search, "begin_shutdown"
        )
        if callable(music_signal):
            try:
                music_signal()
            except Exception:
                shutdown_begin_errors.append("music")
                logger.exception("music.shutdown_signal_failed")
        elif callable(cancel_music_search):
            try:
                legacy_shutdown_results["music"] = (
                    invoke_legacy_shutdown(
                        cancel_music_search,
                        shutdown=True,
                        wait_timeout=shutdown_timeout,
                    )
                    is not False
                )
            except Exception:
                legacy_shutdown_results["music"] = False
                shutdown_begin_errors.append("music")
                logger.exception("music.shutdown_signal_failed")

        media_signal = callback_shutdown_method(
            shutdown_media_workers, "begin_shutdown"
        )
        if callable(media_signal):
            try:
                media_signal()
            except Exception:
                shutdown_begin_errors.append("media")
                logger.exception("media.shutdown_signal_failed")
        elif callable(shutdown_media_workers):
            try:
                legacy_shutdown_results["media"] = (
                    invoke_legacy_shutdown(
                        shutdown_media_workers,
                        wait_timeout=shutdown_timeout,
                    ) is not False
                )
            except Exception:
                legacy_shutdown_results["media"] = False
                shutdown_begin_errors.append("media")
                logger.exception("media.shutdown_signal_failed")

        subscription_signal = (
            service_shutdown_method(subscription_service, "begin_shutdown")
            if subscription_service is not None
            else None
        )
        if callable(subscription_signal):
            try:
                subscription_signal()
            except Exception:
                shutdown_begin_errors.append("subscription")
                logger.exception("subscription.shutdown_signal_failed")
        elif subscription_service is not None:
            legacy_shutdown = getattr(subscription_service, "shutdown", None)
            if callable(legacy_shutdown):
                try:
                    legacy_shutdown_results["subscription_begin"] = (
                        invoke_legacy_shutdown(
                            legacy_shutdown,
                            wait_timeout=0.0,
                        )
                        is not False
                    )
                except Exception:
                    legacy_shutdown_results["subscription_begin"] = False
                    shutdown_begin_errors.append("subscription")
                    logger.exception("subscription.shutdown_signal_failed")

    def wait_background_shutdown(wait_timeout: float = 5.0) -> bool:
        """Wait for every worker pool under one shared deadline."""
        if (
            isinstance(wait_timeout, bool)
            or not isinstance(wait_timeout, (int, float))
        ):
            raise ValueError("wait_timeout must be finite and non-negative")
        try:
            timeout = float(wait_timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "wait_timeout must be finite and non-negative"
            ) from exc
        if (
            not math.isfinite(timeout)
            or timeout < 0
            or timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("wait_timeout must be finite and non-negative")
        deadline = time.monotonic() + timeout
        results = []

        for name, callback in (
            ("music", cancel_music_search),
            ("popular", shutdown_popular_search),
            ("media", shutdown_media_workers),
        ):
            wait_workers = callback_shutdown_method(callback, "wait_for_shutdown")
            if callable(wait_workers):
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    results.append(bool(wait_workers(remaining)))
                except Exception:
                    results.append(False)
                    logger.exception("%s.shutdown_wait_failed", name)
            elif name in legacy_shutdown_results:
                results.append(legacy_shutdown_results[name])
            elif name == "popular" and callable(callback):
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    results.append(
                        invoke_legacy_shutdown(
                            callback,
                            wait_timeout=remaining,
                        )
                        is not False
                    )
                except Exception:
                    results.append(False)
                    logger.exception("popular.shutdown_wait_failed")
            else:
                results.append(True)

        if subscription_service is None:
            results.append(True)
        else:
            subscription_wait = service_shutdown_method(
                subscription_service, "wait_for_shutdown"
            )
            if callable(subscription_wait):
                remaining = max(0.0, deadline - time.monotonic())
                try:
                    results.append(bool(subscription_wait(min(2.0, remaining))))
                except Exception:
                    results.append(False)
                    logger.exception("subscription.shutdown_wait_failed")
            else:
                legacy_shutdown = getattr(subscription_service, "shutdown", None)
                if callable(legacy_shutdown):
                    remaining = max(0.0, deadline - time.monotonic())
                    try:
                        results.append(
                            invoke_legacy_shutdown(
                                legacy_shutdown,
                                wait_timeout=min(2.0, remaining),
                            )
                            is not False
                        )
                    except Exception:
                        results.append(False)
                        logger.exception("subscription.shutdown_wait_failed")
                else:
                    results.append(
                        legacy_shutdown_results.get("subscription_begin", True)
                    )

        return not shutdown_begin_errors and all(results)

    cancel_all_music_searches.begin_shutdown = begin_background_shutdown
    cancel_all_music_searches.wait_for_shutdown = wait_background_shutdown
    return cancel_all_music_searches


__all__ = [
    "register_handlers",
    "is_allowed_silent_admin_command",
    "is_allowed_silent_callback",
    "get_maintenance_state",
    "register_music_handlers",
]
