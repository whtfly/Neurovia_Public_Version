"""RequestGuard admission policy for Telegram music operations."""

from __future__ import annotations

import logging
from collections.abc import Callable


class MusicRequestAdmission:
    """Apply general and music-search request limits without double warnings."""

    def __init__(
        self,
        *,
        bot,
        request_guard,
        get_trace_id: Callable[[], str],
        logger: logging.Logger,
        defer_until_after_handler: Callable[..., None] | None = None,
    ) -> None:
        self._bot = bot
        self._request_guard = request_guard
        self._get_trace_id = get_trace_id
        self._logger = logger
        self._defer_until_after_handler = (
            defer_until_after_handler
            if callable(defer_until_after_handler)
            else lambda action, **_kwargs: action()
        )

    def acquire(
        self,
        chat_id: int,
        actor_id: int | None,
        content_length: int,
        *,
        count_search: bool = True,
        transferred_reservation: bool = False,
        check_min_interval: bool = True,
    ):
        """Apply shared request and music-search limits without double-counting."""
        if self._request_guard is None:
            return None, True
        guard_id = (
            actor_id
            if isinstance(actor_id, int)
            and not isinstance(actor_id, bool)
            and actor_id > 0
            else abs(chat_id)
        )
        count_budget = not (transferred_reservation and self._get_trace_id() == "-")
        decision_kwargs = {
            "content_length": content_length,
            "category": "music",
            "reserve_concurrency": False,
            "chat_id": chat_id,
            "defer_limit_warning": True,
        }
        if not count_budget:
            decision_kwargs["count_request"] = False
        if transferred_reservation or not check_min_interval or not count_search:
            # Callback actions are not new text messages and bypass the
            # chat min-interval gate while still counting toward search limits.
            decision_kwargs["check_min_interval"] = False
        decision = self._request_guard.try_acquire(guard_id, **decision_kwargs)
        if not decision.allowed:
            self._logger.warning(
                "Музыкальный запрос отклонён RequestGuard. Причина: %s.",
                decision.reason,
            )
            if not getattr(decision, "moderation_handled", False):
                limit = getattr(decision, "limit_value", None) or 9
                count = getattr(decision, "limit_count", None) or limit + 1
                message = (
                    f"Использовано {count} из {limit} музыкальных действий за минуту. "
                    "Попробуй снова после обновления лимита."
                )
                self._defer_until_after_handler(
                    lambda: self._bot.send_message(chat_id, message),
                    preserve_on_rejection=True,
                )
            return guard_id, False

        search_decision = None
        if count_search:
            search_kwargs = {
                "content_length": content_length,
                "category": "music_search",
                "reserve_concurrency": False,
                "chat_id": chat_id,
                "defer_limit_warning": True,
                "check_min_interval": False,
            }
            if not count_budget:
                search_kwargs["count_request"] = False
            search_decision = self._request_guard.try_acquire(guard_id, **search_kwargs)
            if not search_decision.allowed:
                if getattr(decision, "limit_warning", False):
                    self._request_guard.notify_limit_warning(guard_id, decision)
                self._logger.warning(
                    "Поиск музыки отклонён подлимитом. Причина: %s.",
                    search_decision.reason,
                )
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
                return guard_id, False

        # The search sublimit and the umbrella are independent counters.
        # If both thresholds are reached by one action, report both counters.
        if getattr(decision, "limit_warning", False):
            self._request_guard.notify_limit_warning(guard_id, decision)
        if search_decision is not None and getattr(
            search_decision, "limit_warning", False
        ):
            self._request_guard.notify_limit_warning(guard_id, search_decision)
        return guard_id, True
