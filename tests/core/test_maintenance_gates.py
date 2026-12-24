from types import SimpleNamespace
from unittest.mock import Mock

import config
import handlers as handlers_module
import security.admission as admission_module
from security.admission import AdmissionPipeline


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.replies = []
        self.callback_answers = []

    def message_handler(self, **kwargs):
        def decorator(callback):
            self.message_handlers.append((kwargs, callback))
            return callback
        return decorator

    def callback_query_handler(self, **kwargs):
        def decorator(callback):
            self.callback_handlers.append((kwargs, callback))
            return callback
        return decorator

    def reply_to(self, message, text, **kwargs):
        self.replies.append((message, text, kwargs))

    def answer_callback_query(self, callback_id, text=None, **kwargs):
        self.callback_answers.append((callback_id, text, kwargs))


def _message(chat_id=100, actor_id=456, text="hello"):
    return SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=actor_id),
        text=text,
        content_type="text",
    )


def _callback(data, chat_id=100, actor_id=456):
    return SimpleNamespace(
        id=f"callback:{data}",
        data=data,
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id)),
        from_user=SimpleNamespace(id=actor_id),
    )


def _pipeline(monkeypatch, *, maintenance=False, silent_chats=frozenset(), admins=frozenset()):
    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": maintenance},
    )
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", silent_chats)
    monkeypatch.setattr(config, "ADMIN_IDS", admins)
    bot = FakeBot()
    subscription = Mock()
    subscription.admit_update.return_value = True
    moderation = Mock()
    moderation.check_access_fast.return_value = {"status": "active"}
    moderation.admit_update.return_value = True
    pipeline = AdmissionPipeline(
        bot=bot,
        subscription_handlers=subscription,
        moderation_coordinator=moderation,
        request_guard=Mock(),
    )
    return bot, subscription, moderation, pipeline


def test_maintenance_blocks_messages_before_subscription_or_moderation(monkeypatch):
    bot, subscription, moderation, pipeline = _pipeline(monkeypatch, maintenance=True)

    assert pipeline.pre_admit(_message()) is False

    assert len(bot.replies) == 1
    assert "технические работы" in bot.replies[0][1]
    subscription.admit_update.assert_not_called()
    moderation.admit_update.assert_not_called()


def test_maintenance_blocks_callbacks_before_subscription_or_moderation(monkeypatch):
    bot, subscription, moderation, pipeline = _pipeline(monkeypatch, maintenance=True)

    assert pipeline.pre_admit(_callback("nvsub:check")) is False

    assert len(bot.callback_answers) == 1
    subscription.admit_update.assert_not_called()
    moderation.admit_update.assert_not_called()


def test_silent_chat_blocks_regular_messages_but_allows_admin_commands(monkeypatch):
    _bot, _subscription, _moderation, pipeline = _pipeline(
        monkeypatch,
        silent_chats=frozenset({-100123}),
        admins=frozenset({123}),
    )

    assert pipeline.pre_admit(_message(-100123, 456, "обычный текст")) is False
    assert pipeline.pre_admit(_message(-100123, 123, "/diagnostics")) is True
    assert pipeline.pre_admit(_message(-100123, 123, "/maintenance")) is False


def test_silent_chat_allows_only_admin_callback_namespaces(monkeypatch):
    bot, _subscription, _moderation, pipeline = _pipeline(
        monkeypatch,
        silent_chats=frozenset({-100123}),
        admins=frozenset({123}),
    )

    assert pipeline.pre_admit(_callback("nvadmin:user:123", -100123, 123)) is True
    assert pipeline.pre_admit(_callback("nvmod:ban:123", -100123, 123)) is True
    assert pipeline.pre_admit(_callback("ordinary:callback", -100123, 123)) is False
    assert bot.callback_answers[-1][1] == "Действие недоступно в этом чате."


def test_normal_admission_keeps_subscription_before_moderation(monkeypatch):
    events = []
    bot, subscription, moderation, pipeline = _pipeline(monkeypatch)
    subscription.admit_update.side_effect = lambda _update: events.append("subscription") or True
    moderation.admit_update.side_effect = lambda *_args: events.append("moderation") or True
    moderation.check_access_fast.side_effect = lambda _update: events.append("access") or {"status": "active"}
    update = _message()

    assert pipeline.pre_admit(update) is True
    assert pipeline.admit(update) is True
    assert events == ["access", "subscription", "moderation"]


def test_subscription_check_bypasses_only_moderation(monkeypatch):
    _bot, subscription, moderation, pipeline = _pipeline(monkeypatch)
    update = _callback("nvsub:check")

    assert pipeline.pre_admit(update) is True
    assert pipeline.admit(update) is True
    subscription.admit_update.assert_called_once_with(update)
    moderation.admit_update.assert_not_called()


def test_global_shutdown_invalidates_top10_before_waiting_for_music_workers(monkeypatch):
    bot = FakeBot()
    events = []

    def register_music(*_args, **_kwargs):
        def cancel_music(*_args, shutdown=False, **_kwargs):
            assert shutdown is True
            events.append("music_queue_cancel_and_join")
            return True
        return Mock(), Mock(), cancel_music

    def register_popular(*_args, **_kwargs):
        def stop_popular(*, wait_timeout=5.0, **_kwargs):
            events.append(
                "top10_invalidate_and_begin_stop"
                if wait_timeout == 0.0
                else "top10_join"
            )
            return True
        return stop_popular

    monkeypatch.setattr(handlers_module, "register_music_handlers", register_music)
    monkeypatch.setattr(handlers_module, "register_popular_handlers", register_popular)
    for name in ("register_user_handlers", "register_media_handlers", "register_message_handlers"):
        monkeypatch.setattr(handlers_module, name, Mock(name=name))

    cancel_all = handlers_module.register_handlers(
        bot=bot,
        ai_service=Mock(),
        groq_client=Mock(),
        music_service=Mock(),
        lyrics_service=Mock(),
        user_repository=Mock(),
        admission_pipeline=Mock(),
    )

    assert cancel_all(shutdown=True, wait_timeout=5.0) is True
    assert events == [
        "top10_invalidate_and_begin_stop",
        "music_queue_cancel_and_join",
        "top10_join",
    ]
