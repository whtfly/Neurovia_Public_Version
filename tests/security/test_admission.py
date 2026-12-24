from types import SimpleNamespace
from unittest.mock import Mock

from core.request_context import (
    admission_context_var,
    get_current_admission_context,
    request_context,
    set_current_admission_context,
)
from security.admission import AdmissionContext, AdmissionPipeline
from security.request_guard import GuardDecision


def _message(*, actor_id=123456, chat_id=42, content_type="text"):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=actor_id),
        sender_chat=None,
        message_id=7,
        content_type=content_type,
        text="hello",
    )


def test_admission_context_releases_background_handoff_exactly_once():
    request_guard = Mock()
    request_guard.try_acquire.return_value = GuardDecision(
        True,
        request_id=17,
        category="text",
        chat_id=42,
    )
    context = AdmissionContext(_message(), request_guard=request_guard)

    decision = context.acquire_category(
        request_guard,
        category="text",
        reserve_concurrency=True,
    )

    assert decision.allowed
    assert context.concurrency_reserved
    assert context.handoff_to_background()
    assert not context.handoff_to_background()

    context.release(request_guard)
    request_guard.release.assert_not_called()

    context.release_background(request_guard)
    context.release_background(request_guard)

    request_guard.release.assert_called_once_with(123456)
    assert not context.concurrency_reserved
    assert not context.transferred_to_background


def test_admission_context_uses_outer_category_count_and_reclassifies_atomically():
    request_guard = Mock()
    request_guard.try_acquire.return_value = GuardDecision(
        True,
        request_id=18,
        category="text",
        chat_id=42,
    )
    request_guard.reclassify_request.return_value = GuardDecision(
        True,
        request_id=18,
        category="music",
        chat_id=42,
        limit_warning=True,
    )
    context = AdmissionContext(_message(), request_guard=request_guard)
    context._outer_category_counted = True

    context.acquire_category(
        request_guard,
        category="text",
        reserve_concurrency=True,
    )
    request_guard.try_acquire.assert_called_once()
    assert request_guard.try_acquire.call_args.kwargs["count_request"] is False

    decision = context.reclassify(request_guard, target_category="music")

    assert decision.allowed
    assert context.category == "music"
    assert context.guard_decision is decision
    assert context.deferred_warning is decision
    request_guard.reclassify_request.assert_called_once_with(
        123456,
        18,
        category="music",
        chat_id=42,
    )


def test_admission_context_checks_secondary_category_without_replacing_primary_lease():
    request_guard = Mock()
    primary = GuardDecision(True, request_id=31, category="music", chat_id=42)
    secondary = GuardDecision(
        True,
        request_id=32,
        category="music_search",
        chat_id=42,
        limit_warning=True,
    )
    request_guard.try_acquire.return_value = secondary
    context = AdmissionContext(_message(), request_guard=request_guard)
    context.guard_decision = primary
    context.category = "music"
    context.concurrency_reserved = True

    result = context.acquire_additional_category(
        request_guard,
        category="music_search",
        content_length=12,
    )

    assert result is secondary
    assert context.guard_decision is primary
    assert context.category == "music"
    assert context.concurrency_reserved
    assert context.deferred_warning is secondary
    request_guard.try_acquire.assert_called_once_with(
        123456,
        content_length=12,
        category="music_search",
        count_request=True,
        reserve_concurrency=False,
        chat_id=42,
        defer_limit_warning=True,
        check_min_interval=False,
    )



def test_admission_context_flushes_primary_and_secondary_quota_warnings():
    request_guard = Mock()
    primary = GuardDecision(
        True,
        request_id=41,
        category="music",
        chat_id=42,
        limit_warning=True,
    )
    secondary = GuardDecision(
        True,
        request_id=42,
        category="music_search",
        chat_id=42,
        limit_warning=True,
    )
    request_guard.try_acquire.side_effect = [primary, secondary]
    context = AdmissionContext(_message(), request_guard=request_guard)

    context.acquire_category(
        request_guard,
        category="music",
        reserve_concurrency=False,
    )
    context.acquire_additional_category(
        request_guard,
        category="music_search",
    )

    assert context.deferred_warning is secondary
    context.flush_deferred_warning()
    context.flush_deferred_warning()

    assert [call.args for call in request_guard.notify_limit_warning.call_args_list] == [
        (123456, primary),
        (123456, secondary),
    ]
    assert context.deferred_warning is None
    assert context.deferred_warnings == []



