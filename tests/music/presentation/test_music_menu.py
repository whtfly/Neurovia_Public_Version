import logging
from types import SimpleNamespace

from music.presentation.telegram.music_menu import MusicMenuWorkflow


class FakeBot:
    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


def make_message(actor_id=42):
    return SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=actor_id) if actor_id is not None else None,
        text="/music",
    )


def make_workflow(actor_id=42):
    bot = FakeBot()
    pending = {(100, actor_id): "lyrics"}
    calls = {"music_cancel": [], "popular_cancel": [], "screens": [], "logs": []}
    workflow = MusicMenuWorkflow(
        bot=bot,
        music_pending=pending,
        session_key=lambda chat_id, user_id: (chat_id, user_id or 0),
        cancel_music_search=lambda *args, **kwargs: calls["music_cancel"].append(
            (args, kwargs)
        ),
        cancel_popular_search=lambda **kwargs: calls["popular_cancel"].append(kwargs),
        get_message_actor_id=lambda message: actor_id,
        log_incoming=lambda message, action: f"incoming:{action}",
        user_logger=logging.getLogger("test.music.menu.user"),
        show_music_screen=lambda *args, **kwargs: calls["screens"].append(
            (args, kwargs)
        ),
        music_menu_markup=lambda: "menu-markup",
        logger=logging.getLogger("test.music.menu"),
    )
    return workflow, bot, pending, calls


def test_named_user_menu_clears_pending_and_cancels_previous_flows():
    workflow, bot, pending, calls = make_workflow()

    workflow.show(make_message())

    assert (100, 42) not in pending
    assert calls["music_cancel"] == [
        ((100,), {"actor_id": 42, "clear_awaiting_clue": True})
    ]
    assert calls["popular_cancel"] == [{"chat_id": 100, "actor_id": 42}]
    assert calls["screens"]
    assert calls["screens"][0][1]["actor_id"] == 42
    assert bot.messages == []


def test_anonymous_user_gets_guidance_without_scoped_menu():
    workflow, bot, _pending, calls = make_workflow(actor_id=None)

    workflow.show(make_message(actor_id=None))

    assert bot.messages and "анонимном режиме" in bot.messages[0][1]
    assert calls["music_cancel"] == []
    assert calls["popular_cancel"] == []
    assert calls["screens"] == []
