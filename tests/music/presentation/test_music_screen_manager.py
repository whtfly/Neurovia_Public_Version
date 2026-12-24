import threading
from types import SimpleNamespace

from music.presentation.telegram.music_screen_manager import MusicScreenManager


class FakeBot:
    def __init__(self):
        self.deleted = []
        self.edited_markup = []

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def edit_message_reply_markup(self, **kwargs):
        self.edited_markup.append(kwargs)


class FakeRenderer:
    next_message_id = 100

    def __init__(self, _bot):
        pass

    def send(self, *_args, **_kwargs):
        type(self).next_message_id += 1
        return [SimpleNamespace(message_id=type(self).next_message_id)]


def make_manager(*, ttl_seconds=60, max_screens=10, sessions=None):
    bot = FakeBot()
    manager = MusicScreenManager(
        bot,
        threading.RLock(),
        lambda chat_id, actor_id: (chat_id, actor_id or 0),
        FakeRenderer,
        ttl_seconds=ttl_seconds,
        max_screens=max_screens,
        sessions=sessions,
    )
    return bot, manager


def test_show_replaces_previous_non_lyrics_screen():
    bot, manager = make_manager()

    manager.show(10, "first", None, "menu", actor_id=7)
    first_message_id = manager.messages[(10, 7)]
    manager.show(10, "second", None, "search", actor_id=7)

    assert bot.deleted == [(10, first_message_id)]
    assert manager.states[(10, 7)] == "search"
    assert manager.messages[(10, 7)] != first_message_id


def test_delete_preserves_lyrics_page_message_like_legacy_handler():
    bot, manager = make_manager()

    manager.show(10, "lyrics", None, "lyrics_page", actor_id=7)
    message_id = manager.messages[(10, 7)]
    manager.delete(10, actor_id=7)

    assert bot.deleted == []
    assert bot.edited_markup == [
        {
            "chat_id": 10,
            "message_id": message_id,
            "reply_markup": None,
        }
    ]
    assert (10, 7) not in manager.messages
    assert (10, 7) not in manager.states


def test_delete_can_preserve_lyrics_page_keyboard_after_audio_download():
    bot, manager = make_manager()

    manager.show(10, "lyrics", None, "lyrics_page", actor_id=7)
    message_id = manager.messages[(10, 7)]
    manager.delete(
        10,
        actor_id=7,
        preserve_lyrics_page_markup=True,
    )

    assert bot.deleted == []
    assert bot.edited_markup == []
    assert manager.messages[(10, 7)] == message_id
    assert manager.states[(10, 7)] == "lyrics_page"


def test_prune_removes_expired_screen_and_its_message():
    bot, manager = make_manager(ttl_seconds=5)

    manager.show(10, "menu", None, "menu", actor_id=7)
    message_id = manager.messages[(10, 7)]
    manager.prune(now=manager.access[(10, 7)] + 6)

    assert bot.deleted == [(10, message_id)]
    assert manager.messages == {}
    assert manager.states == {}
    assert manager.access == {}


def test_concurrent_show_for_same_user_serializes_message_replacement():
    import time

    first_send_started = threading.Event()
    release_first_send = threading.Event()
    send_lock = threading.Lock()
    next_message_id = [200]

    class BlockingRenderer:
        def __init__(self, _bot):
            pass

        def send(self, *_args, **_kwargs):
            with send_lock:
                next_message_id[0] += 1
                message_id = next_message_id[0]
                first_call = message_id == 201
            if first_call:
                first_send_started.set()
                assert release_first_send.wait(timeout=2)
            return [SimpleNamespace(message_id=message_id)]

    bot, manager = make_manager()
    manager.message_renderer = BlockingRenderer
    first = threading.Thread(
        target=manager.show,
        args=(10, "first", None, "search"),
        kwargs={"actor_id": 7},
    )
    second = threading.Thread(
        target=manager.show,
        args=(10, "second", None, "search"),
        kwargs={"actor_id": 7},
    )

    first.start()
    assert first_send_started.wait(timeout=1)
    second.start()
    time.sleep(0.05)
    assert second.is_alive()

    release_first_send.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert manager.messages[(10, 7)] == 202
    assert bot.deleted == [(10, 201)]
    assert manager.states[(10, 7)] == "search"


