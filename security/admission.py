"""Единый порядок допуска Telegram-апдейтов и владение резервами запросов."""

from __future__ import annotations

import inspect
import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Literal

import config
from core.maintenance import get_maintenance_state
from presentation.telegram_delivery import safe_answer_callback_query
from security.admin.command_registry import COMMANDS
from security.request_guard import GuardDecision

logger = logging.getLogger("security.admission")

_ANONYMOUS_GROUP_BOT_ID = 1087968824
_ANONYMOUS_GROUP_BOT_USERNAME = "groupanonymousbot"
_ADMIN_COMMAND_NAMES = frozenset(command.name.casefold() for command in COMMANDS)
_QUICK_ADMIN_COMMAND_RE = re.compile(
    r"^/(?:user|unblock)_\d+(?:@[A-Za-z0-9_]+)?(?:\s|$)", re.IGNORECASE
)
_ADMIN_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s|$)")


def is_allowed_silent_admin_command(message) -> bool:
    """Allow catalogued admin commands from configured administrators."""
    actor_id = getattr(getattr(message, "from_user", None), "id", None)
    if not isinstance(actor_id, int) or isinstance(actor_id, bool):
        return False
    if actor_id not in config.ADMIN_IDS:
        return False
    text = getattr(message, "text", None)
    if not isinstance(text, str):
        return False
    if _QUICK_ADMIN_COMMAND_RE.match(text):
        return True
    match = _ADMIN_COMMAND_RE.match(text)
    return bool(match and match.group(1).casefold() in _ADMIN_COMMAND_NAMES)


def is_allowed_silent_callback(call) -> bool:
    """Allow administrative callback namespaces in silent chats."""
    data = str(getattr(call, "data", "") or "")
    return data.startswith(("nvadmin:", "nvmod:"))


