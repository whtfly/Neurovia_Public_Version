"""Tests for silent-chat configuration and update routing."""

import os
from types import SimpleNamespace

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")

import config
import security.admission as admission_module
from security.admission import AdmissionPipeline


class FakeBot:
    """Capture registered Telegram handlers without starting polling."""

    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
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

    def answer_callback_query(self, callback_id, text, **kwargs):
        self.callback_answers.append((callback_id, text, kwargs))


def test_silent_chat_id_parser_accepts_comma_separated_values(monkeypatch):
    """Parse configured chat IDs and ignore empty list entries."""
    monkeypatch.setenv("SILENT_CHAT_IDS", "-100123,-100456, 123,,")
    assert config._parse_int_set_env("SILENT_CHAT_IDS") == frozenset(
        {-100123, -100456, 123}
    )


def test_silent_chat_id_parser_rejects_invalid_and_zero_ids(monkeypatch):
    """Fail fast on malformed or zero Telegram chat IDs."""
    monkeypatch.setenv("SILENT_CHAT_IDS", "-100123,invalid")
    try:
        config._parse_int_set_env("SILENT_CHAT_IDS")
    except ValueError as exc:
        assert "SILENT_CHAT_IDS" in str(exc)
    else:
        raise AssertionError("Invalid chat ID must fail configuration parsing")

    monkeypatch.setenv("SILENT_CHAT_IDS", "0")
    try:
        config._parse_int_set_env("SILENT_CHAT_IDS")
    except ValueError as exc:
        assert "нулю" in str(exc)
    else:
        raise AssertionError("Zero chat ID must fail configuration parsing")


def test_admin_group_is_automatically_added_to_silent_chats(monkeypatch):
    """Include a configured negative ADMIN_CHAT_ID without requiring duplication."""
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -100987654)
    monkeypatch.setenv("SILENT_CHAT_IDS", "-100123")
    assert config._parse_silent_chat_ids() == frozenset({-100123, -100987654})


def test_positive_admin_chat_id_is_not_implicitly_silent(monkeypatch):
    """Do not implicitly silence private admin chats."""
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 123456)
    monkeypatch.setenv("SILENT_CHAT_IDS", "")
    assert config._parse_silent_chat_ids() == frozenset()


def test_silent_chat_gates_precede_feature_handlers_and_allow_admin_callbacks(monkeypatch):
    """Structural admission blocks ordinary updates before feature admission."""
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset({-100123}))
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    monkeypatch.setattr(
        admission_module,
        "get_maintenance_state",
        lambda: {"enabled": False},
    )
    bot = FakeBot()
    pipeline = AdmissionPipeline(
        bot=bot,
        subscription_handlers=None,
        moderation_coordinator=object(),
        request_guard=None,
    )

    def message(text, user_id):
        return SimpleNamespace(
            chat=SimpleNamespace(id=-100123),
            from_user=SimpleNamespace(id=user_id),
            text=text,
        )

    assert not pipeline.pre_admit(message("обычный текст", 456))
    assert pipeline.pre_admit(message("/diagnostics", 123))
    assert pipeline.pre_admit(message("/user_123", 123))
    assert not pipeline.pre_admit(message("/maintenance", 123))
    assert not pipeline.pre_admit(message("/start", 123))

    def call(data):
        return SimpleNamespace(
            id="callback",
            data=data,
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123)),
            from_user=SimpleNamespace(id=123),
        )

    assert pipeline.pre_admit(call("nvadmin:user:123"))
    assert pipeline.pre_admit(call("nvmod:block:123"))
    assert not pipeline.pre_admit(call("nvdiag:refresh"))
    assert not pipeline.pre_admit(call("ordinary:callback"))
    assert bot.callback_answers[-1][1] == "Действие недоступно в этом чате."


def test_silent_admin_command_allowlist_uses_command_registry_and_admin_ids(
    monkeypatch,
):
    """Разрешать только реальные админ-команды и быстрые команды из каталога."""
    from handlers import is_allowed_silent_admin_command

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    chat = SimpleNamespace(id=-100123)

    def message(text, user_id=123):
        return SimpleNamespace(
            chat=chat,
            from_user=SimpleNamespace(id=user_id),
            text=text,
        )

    assert is_allowed_silent_admin_command(message("/diagnostics"))
    assert is_allowed_silent_admin_command(message("/moderation"))
    assert is_allowed_silent_admin_command(message("/users"))
    assert is_allowed_silent_admin_command(message("/user_123"))
    assert is_allowed_silent_admin_command(message("/unblock_456"))
    assert not is_allowed_silent_admin_command(message("/maintenance"))
    assert not is_allowed_silent_admin_command(message("/start"))
    assert not is_allowed_silent_admin_command(message("обычный текст"))
    assert not is_allowed_silent_admin_command(message("/diagnostics", user_id=456))
