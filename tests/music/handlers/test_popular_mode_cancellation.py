from types import SimpleNamespace

import pytest

from handlers.message_handlers import register_message_handlers
from handlers.keyboards import POPULAR_BUTTON
from music.presentation.telegram.popular_handlers import (
    register_popular_handlers as _register_popular_handlers,
)
from music.infrastructure.task_queue import MusicTaskQueue
from services.mode_manager import ModeManager


_popular_shutdown_callbacks = []


def register_popular_handlers(*args, **kwargs):
    kwargs.setdefault("task_queue_factory", lambda **options: MusicTaskQueue(**options))
    shutdown = _register_popular_handlers(*args, **kwargs)
    _popular_shutdown_callbacks.append(shutdown)
    return shutdown


@pytest.fixture(autouse=True)
def cleanup_popular_queues():
    yield
    while _popular_shutdown_callbacks:
        shutdown = _popular_shutdown_callbacks.pop()
        assert shutdown(wait_timeout=2.0)


class _Bot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.sent = []

    def message_handler(self, *args, **kwargs):
        def decorate(function):
            self.message_handlers.append((kwargs, function))
            return function

        return decorate

    def callback_query_handler(self, *args, **kwargs):
        def decorate(function):
            self.callback_handlers.append((kwargs, function))
            return function

        return decorate

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=len(self.sent))

    def reply_to(self, message, text, **kwargs):
        return self.send_message(message.chat.id, text, **kwargs)

    def delete_message(self, _chat_id, _message_id):
        return True


class _ArtistService:
    def __init__(self):
        self.calls = 0

    def get_popular_tracks(self, query, *, deadline=None, cancel_event=None):
        self.calls += 1
        raise AssertionError(f"cancelled prompt must not search: {query}")


class _AIService:
    def clear_session(self, *_args):
        return None


def test_cancel_after_top_ten_prompt_clears_mode_without_artist_lookup():
    bot = _Bot()
    pending = ModeManager()
    artist_service = _ArtistService()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=artist_service,
        music_pending=pending,
    )
    register_message_handlers(
        bot,
        _AIService(),
        pending,
        lambda *_args, **_kwargs: None,
    )

    actor = SimpleNamespace(id=501, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=502)
    open_message = SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    open_handler(open_message)
    assert pending.get((chat.id, actor.id)) == "popular"

    text_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "handle_text"
    )
    text_handler(SimpleNamespace(chat=chat, from_user=actor, text="отмена"))

    cancel_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "cancel_artist_prompt"
    )
    cancel_handler(SimpleNamespace(chat=chat, from_user=actor, text="отмена"))

    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    receive_predicate = next(
        options["func"]
        for options, function in bot.message_handlers
        if function is receive_handler
    )
    assert pending.get((chat.id, actor.id)) is None
    assert not receive_predicate(
        SimpleNamespace(chat=chat, from_user=actor, text="отмена")
    )
    assert artist_service.calls == 0
    shutdown(wait_timeout=1)


def test_chat_wide_popular_cancel_clears_pending_modes_for_all_actors():
    bot = _Bot()
    pending = ModeManager()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=_ArtistService(),
        music_pending=pending,
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    chat = SimpleNamespace(id=700)
    actors = (
        SimpleNamespace(id=701, first_name="One", username="one"),
        SimpleNamespace(id=702, first_name="Two", username="two"),
    )
    for actor in actors:
        open_handler(
            SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)
        )
        assert pending.get((chat.id, actor.id)) == "popular"

    try:
        shutdown(wait_timeout=1, chat_id=chat.id)
        assert pending.get((chat.id, actors[0].id)) is None
        assert pending.get((chat.id, actors[1].id)) is None
    finally:
        shutdown(wait_timeout=1)