def test_admission_context_releases_reservation_when_reclassification_fails():
    request_guard = Mock()
    request_guard.try_acquire.return_value = GuardDecision(
        True,
        request_id=19,
        category="text",
        chat_id=42,
    )
    rejected = GuardDecision(False, "category_rate_limit", category="music")
    request_guard.reclassify_request.return_value = rejected
    context = AdmissionContext(_message(), request_guard=request_guard)
    context.acquire_category(request_guard, category="text")

    result = context.reclassify(
        request_guard,
        target_category="music",
        content_length=15,
    )

    assert result is rejected
    request_guard.release.assert_called_once_with(123456)
    assert not context.concurrency_reserved


def test_admission_pipeline_checks_fast_access_before_subscription_and_moderation(
    monkeypatch,
):
    import config
    import security.admission as admission_module

    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset())
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    calls = []
    bot = Mock()
    moderation = Mock()
    moderation.check_access_fast.side_effect = lambda update: (
        calls.append("fast_access") or {"status": "allowed"}
    )
    moderation.admit_update.side_effect = lambda update, guard: (
        calls.append("moderation") or True
    )
    moderation._classify_action.return_value = None
    subscription = Mock()
    subscription.admit_update.side_effect = lambda update: (
        calls.append("subscription") or True
    )
    pipeline = AdmissionPipeline(
        bot=bot,
        subscription_handlers=subscription,
        moderation_coordinator=moderation,
        request_guard=Mock(),
    )
    update = _message()
    token = admission_context_var.set(None)
    try:
        assert pipeline.pre_admit(update)
        assert pipeline.admit(update)
        context = get_current_admission_context()
        assert context is not None
        assert context.admitted
        assert not context._outer_category_counted
        assert calls == ["fast_access", "subscription", "moderation"]
    finally:
        admission_context_var.reset(token)


def test_admission_pipeline_rejects_banned_user_before_subscription(monkeypatch):
    import config
    import security.admission as admission_module

    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset())
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    bot = Mock()
    moderation = Mock()
    moderation.check_access_fast.return_value = {"status": "blocked"}
    subscription = Mock()
    pipeline = AdmissionPipeline(
        bot=bot,
        subscription_handlers=subscription,
        moderation_coordinator=moderation,
        request_guard=Mock(),
    )
    update = _message()
    token = admission_context_var.set(None)
    try:
        assert pipeline.pre_admit(update)
        assert not pipeline.admit(update)
        subscription.admit_update.assert_not_called()
        moderation.admit_update.assert_not_called()
        assert get_current_admission_context().rejection_stage == "blocked"
    finally:
        admission_context_var.reset(token)


def test_admission_pipeline_maintenance_gate_answers_without_subscription(
    monkeypatch,
):
    import security.admission as admission_module

    bot = Mock()
    subscription = Mock()
    moderation = Mock()
    pipeline = AdmissionPipeline(
        bot=bot,
        subscription_handlers=subscription,
        moderation_coordinator=moderation,
        request_guard=Mock(),
    )
    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": True},
    )
    update = _message()
    token = admission_context_var.set(None)
    try:
        assert not pipeline.pre_admit(update)
        bot.reply_to.assert_called_once_with(
            update,
            "🛠 Ведутся плановые технические работы. Скоро вернёмся!",
        )
        subscription.admit_update.assert_not_called()
        moderation.admit_update.assert_not_called()
        assert get_current_admission_context().rejection_stage == "maintenance"
    finally:
        admission_context_var.reset(token)


def test_admission_context_counts_target_category_without_local_request_lease():
    request_guard = Mock()
    target_decision = GuardDecision(
        True,
        request_id=19,
        category="music",
        chat_id=42,
        limit_warning=True,
    )
    request_guard.try_acquire.return_value = target_decision
    context = AdmissionContext(_message(), request_guard=request_guard)
    context.guard_decision = GuardDecision(
        True,
        request_id=None,
        category="text",
        chat_id=42,
    )
    context.category = "text"
    context.concurrency_reserved = True

    result = context.reclassify(
        request_guard,
        target_category="music",
        content_length=15,
    )

    assert result is target_decision
    assert context.category == "music"
    assert context.guard_decision is target_decision
    assert context.deferred_warning is target_decision
    assert context.concurrency_reserved
    request_guard.try_acquire.assert_called_once_with(
        123456,
        content_length=15,
        category="music",
        count_request=True,
        reserve_concurrency=False,
        chat_id=42,
        defer_limit_warning=True,
        check_min_interval=False,
    )
    request_guard.reclassify_request.assert_not_called()


