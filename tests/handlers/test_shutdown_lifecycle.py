import os

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")

import pytest

import handlers as handlers_module


class FakeBot:
    def message_handler(self, **_kwargs):
        return lambda function: function

    def callback_query_handler(self, **_kwargs):
        return lambda function: function


@pytest.fixture
def cancel_all_music_searches(monkeypatch):
    monkeypatch.setattr(
        handlers_module,
        "register_admin_handlers",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        handlers_module,
        "register_music_handlers",
        lambda *_args, **_kwargs: (
            lambda *_args, **_kwargs: None,
            lambda *_args, **_kwargs: None,
            lambda *_args, **_kwargs: True,
        ),
    )
    monkeypatch.setattr(
        handlers_module,
        "register_user_handlers",
        lambda *_args, **_kwargs: lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        handlers_module,
        "register_popular_handlers",
        lambda *_args, **_kwargs: lambda *_args, **_kwargs: lambda **_kwargs: True,
    )
    monkeypatch.setattr(
        handlers_module,
        "register_media_handlers",
        lambda *_args, **_kwargs: lambda **_kwargs: True,
    )
    monkeypatch.setattr(
        handlers_module,
        "register_message_handlers",
        lambda *_args, **_kwargs: None,
    )
    return handlers_module.register_handlers(
        FakeBot(),
        ai_service=object(),
        groq_client=object(),
        music_service=object(),
        lyrics_service=object(),
        user_repository=object(),
        admission_pipeline=object(),
    )


@pytest.mark.parametrize(
    "wait_timeout",
    [True, -1, float("nan"), float("inf"), "1", 10**1000],
)
def test_handler_shutdown_rejects_invalid_wait_timeout(
    cancel_all_music_searches,
    wait_timeout,
):
    with pytest.raises(ValueError, match="finite and non-negative"):
        cancel_all_music_searches(shutdown=True, wait_timeout=wait_timeout)


def test_handler_shutdown_reports_unfinished_subscription_workers(
    cancel_all_music_searches,
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    service = Mock()
    service.shutdown.return_value = False
    cancel = handlers_module.register_handlers(
        FakeBot(),
        ai_service=object(),
        groq_client=object(),
        music_service=object(),
        lyrics_service=object(),
        user_repository=object(),
        admission_pipeline=object(),
        subscription_handlers=SimpleNamespace(
            service=service,
            set_start_handler=lambda _handler: None,
            register_handlers=lambda: None,
        ),
    )

    assert cancel(shutdown=True, wait_timeout=0.1) is False
    assert service.shutdown.call_count == 2
    assert service.shutdown.call_args_list[0].kwargs["wait_timeout"] == 0.0