def _positive_id(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _update_parts(update: Any) -> tuple[str, Any, Any, int | None, int | None]:
    """Return kind, message, actor, chat ID and human actor ID."""
    callback = (
        update
        if hasattr(update, "data") and hasattr(update, "message")
        else getattr(update, "callback_query", None)
    )
    if callback is not None:
        message = getattr(callback, "message", None)
        chat = getattr(message, "chat", None)
        actor = getattr(callback, "from_user", None)
        actor_id = _positive_id(getattr(actor, "id", None))
        actor_username = str(getattr(actor, "username", "") or "").casefold()
        if (
            actor_id == _ANONYMOUS_GROUP_BOT_ID
            or actor_username == _ANONYMOUS_GROUP_BOT_USERNAME
            or getattr(callback, "sender_chat", None)
        ):
            actor_id = None
        return "callback", message, actor, getattr(chat, "id", None), actor_id

    message = update if hasattr(update, "chat") else getattr(update, "message", None)
    if message is not None:
        chat = getattr(message, "chat", None)
        actor = getattr(message, "from_user", None)
        actor_id = _positive_id(getattr(actor, "id", None))
        actor_username = str(getattr(actor, "username", "") or "").casefold()
        if (
            actor_id == _ANONYMOUS_GROUP_BOT_ID
            or actor_username == _ANONYMOUS_GROUP_BOT_USERNAME
            or getattr(message, "sender_chat", None)
        ):
            actor_id = None
        return "message", message, actor, getattr(chat, "id", None), actor_id
    return "other", None, None, None, None


@dataclass(slots=True)
class AdmissionContext:
    """Состояние допуска одного апдейта и единственный владелец его guard-слота."""

    update: Any
    request_guard: Any = field(default=None, repr=False)
    update_kind: Literal["message", "callback", "other"] = field(init=False)
    chat_id: int | None = field(init=False)
    actor_id: int | None = field(init=False)
    guard_user_id: int | None = field(init=False)
    session_owner_id: int = field(init=False)
    is_admin: bool = field(init=False)
    is_silent_chat: bool = field(init=False)
    maintenance_enabled: bool = field(init=False)
    admitted: bool = False
    rejection_stage: str | None = None
    category: str | None = None
    guard_decision: GuardDecision | None = None
    concurrency_reserved: bool = False
    transferred_to_background: bool = False
    deferred_warning: GuardDecision | None = None
    deferred_warnings: list[GuardDecision] = field(default_factory=list)
    _outer_category_counted: bool = False
    _warning_flushed: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        kind, _message, _actor, chat_id, actor_id = _update_parts(self.update)
        self.update_kind = kind
        self.chat_id = (
            chat_id
            if isinstance(chat_id, int) and not isinstance(chat_id, bool)
            else None
        )
        self.actor_id = actor_id
        self.guard_user_id = actor_id or (
            abs(self.chat_id) if self.chat_id is not None else None
        )
        self.session_owner_id = actor_id or 0
        self.is_admin = actor_id in config.ADMIN_IDS if actor_id is not None else False
        self.is_silent_chat = self.chat_id in config.SILENT_CHAT_IDS
        self.maintenance_enabled = bool(get_maintenance_state().get("enabled"))

    def acquire_category(
        self,
        request_guard,
        *,
        category: str,
        content_length: int = 0,
        count_request: bool | None = None,
        reserve_concurrency: bool = True,
        defer_limit_warning: bool = True,
        cooldown_seconds: float | None = None,
        check_min_interval: bool = True,
    ) -> GuardDecision:
        """Reserve category admission and, optionally, one concurrency slot."""
        with self._lock:
            if self.concurrency_reserved:
                if self.category == category and self.guard_decision is not None:
                    return self.guard_decision
                return GuardDecision(
                    False,
                    "reservation_already_owned",
                    category=category,
                    chat_id=self.chat_id,
                )
            if request_guard is None:
                decision = GuardDecision(True, category=category, chat_id=self.chat_id)
            elif self.guard_user_id is None:
                decision = GuardDecision(
                    False, "invalid_user", category=category, chat_id=self.chat_id
                )
            else:
                guard_kwargs = {
                    "content_length": content_length,
                    "category": category,
                    "count_request": (
                        not self._outer_category_counted
                        if count_request is None
                        else count_request
                    ),
                    "reserve_concurrency": reserve_concurrency,
                    "chat_id": self.chat_id,
                    "defer_limit_warning": defer_limit_warning,
                    "cooldown_seconds": cooldown_seconds,
                    "check_min_interval": check_min_interval,
                }
                try:
                    guard_parameters = inspect.signature(
                        request_guard.try_acquire
                    ).parameters
                except (TypeError, ValueError):
                    guard_parameters = None
                if guard_parameters is not None and not any(
                    parameter.kind is inspect.Parameter.VAR_KEYWORD
                    for parameter in guard_parameters.values()
                ):
                    guard_kwargs = {
                        name: value
                        for name, value in guard_kwargs.items()
                        if name in guard_parameters
                    }
                decision = request_guard.try_acquire(
                    self.guard_user_id,
                    **guard_kwargs,
                )
            self.category = category
            self.guard_decision = decision
            if decision.allowed and reserve_concurrency and request_guard is not None:
                self.request_guard = request_guard
                self.concurrency_reserved = True
            if (
                decision.allowed
                and getattr(decision, "limit_warning", False)
                and defer_limit_warning
            ):
                if not any(item is decision for item in self.deferred_warnings):
                    self.deferred_warnings.append(decision)
                self.deferred_warning = decision
            return decision

    def acquire_additional_category(
        self,
        request_guard,
        *,
        category: str,
        content_length: int = 0,
        defer_limit_warning: bool = True,
    ) -> GuardDecision:
        """Check a secondary quota without changing the primary request lease."""
        with self._lock:
            if request_guard is None:
                decision = GuardDecision(True, category=category, chat_id=self.chat_id)
            elif self.guard_user_id is None:
                decision = GuardDecision(
                    False, "invalid_user", category=category, chat_id=self.chat_id
                )
            else:
                decision = request_guard.try_acquire(
                    self.guard_user_id,
                    content_length=content_length,
                    category=category,
                    count_request=True,
                    reserve_concurrency=False,
                    chat_id=self.chat_id,
                    defer_limit_warning=defer_limit_warning,
                    check_min_interval=False,
                )
            if (
                decision.allowed
                and getattr(decision, "limit_warning", False)
                and defer_limit_warning
            ):
                if not any(item is decision for item in self.deferred_warnings):
                    self.deferred_warnings.append(decision)
                self.deferred_warning = decision
            return decision

    def reclassify(
        self,
        request_guard,
        *,
        target_category: str,
        content_length: int = 0,
    ) -> GuardDecision:
        """Atomically move the current request to another category."""
        with self._lock:
            decision = self.guard_decision
            if decision is None or not decision.allowed:
                return GuardDecision(
                    False,
                    "request_not_admitted",
                    category=target_category,
                    chat_id=self.chat_id,
                )
            if request_guard is None:
                updated = GuardDecision(
                    True,
                    request_id=decision.request_id,
                    category=target_category,
                    chat_id=self.chat_id,
                )
            elif self.guard_user_id is None:
                updated = GuardDecision(
                    False,
                    "invalid_user",
                    category=target_category,
                    chat_id=self.chat_id,
                )
            elif decision.request_id is None:
                # The outer admission counted the incoming update, not this
                # workload category. Record the target category separately,
                # without acquiring a second concurrency slot or rechecking
                # the global min-interval already enforced by the outer gate.
                updated = request_guard.try_acquire(
                    self.guard_user_id,
                    content_length=content_length,
                    category=target_category,
                    count_request=True,
                    reserve_concurrency=False,
                    chat_id=self.chat_id,
                    defer_limit_warning=True,
                    check_min_interval=False,
                )
            else:
                updated = request_guard.reclassify_request(
                    self.guard_user_id,
                    decision.request_id,
                    category=target_category,
                    chat_id=self.chat_id,
                )
            self.guard_decision = updated
            self.category = target_category
            self.deferred_warnings = (
                [updated] if updated.allowed and updated.limit_warning else []
            )
            self.deferred_warning = (
                updated if updated.allowed and updated.limit_warning else None
            )
            if not updated.allowed and self.concurrency_reserved:
                request_guard.release(self.guard_user_id)
                self.concurrency_reserved = False
                self.transferred_to_background = False
            return updated

    def handoff_to_background(self) -> bool:
        """Transfer release responsibility to exactly one background worker."""
        with self._lock:
            if not self.concurrency_reserved or self.transferred_to_background:
                return False
            self.transferred_to_background = True
            return True

    def release(self, request_guard=None) -> None:
        """Release a foreground-owned reservation; safe to call more than once."""
        with self._lock:
            if not self.concurrency_reserved or self.transferred_to_background:
                return
            guard = request_guard or self.request_guard
            if guard is not None and self.guard_user_id is not None:
                guard.release(self.guard_user_id)
            self.concurrency_reserved = False

    def release_background(self, request_guard=None) -> None:
        """Release a reservation transferred to a background worker."""
        with self._lock:
            if not self.concurrency_reserved or not self.transferred_to_background:
                return
            guard = request_guard or self.request_guard
            if guard is not None and self.guard_user_id is not None:
                guard.release(self.guard_user_id)
            self.concurrency_reserved = False
            self.transferred_to_background = False

    def flush_deferred_warning(self, request_guard=None) -> None:
        """Dispatch a deferred limit warning at most once."""
        with self._lock:
            decisions = tuple(
                decision
                for decision in self.deferred_warnings
                if decision.limit_warning
            )
            if self._warning_flushed or not decisions:
                return
            self._warning_flushed = True
            self.deferred_warning = None
            self.deferred_warnings.clear()
            guard = request_guard or self.request_guard
            user_id = self.guard_user_id
        if guard is not None and user_id is not None:
            for decision in decisions:
                guard.notify_limit_warning(user_id, decision)


class AdmissionPipeline:
    """Run cheap structural gates before persistent moderation.

    Subscription and moderation checks run only after inexpensive gates pass.
    """

    def __init__(
        self,
        *,
        bot,
        subscription_handlers,
        moderation_coordinator,
        request_guard,
    ) -> None:
        self.bot = bot
        self.subscription_handlers = subscription_handlers
        self.moderation_coordinator = moderation_coordinator
        self.request_guard = request_guard

    @staticmethod
    def _context(update) -> AdmissionContext:
        from core.request_context import (
            get_current_admission_context,
            set_current_admission_context,
        )

        context = get_current_admission_context()
        if context is None or context.update is not update:
            context = AdmissionContext(update)
            set_current_admission_context(context)
        return context

    def pre_admit(self, update) -> bool:
        """Apply structural, maintenance and silent-chat checks before persistence."""
        from core.request_context import (
            _is_command_addressed_to_another_bot,
            mark_request_rejected,
        )

        context = AdmissionContext(update, request_guard=self.request_guard)
        from core.request_context import set_current_admission_context

        set_current_admission_context(context)
        if _is_command_addressed_to_another_bot(update):
            command_text = str(getattr(update, "text", "") or "")
            command = command_text.split(maxsplit=1)[0][:64]
            logger.debug(
                "update.ignored_other_bot_command | command=%s",
                command,
            )
            context.rejection_stage = "foreign_bot"
            mark_request_rejected()
            return False

        if context.maintenance_enabled:
            context.rejection_stage = "maintenance"
            mark_request_rejected()
            if context.update_kind == "callback":
                safe_answer_callback_query(
                    self.bot,
                    getattr(update, "id", ""),
                    "🛠 Neurovia временно на техническом обслуживании.",
                )
            elif context.update_kind == "message":
                self.bot.reply_to(
                    update,
                    "🛠 Ведутся плановые технические работы. Скоро вернёмся!",
                )
            return False

        if context.is_silent_chat:
            if context.update_kind == "callback":
                if is_allowed_silent_callback(update):
                    return True
                context.rejection_stage = "silent_chat"
                mark_request_rejected()
                safe_answer_callback_query(
                    self.bot,
                    getattr(update, "id", ""),
                    "Действие недоступно в этом чате.",
                )
                return False
            if context.update_kind == "message":
                if is_allowed_silent_admin_command(update):
                    return True
                context.rejection_stage = "silent_chat"
                mark_request_rejected()
                return False
        return True

    def admit(self, update) -> bool:
        """Check persistent sanctions before subscription API calls and quota writes."""
        from core.request_context import mark_request_rejected

        context = self._context(update)
        access = None
        if context.actor_id is not None and not context.is_admin:
            try:
                access = self.moderation_coordinator.check_access_fast(update)
            except Exception:
                logger.exception(
                    "admission.fast_access_check_failed | user_id=%s",
                    context.actor_id,
                )
                context.rejection_stage = "blocked"
                mark_request_rejected()
                return False
            if access is None:
                context.rejection_stage = "access_check_unavailable"
                mark_request_rejected()
                return False
            status = access.get("status")
            if status in {"blocked", "muted"}:
                context.rejection_stage = status
                mark_request_rejected()
                if context.update_kind == "callback":
                    safe_answer_callback_query(self.bot, getattr(update, "id", ""))
                return False

        if self.subscription_handlers is not None:
            if not self.subscription_handlers.admit_update(update):
                context.rejection_stage = "subscription"
                mark_request_rejected()
                return False

        if getattr(update, "data", None) == "nvsub:check":
            context.admitted = True
            return True

        admitted = self.moderation_coordinator.admit_update(
            update,
            self.request_guard,
        )
        context.admitted = admitted
        if not admitted:
            context.rejection_stage = context.rejection_stage or "rate_limit"
            mark_request_rejected()
            return False

        if context.update_kind == "message":
            content_type = getattr(update, "content_type", None)
            self.moderation_coordinator._classify_action(
                update, is_callback=False
            )
            context._outer_category_counted = content_type in {
                "photo",
                "voice",
                "sticker",
            }
        return True
