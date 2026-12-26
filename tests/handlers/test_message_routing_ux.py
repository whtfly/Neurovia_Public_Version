from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import handlers.message_handlers as message_handlers
from services.mode_manager import ModeManager


class FakeBot:
    def __init__(self):
        self.handlers = {}
        self.sent = []

    def message_handler(self, **filters):
        def register(function):
            self.handlers["text"] = function
            return function

        return register

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))


def make_message(text, **attributes):
    values = {
        "chat": SimpleNamespace(id=100),
        "from_user": SimpleNamespace(
            id=200,
            first_name="Test",
            username="tester",
        ),
        "message_id": 10,
        "text": text,
    }
    values.update(attributes)
    return SimpleNamespace(**values)


def register_handler(monkeypatch):
    bot = FakeBot()
    ai_service = MagicMock()
    execute_music_search = MagicMock()
    process_ai = MagicMock()
    monkeypatch.setattr(message_handlers, "process_ai_message", process_ai)
    message_handlers.register_message_handlers(
        bot=bot,
        ai_service=ai_service,
        music_pending=ModeManager(),
        execute_music_search=execute_music_search,
    )
    return bot, ai_service, execute_music_search, process_ai


def test_direct_music_url_is_intercepted_in_ordinary_chat(monkeypatch):
    bot, _ai_service, execute_music_search, process_ai = register_handler(monkeypatch)
    message = make_message("https://youtu.be/abc123")

    bot.handlers["text"](message)

    execute_music_search.assert_called_once()
    assert execute_music_search.call_args.args == (
        100,
        "https://youtu.be/abc123",
    )
    assert execute_music_search.call_args.kwargs["actor_id"] == 200
    process_ai.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=abc123",
        "https://music.youtube.com/watch?v=abc123",
        "https://soundcloud.com/artist/track",
        "https://on.soundcloud.com/short-code",
    ],
)
def test_supported_direct_music_hosts_use_music_search(monkeypatch, url):
    _bot, _ai_service, execute_music_search, process_ai = register_handler(
        monkeypatch
    )

    _bot.handlers["text"](make_message(url))

    execute_music_search.assert_called_once()
    assert execute_music_search.call_args.args[1] == url
    process_ai.assert_not_called()


def test_ordinary_text_with_hyphen_still_goes_to_ai(monkeypatch):
    bot, ai_service, execute_music_search, process_ai = register_handler(monkeypatch)
    message = make_message("природа - это солнце")

    bot.handlers["text"](message)

    process_ai.assert_called_once()
    assert process_ai.call_args.args[:4] == (
        bot,
        ai_service,
        100,
        "природа - это солнце",
    )
    assert process_ai.call_args.kwargs["routing_context"] is None
    execute_music_search.assert_not_called()


def test_selected_quote_has_priority_over_reply_context(monkeypatch):
    bot, _ai_service, _execute_music_search, process_ai = register_handler(monkeypatch)
    message = make_message(
        "объясни этот кусок",
        quote=SimpleNamespace(text="Выделенный фрагмент"),
        reply_to_message=SimpleNamespace(
            text="Полный текст исходного сообщения",
            caption=None,
        ),
    )

    bot.handlers["text"](message)

    assert (
        process_ai.call_args.kwargs["routing_context"]
        == "[Выделенная цитата]\nВыделенный фрагмент"
    )


@pytest.mark.parametrize(
    ("reply_message", "expected_text"),
    [
        (
            SimpleNamespace(text="Текст сообщения", caption=None),
            "Текст сообщения",
        ),
        (
            SimpleNamespace(text=None, caption="Подпись к медиа"),
            "Подпись к медиа",
        ),
    ],
)
def test_reply_message_text_or_caption_is_added_to_ai_context(
    monkeypatch,
    reply_message,
    expected_text,
):
    bot, _ai_service, _execute_music_search, process_ai = register_handler(monkeypatch)
    message = make_message("что это?", reply_to_message=reply_message)

    bot.handlers["text"](message)

    assert process_ai.call_args.kwargs["routing_context"] == (
        f"[Ответ на сообщение]\n{expected_text}"
    )


def test_reply_context_is_limited_to_two_thousand_characters(monkeypatch):
    bot, _ai_service, _execute_music_search, process_ai = register_handler(monkeypatch)
    message = make_message(
        "объясни",
        reply_to_message=SimpleNamespace(text="x" * 2500, caption=None),
    )

    bot.handlers["text"](message)

    context = process_ai.call_args.kwargs["routing_context"]
    assert context.startswith("[Ответ на сообщение]\n")
    assert len(context.split("\n", 1)[1]) == 2000


def test_forwarded_text_is_explicitly_marked_in_ai_context(monkeypatch):
    bot, _ai_service, _execute_music_search, process_ai = register_handler(monkeypatch)
    message = make_message(
        "Пересланный фрагмент",
        forward_origin=SimpleNamespace(type="user"),
    )

    bot.handlers["text"](message)

    assert process_ai.call_args.kwargs["routing_context"] == (
        "[Пересланное сообщение]\nПересланный фрагмент"
    )