def test_fast_sqlite_access_check_does_not_create_user_profiles(tmp_path):
    from storage.sqlite_moderation_store import SQLiteModerationStore

    store = SQLiteModerationStore(tmp_path / "moderation.sqlite3")

    assert store.check_access_fast(654321) == {"status": "allowed"}
    assert store.register_user_if_new(654321)


def test_fast_sqlite_access_check_detects_permanent_ban_without_writes(tmp_path):
    from storage.sqlite_moderation_store import SQLiteModerationStore

    store = SQLiteModerationStore(tmp_path / "moderation.sqlite3")
    store.register_user_if_new(654322)
    store.set_blocked(654322, True)

    assert store.check_access_fast(654322) == {"status": "blocked"}


def test_request_context_releases_foreground_admission_reservation():
    request_guard = Mock()
    request_guard.try_acquire.return_value = GuardDecision(
        True,
        request_id=21,
        category="text",
        chat_id=42,
    )
    update = _message()
    context = AdmissionContext(update, request_guard=request_guard)

    with request_context(update):
        set_current_admission_context(context)
        context.acquire_category(request_guard, category="text")
        assert context.concurrency_reserved

    request_guard.release.assert_called_once_with(123456)
    assert not context.concurrency_reserved


def test_silent_chat_admin_command_policy_preserves_registered_commands(monkeypatch):
    import config
    from security.admission import is_allowed_silent_admin_command

    monkeypatch.setattr(config, "ADMIN_IDS", {123456})
    admin_message = _message(actor_id=123456)
    admin_message.text = "/user_98765"
    ordinary_message = _message(actor_id=654321)
    ordinary_message.text = "/user_98765"

    assert is_allowed_silent_admin_command(admin_message)
    assert not is_allowed_silent_admin_command(ordinary_message)


def test_silent_chat_callback_policy_allows_only_admin_namespaces():
    from security.admission import is_allowed_silent_callback

    assert is_allowed_silent_callback(SimpleNamespace(data="nvadmin:user:123"))
    assert is_allowed_silent_callback(SimpleNamespace(data="nvmod:block:123"))
    assert not is_allowed_silent_callback(SimpleNamespace(data="music:search"))


def test_admission_pipeline_rejects_unsubscribed_user_before_moderation(monkeypatch):
    import config
    import security.admission as admission_module

    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset())
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    moderation = Mock()
    moderation.check_access_fast.return_value = {"status": "allowed"}
    subscription = Mock()
    subscription.admit_update.return_value = False
    pipeline = AdmissionPipeline(
        bot=Mock(),
        subscription_handlers=subscription,
        moderation_coordinator=moderation,
        request_guard=Mock(),
    )
    update = _message()
    token = admission_context_var.set(None)
    try:
        assert pipeline.pre_admit(update)
        assert not pipeline.admit(update)
        moderation.check_access_fast.assert_called_once_with(update)
        moderation.admit_update.assert_not_called()
        assert get_current_admission_context().rejection_stage == "subscription"
    finally:
        admission_context_var.reset(token)


def test_admission_pipeline_silent_chat_gate_runs_before_subscription(monkeypatch):
    import config
    import security.admission as admission_module

    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset({-100123}))
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    update = _message(chat_id=-100123)
    bot = Mock()
    pipeline = AdmissionPipeline(
        bot=bot,
        subscription_handlers=Mock(),
        moderation_coordinator=Mock(),
        request_guard=Mock(),
    )
    token = admission_context_var.set(None)
    try:
        assert not pipeline.pre_admit(update)
        assert get_current_admission_context().rejection_stage == "silent_chat"
        pipeline.subscription_handlers.admit_update.assert_not_called()
        pipeline.moderation_coordinator.check_access_fast.assert_not_called()
    finally:
        admission_context_var.reset(token)


def test_admission_context_excludes_anonymous_sender_identity():
    update = _message(actor_id=1087968824)
    context = AdmissionContext(update)

    assert context.actor_id is None
    assert context.session_owner_id == 0
    assert context.guard_user_id == 42
