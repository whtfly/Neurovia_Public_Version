import logging
from threading import RLock
from types import SimpleNamespace

from music.presentation.telegram.music_handler_ui_builder import (
    build_music_handler_ui_runtime,
)


class FakeBot:
    def __init__(self):
        self.deleted = []

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


class FakeButton:
    def __init__(self, text, callback_data):
        self.text = text
        self.callback_data = callback_data


class FakeKeyboard:
    def __init__(self, row_width=1):
        self.buttons = []

    def add(self, *buttons):
        self.buttons.extend(buttons)

    def row(self, *buttons):
        self.buttons.extend(buttons)


class FakeTypes:
    InlineKeyboardButton = FakeButton
    InlineKeyboardMarkup = FakeKeyboard


class FakeRenderer:
    def __init__(self, bot):
        self.bot = bot

    def send(self, chat_id, text, *, reply_markup=None, markdown=False):
        return [SimpleNamespace(message_id=101)]


def test_handler_ui_runtime_shares_screen_and_lyrics_state():
    bot = FakeBot()
    runtime = build_music_handler_ui_runtime(
        bot=bot,
        sessions={},
        sessions_lock=RLock(),
        lyrics_service=object(),
        session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0),
        message_renderer=FakeRenderer,
        types_module=FakeTypes,
        safe_answer_callback_query=lambda *args, **kwargs: None,
        logger=logging.getLogger("test.music.handler_ui"),
        screen_ttl_seconds=1800,
        max_screens=100,
    )

    scope = (10, 20)
    runtime.lyrics_state.store(
        scope,
        "track-1",
        ["first page", "second page"],
        "Artist — Track",
        "continue",
        last_page=1,
    )

    assert runtime.lyrics_state.get_pages(scope, "track-1") == [
        "first page",
        "second page",
    ]
    cache_key = runtime.lyrics_state.key(scope, "track-1")
    assert runtime.lyrics_state.get_mode(cache_key) == "continue"
    assert runtime.lyrics_state.get_title(scope, "track-1") == "Artist — Track"
    assert runtime.lyrics_state.get_last_page(cache_key) == 1

    markup = runtime.lyrics_page_presenter.lyrics_page_markup(scope, "track-1", 0)
    assert [button.callback_data for button in markup.buttons] == [
        "music:lyrics:page:track-1:1:20",
        "music:lyrics:continue:track-1:0:20",
        "music:menu:20",
    ]

    runtime.show_music_screen(10, "menu", None, "menu", actor_id=20)

    assert runtime.music_ui_messages == {(10, 20): 101}
    assert runtime.music_ui_states == {(10, 20): "menu"}
    assert (10, 20) in runtime.music_ui_access