def test_failed_screen_render_does_not_keep_deleted_previous_message():
    bot, manager = make_manager()
    manager.show(10, "first", None, "menu", actor_id=7)
    previous_id = manager.messages[(10, 7)]

    class EmptyRenderer:
        def __init__(self, _bot):
            pass

        def send(self, *_args, **_kwargs):
            return []

    manager.message_renderer = EmptyRenderer
    manager.show(10, "replacement", None, "search", actor_id=7)

    assert bot.deleted == [(10, previous_id)]
    assert (10, 7) not in manager.messages
    assert (10, 7) not in manager.states
    assert (10, 7) not in manager.access


def test_replacement_invalidates_old_callback_before_sending_new_screen():
    send_started = threading.Event()
    release_send = threading.Event()

    class BlockingRenderer:
        def __init__(self, _bot):
            pass

        def send(self, *_args, **_kwargs):
            send_started.set()
            assert release_send.wait(timeout=2)
            return [SimpleNamespace(message_id=301)]

    bot, manager = make_manager()
    manager.show(10, "old menu", None, "menu", actor_id=7)
    old_message_id = manager.messages[(10, 7)]
    manager.message_renderer = BlockingRenderer

    worker = threading.Thread(
        target=manager.show,
        args=(10, "new menu", None, "search"),
        kwargs={"actor_id": 7},
    )
    worker.start()
    assert send_started.wait(timeout=1)

    assert (10, 7) not in manager.messages
    assert bot.deleted == [(10, old_message_id)]

    release_send.set()
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert manager.messages[(10, 7)] == 301


def test_show_clears_old_lyrics_keyboard_without_deleting_lyrics_text():
    bot, manager = make_manager()

    manager.show(10, "lyrics", None, "lyrics_page", actor_id=7)
    lyrics_message_id = manager.messages[(10, 7)]
    manager.show(10, "menu", None, "menu", actor_id=7)

    assert bot.deleted == []
    assert bot.edited_markup == [
        {
            "chat_id": 10,
            "message_id": lyrics_message_id,
            "reply_markup": None,
        }
    ]
    assert manager.states[(10, 7)] == "menu"
    assert manager.messages[(10, 7)] != lyrics_message_id


def test_explicit_message_replacement_does_not_inherit_lyrics_preservation():
    bot, manager = make_manager()

    manager.show(10, "lyrics", None, "lyrics_page", actor_id=7)
    current_lyrics_id = manager.messages[(10, 7)]
    manager.show(
        10,
        "replacement",
        None,
        "search",
        message_id=999,
        actor_id=7,
    )

    assert bot.deleted == [(10, 999)]
    assert bot.edited_markup == [
        {
            "chat_id": 10,
            "message_id": current_lyrics_id,
            "reply_markup": None,
        }
    ]
    assert manager.messages[(10, 7)] != current_lyrics_id


def test_stale_delete_preserves_screen_when_replacement_session_is_active():
    import time

    sessions = {}
    bot, manager = make_manager(sessions=sessions)
    manager.show(10, "active screen", None, "search", actor_id=7)
    message_id = manager.messages[(10, 7)]
    delete_started = threading.Event()

    def delete_stale_screen():
        delete_started.set()
        manager.delete(10, actor_id=7, preserve_active_session=True)

    with manager._screen_operation((10, 7)):
        worker = threading.Thread(target=delete_stale_screen)
        worker.start()
        assert delete_started.wait(timeout=1)
        time.sleep(0.02)
        with manager.lock:
            sessions[(10, 7)] = SimpleNamespace(
                owner_id=7,
                cancel_event=threading.Event(),
            )

    worker.join(timeout=1)
    assert not worker.is_alive()
    assert manager.messages[(10, 7)] == message_id
    assert bot.deleted == []
