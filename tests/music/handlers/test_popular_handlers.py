import threading
import time

import pytest
from types import SimpleNamespace

from handlers.keyboards import POPULAR_BUTTON, SYSTEM_REPLY_BUTTONS
from music.domain.errors import SingleFlightTimeout
from security.request_guard import RequestGuard
from music.infrastructure.providers.artist_popular_catalog import PopularArtistResult, PopularArtistTrack
from music.presentation.telegram.popular_handlers import (
    register_popular_handlers as _register_popular_handlers,
)
from music.infrastructure.task_queue import MusicTaskQueue
from services.mode_manager import ModeManager


_popular_shutdown_callbacks = []


def register_popular_handlers(*args, **kwargs):
    kwargs.setdefault(
        "task_queue_factory",
        lambda **options: MusicTaskQueue(**options),
    )
    shutdown = _register_popular_handlers(*args, **kwargs)
    _popular_shutdown_callbacks.append(shutdown)
    return shutdown


@pytest.fixture(autouse=True)
def cleanup_popular_queues():
    yield
    while _popular_shutdown_callbacks:
        shutdown = _popular_shutdown_callbacks.pop()
        assert shutdown(wait_timeout=2.0)


class FakeBot:
    def __init__(self):
        self.message_handlers = []
        self.callback_handlers = []
        self.sent = []
        self.edited = []
        self.deleted = []

    def message_handler(self, **kwargs):
        def register(function):
            self.message_handlers.append((kwargs, function))
            return function

        return register

    def callback_query_handler(self, **kwargs):
        def register(function):
            self.callback_handlers.append((kwargs, function))
            return function

        return register

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=len(self.sent))

    def edit_message_text(self, text, **kwargs):
        self.edited.append((text, kwargs))
        chat_id = kwargs.get("chat_id")
        message_id = kwargs.get("message_id")
        if isinstance(message_id, int) and 1 <= message_id <= len(self.sent):
            saved_chat, _saved_text, saved_kwargs = self.sent[message_id - 1]
            if saved_chat == chat_id:
                self.sent[message_id - 1] = (saved_chat, text, kwargs)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def reply_to(self, message, text, **kwargs):
        self.sent.append((message.chat.id, text, kwargs))

    def answer_callback_query(self, *_args, **_kwargs):
        return None


class FakeArtistService:
    def __init__(self):
        self.calls = []

    def get_popular_tracks(self, query, *, deadline=None, cancel_event=None):
        self.calls.append(query)
        return PopularArtistResult(
            artist=query,
            tracks=(PopularArtistTrack("Song", query, duration_seconds=142),),
        )


def test_popular_handlers_requires_injected_catalog():
    with pytest.raises(ValueError, match="artist_service must be supplied"):
        register_popular_handlers(
            FakeBot(),
            lambda *_args, **_kwargs: None,
        )


def test_top_ten_workers_do_not_reserve_or_release_general_request_slots(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    bot = FakeBot()
    guard = RequestGuard(
        min_interval_seconds=0,
        max_concurrent_global=1,
        max_concurrent_per_user=1,
    )
    ordinary_request = guard.try_acquire(123)
    assert ordinary_request.allowed

    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
        request_guard=guard,
    )
    open_handler = next(
        function
        for options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=123, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=456)
    open_handler(
        SimpleNamespace(
            chat=chat,
            from_user=actor,
            text=POPULAR_BUTTON,
        )
    )
    receive_handler(
        SimpleNamespace(
            chat=chat,
            from_user=actor,
            text="Example Artist",
        )
    )

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not bot.edited:
        time.sleep(0.01)

    try:
        assert bot.edited
        # The existing general-purpose lease must remain untouched. Top-10
        # admission is rate-counted but active capacity belongs to its pool.
        assert guard._global_in_flight == 1
        assert guard._users[123].in_flight == 1
    finally:
        shutdown(wait_timeout=1)
        guard.release(123)

    assert guard._global_in_flight == 0


def test_queue_submission_exception_restores_retryable_artist_prompt(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class BrokenQueue:
        def __init__(self, **_kwargs):
            pass

        def submit(self, *_args, **_kwargs):
            raise RuntimeError("queue unavailable")

        def cancel_session(self, _session):
            return False

        def begin_shutdown(self):
            return None

        def wait_for_shutdown(self, _wait_timeout):
            return True

    bot = FakeBot()
    service = FakeArtistService()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
        task_queue_factory=BrokenQueue,
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=1234, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=5678)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(
        SimpleNamespace(chat=chat, from_user=actor, text="Example Artist")
    )

    assert service.calls == []
    assert any(
        "Не удалось поставить поиск треков" in text
        for text, _kwargs in bot.edited
    )
    assert shutdown(wait_timeout=0.1) is True


def test_top_ten_rejects_artist_input_over_500_characters_before_queueing(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    bot = FakeBot()
    service = FakeArtistService()
    guard = RequestGuard(min_interval_seconds=0)
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
        request_guard=guard,
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=789, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=987)
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="A" * 501))

    try:
        assert service.calls == []
        assert guard._users == {}
        assert any("500 символов" in text for _chat_id, text, _kwargs in bot.sent)
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_button_clears_only_requesting_users_pending_music_mode(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    bot = FakeBot()
    music_pending = ModeManager()
    chat_id, alice_id, bob_id = -100123, 111, 222
    music_pending.set((chat_id, alice_id), "lyrics")
    music_pending.set((chat_id, bob_id), "search")

    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
        music_pending=music_pending,
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=alice_id, first_name="Alice", username="alice")
    open_handler(
        SimpleNamespace(
            chat=SimpleNamespace(id=chat_id),
            from_user=actor,
            text=POPULAR_BUTTON,
        )
    )

    assert music_pending.get((chat_id, alice_id)) == "popular"
    assert music_pending.get((chat_id, bob_id)) == "search"

    predicate = next(
        options["func"]
        for options, function in bot.message_handlers
        if function is receive_handler
    )
    for text in {"/help", "/reset"} | SYSTEM_REPLY_BUTTONS:
        assert (
            predicate(
                SimpleNamespace(
                    chat=SimpleNamespace(id=chat_id),
                    from_user=actor,
                    text=text,
                )
            )
            is False
        )

    shutdown(wait_timeout=1)


def test_stale_top_ten_generation_does_not_render_newer_result_on_old_message(
    monkeypatch,
):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    original_store = module.PopularArtistStateStore

    class RacingStateStore(original_store):
        raced = False

        def complete_search(self, scope_key, generation, result):
            if not self.raced:
                type(self).raced = True
                self.cancel_scope(scope_key)
            return super().complete_search(scope_key, generation, result)

    monkeypatch.setattr(module, "PopularArtistStateStore", RacingStateStore)
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=345, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=678)
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Old Artist"))

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not module.PopularArtistStateStore.raced:
        time.sleep(0.01)

    try:
        assert module.PopularArtistStateStore.raced
        assert all(not text.startswith("<b>Топ треков") for text, _kwargs in bot.edited)
    finally:
        shutdown(wait_timeout=1)


def test_new_prompt_waits_for_atomic_session_invalidation(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    cancel_started = threading.Event()
    release_cancel = threading.Event()
    prompt_finished = threading.Event()
    original_store = module.PopularArtistStateStore

    class BlockingCancelStateStore(original_store):
        instance = None

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            type(self).instance = self

        def cancel_scope(self, scope_key):
            cancel_started.set()
            assert release_cancel.wait(1)
            return super().cancel_scope(scope_key)

    monkeypatch.setattr(
        module,
        "PopularArtistStateStore",
        BlockingCancelStateStore,
    )
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    actor = SimpleNamespace(id=65432, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=-100654)
    message = SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)
    open_handler(message)
    assert BlockingCancelStateStore.instance.is_waiting(chat.id, actor.id)

    cancel_thread = threading.Thread(
        target=lambda: shutdown(chat_id=chat.id, actor_id=actor.id),
        daemon=True,
    )
    cancel_thread.start()
    assert cancel_started.wait(1)

    prompt_thread = threading.Thread(
        target=lambda: (open_handler(message), prompt_finished.set()),
        daemon=True,
    )
    prompt_thread.start()
    try:
        assert not prompt_finished.wait(0.05)
    finally:
        release_cancel.set()
        cancel_thread.join(1)
        prompt_thread.join(1)

    assert prompt_finished.is_set()
    assert BlockingCancelStateStore.instance.is_waiting(chat.id, actor.id)
    assert shutdown(wait_timeout=1) is True


def test_stale_cancel_callback_does_not_cancel_newer_prompt(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    callback_started = threading.Event()
    release_callback = threading.Event()
    original_store = module.PopularArtistStateStore

    class CapturingStateStore(original_store):
        instance = None

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            type(self).instance = self

    monkeypatch.setattr(module, "PopularArtistStateStore", CapturingStateStore)
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    callback_handler = next(
        function
        for _options, function in bot.callback_handlers
        if function.__name__ == "handle_artist_callback"
    )
    actor = SimpleNamespace(id=54321, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=-100543)
    message = SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)
    open_handler(message)
    scope_key = (chat.id, actor.id)
    old_snapshot = CapturingStateStore.instance.snapshot(scope_key)
    assert old_snapshot is not None

    def block_callback(_call):
        callback_started.set()
        assert release_callback.wait(1)

    monkeypatch.setattr(module, "record_user_callback", block_callback)
    callback = SimpleNamespace(
        id="cancel-old",
        data=f"artist:cancel:{old_snapshot.generation}",
        message=SimpleNamespace(chat=chat, message_id=1),
        from_user=actor,
    )
    callback_thread = threading.Thread(
        target=lambda: callback_handler(callback),
        daemon=True,
    )
    callback_thread.start()
    assert callback_started.wait(1)

    open_handler(message)
    new_snapshot = CapturingStateStore.instance.snapshot(scope_key)
    assert new_snapshot is not None
    assert new_snapshot.generation != old_snapshot.generation

    release_callback.set()
    callback_thread.join(1)
    try:
        assert not callback_thread.is_alive()
        current = CapturingStateStore.instance.snapshot(scope_key)
        assert current is not None
        assert current.generation == new_snapshot.generation
        assert CapturingStateStore.instance.is_waiting(chat.id, actor.id)
        assert (chat.id, 1) in bot.deleted
    finally:
        shutdown(wait_timeout=1)


def test_result_message_is_removed_if_scope_is_cancelled_during_telegram_edit(
    monkeypatch,
):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    original_store = module.PopularArtistStateStore

    class CapturingStateStore(original_store):
        instance = None

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            type(self).instance = self

    monkeypatch.setattr(module, "PopularArtistStateStore", CapturingStateStore)

    actor_id = 45678
    chat_id = -100876
    scope_key = (chat_id, actor_id)

    class CancelDuringResultEditBot(FakeBot):
        def edit_message_text(self, text, **kwargs):
            super().edit_message_text(text, **kwargs)
            if text.startswith("<b>Топ треков"):
                assert CapturingStateStore.instance is not None
                CapturingStateStore.instance.cancel_scope(scope_key)

    bot = CancelDuringResultEditBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=actor_id, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=chat_id)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(
        SimpleNamespace(chat=chat, from_user=actor, text="Example Artist")
    )

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not bot.deleted:
            time.sleep(0.01)
        assert bot.deleted == [(chat_id, 1)]
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_result_is_sent_when_loading_message_cannot_be_edited(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class EditFailBot(FakeBot):
        def edit_message_text(self, text, **kwargs):
            raise RuntimeError("message cannot be edited")

    bot = EditFailBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=4567, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=7654)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            "Топ треков" in text for _chat_id, text, _kwargs in bot.sent
        ):
            time.sleep(0.01)
        assert any("Топ треков" in text for _chat_id, text, _kwargs in bot.sent)
        assert any(
            kwargs.get("reply_markup") is not None
            for _chat_id, text, kwargs in bot.sent
            if "Топ треков" in text
        )
        assert (chat.id, 2) in bot.deleted
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_restores_artist_prompt_when_loading_status_cannot_be_sent(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class FailFirstStatusBot(FakeBot):
        def edit_message_text(self, text, **kwargs):
            raise RuntimeError("message can't be edited")

        def send_message(self, chat_id, text, **kwargs):
            if text.startswith("Ищу популярные треки"):
                raise RuntimeError("Telegram unavailable")
            return super().send_message(chat_id, text, **kwargs)

    bot = FailFirstStatusBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=765, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=654)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        receive_handler(
            SimpleNamespace(chat=chat, from_user=actor, text="Example Artist")
        )

    predicate = next(
        options["func"]
        for options, function in bot.message_handlers
        if function is receive_handler
    )
    try:
        assert predicate(
            SimpleNamespace(chat=chat, from_user=actor, text="Another Artist")
        )
        assert bot.sent[-1][1].startswith("<b>Чей топ треков показать?</b>")
        assert bot.deleted == []
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_clears_prompt_when_prompt_message_cannot_be_sent(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class FailPromptBot(FakeBot):
        def send_message(self, chat_id, text, **kwargs):
            if "Чей топ треков показать?" in text:
                raise RuntimeError("Telegram unavailable")
            return super().send_message(chat_id, text, **kwargs)

    bot = FailPromptBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=7654, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=6543)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    predicate = next(
        options["func"]
        for options, function in bot.message_handlers
        if function is receive_handler
    )
    try:
        assert not predicate(
            SimpleNamespace(chat=chat, from_user=actor, text="Example Artist")
        )
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_older_prompt_send_failure_does_not_clear_newer_prompt(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class RacingPromptBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.first_prompt_started = threading.Event()
            self.release_first_prompt = threading.Event()
            self.prompt_lock = threading.Lock()
            self.prompt_calls = 0

        def send_message(self, chat_id, text, **kwargs):
            if "Чей топ треков показать?" in text:
                with self.prompt_lock:
                    self.prompt_calls += 1
                    prompt_call = self.prompt_calls
                if prompt_call == 1:
                    self.first_prompt_started.set()
                    assert self.release_first_prompt.wait(2)
                    raise RuntimeError("Telegram unavailable")
            return super().send_message(chat_id, text, **kwargs)

    bot = RacingPromptBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=8765, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=5678)
    message = SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)

    first_prompt = threading.Thread(target=open_handler, args=(message,))
    first_prompt.start()
    assert bot.first_prompt_started.wait(2)
    try:
        # The second prompt becomes the current generation before the first
        # Telegram request fails and runs its cleanup path.
        open_handler(message)
        bot.release_first_prompt.set()
        first_prompt.join(timeout=2)
        assert not first_prompt.is_alive()

        predicate = next(
            options["func"]
            for options, function in bot.message_handlers
            if function is receive_handler
        )
        assert predicate(
            SimpleNamespace(
                chat=chat,
                from_user=actor,
                text="Example Artist",
            )
        )
    finally:
        bot.release_first_prompt.set()
        first_prompt.join(timeout=2)
        shutdown(wait_timeout=1)


def test_stale_loading_status_is_removed_before_provider_submission(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    edit_started = threading.Event()
    release_edit = threading.Event()
    receive_finished = threading.Event()
    service = FakeArtistService()

    class BlockingLoadingEditBot(FakeBot):
        def edit_message_text(self, text, **kwargs):
            if text.startswith("Ищу популярные треки"):
                edit_started.set()
                assert release_edit.wait(2)
            return super().edit_message_text(text, **kwargs)

    bot = BlockingLoadingEditBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=76543, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=-100765)
    message = SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)
    open_handler(message)

    receiver = threading.Thread(
        target=lambda: (
            receive_handler(
                SimpleNamespace(chat=chat, from_user=actor, text="Example Artist")
            ),
            receive_finished.set(),
        ),
        daemon=True,
    )
    receiver.start()
    assert edit_started.wait(1)
    open_handler(message)
    try:
        assert len(bot.sent) == 2
    finally:
        release_edit.set()
        receiver.join(2)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and not bot.deleted:
            time.sleep(0.01)
        shutdown(wait_timeout=1)

    assert receive_finished.is_set()
    assert service.calls == []
    assert (chat.id, 1) in bot.deleted


def test_top_ten_new_prompt_does_not_wait_for_stale_result_delivery(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class BlockingEditBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.edit_started = threading.Event()
            self.release_edit = threading.Event()

        def edit_message_text(self, text, **kwargs):
            if text.startswith("<b>Топ треков"):
                self.edit_started.set()
                assert self.release_edit.wait(2)
            return super().edit_message_text(text, **kwargs)

    bot = BlockingEditBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=6543, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=3456)
    message = SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON)

    open_handler(message)
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))
    assert bot.edit_started.wait(2)

    prompt_finished = threading.Event()
    new_prompt = threading.Thread(
        target=lambda: (open_handler(message), prompt_finished.set())
    )
    new_prompt.start()
    try:
        # Telegram I/O does not hold the state lock. The new prompt becomes
        # current immediately; the old result is removed when its edit returns.
        assert prompt_finished.wait(timeout=1)
        assert bot.sent[-1][1].startswith("<b>Чей топ треков показать?</b>")
    finally:
        bot.release_edit.set()
        new_prompt.join(timeout=2)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and not bot.deleted:
            time.sleep(0.01)
        shutdown(wait_timeout=1)

    assert prompt_finished.is_set()
    assert len(bot.edited) == 2
    assert bot.edited[0][0].startswith("Ищу популярные треки")
    assert bot.edited[1][0].startswith("<b>Топ треков")
    assert (chat.id, 1) in bot.deleted


def test_top_ten_terminal_error_render_is_discarded_after_new_prompt(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    edit_started = threading.Event()
    release_edit = threading.Event()
    prompt_finished = threading.Event()
    events = []

    class RacingBot(FakeBot):
        def send_message(self, chat_id, text, **kwargs):
            events.append("send")
            return super().send_message(chat_id, text, **kwargs)

        def edit_message_text(self, text, **kwargs):
            if text.startswith("Исполнитель"):
                edit_started.set()
                assert release_edit.wait(timeout=2)
                events.append("terminal-edit")
            return super().edit_message_text(text, **kwargs)

    class MissingArtistService:
        def __init__(self):
            self.queries = []

        def get_popular_tracks(self, query, *, deadline=None, cancel_event=None):
            self.queries.append(query)
            raise LookupError("artist not found")

    bot = RacingBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=MissingArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=901, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=902)
    prompt_message = SimpleNamespace(
        chat=chat,
        from_user=actor,
        text=POPULAR_BUTTON,
    )
    open_handler(prompt_message)
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Missing Artist"))
    assert edit_started.wait(timeout=2)

    new_prompt = threading.Thread(
        target=lambda: (open_handler(prompt_message), prompt_finished.set()),
        daemon=True,
    )
    new_prompt.start()
    try:
        assert prompt_finished.wait(timeout=1)
        assert events == ["send", "send"]
    finally:
        release_edit.set()
        new_prompt.join(timeout=2)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline and not bot.deleted:
            time.sleep(0.01)
        shutdown(wait_timeout=1)

    assert prompt_finished.is_set()
    assert events == ["send", "send", "terminal-edit"]
    assert (chat.id, 1) in bot.deleted


def test_stale_queued_top_ten_lookup_skips_provider_call(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    queued_targets = []

    class CapturingQueue:
        def submit(self, _owner_id, session, target, *, name, on_finish=None):
            queued_targets.append((target, session, on_finish, name))
            return True, "queued", 1

        def cancel_session(self, session):
            session.cancel_event.set()
            for _target, queued_session, finish, _name in queued_targets:
                if queued_session is session and finish is not None:
                    finish()
                    return 1
            return 0

        def begin_shutdown(self):
            return True

        def wait_for_shutdown(self, _timeout=1.0):
            return True

    class CountingArtistService:
        calls = 0

        def get_popular_tracks(self, _query, *, deadline=None, cancel_event=None):
            self.calls += 1
            raise AssertionError("stale lookup must not reach provider")

    service = CountingArtistService()
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
        task_queue_factory=lambda **_options: CapturingQueue(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=903, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=904)
    prompt_message = SimpleNamespace(
        chat=chat,
        from_user=actor,
        text=POPULAR_BUTTON,
    )

    open_handler(prompt_message)
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Old Artist"))
    assert len(queued_targets) == 1

    # Replacing the prompt invalidates the queued worker's generation.
    open_handler(prompt_message)
    queued_targets[0][0]()

    assert service.calls == 0
    assert shutdown(wait_timeout=1)


@pytest.mark.parametrize("failure", ["not_found", "provider_error"])
def test_top_ten_terminal_error_is_sent_when_loading_message_cannot_be_edited(
    monkeypatch,
    failure,
):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class EditFailBot(FakeBot):
        def edit_message_text(self, text, **kwargs):
            raise RuntimeError("message to edit was deleted")

    class FailingArtistService:
        def get_popular_tracks(self, _query, *, deadline=None, cancel_event=None):
            if failure == "not_found":
                raise LookupError("artist not found")
            raise RuntimeError("provider unavailable")

    bot = EditFailBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FailingArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=45678, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=87654)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            ("Исполнитель" in text or "Не удалось загрузить треки" in text)
            for _chat_id, text, _kwargs in bot.sent
        ):
            time.sleep(0.01)

        expected = (
            "Исполнитель" if failure == "not_found" else "Не удалось загрузить треки"
        )
        assert any(expected in text for _chat_id, text, _kwargs in bot.sent)
        assert (chat.id, 2) in bot.deleted
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_error_keeps_retry_and_artist_actions(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    monkeypatch.setattr(module, "record_user_callback", lambda _call: None)

    class MissingArtistService:
        def __init__(self):
            self.queries = []

        def get_popular_tracks(self, query, *, deadline=None, cancel_event=None):
            self.queries.append(query)
            raise LookupError("artist not found")

    bot = FakeBot()
    service = MissingArtistService()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
    )
    actor = SimpleNamespace(id=321, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=654)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Missing Artist"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and (
            not bot.edited or bot.edited[-1][1].get("reply_markup") is None
        ):
            time.sleep(0.01)
        assert bot.edited
        error_text, kwargs = bot.edited[-1]
        assert "Missing Artist" in error_text
        markup = kwargs["reply_markup"]
        labels = [button.text for row in markup.keyboard for button in row]
        assert labels == ["Повторить", "Другой артист", "Отмена"]
        assert not any("❌" in label or "🔁" in label for label in labels)
        callback_handler = bot.callback_handlers[0][1]
        callback_handler(
            SimpleNamespace(
                id="retry",
                data="artist:retry:1",
                message=SimpleNamespace(chat=chat, message_id=1),
                from_user=actor,
            )
        )
        retry_deadline = time.monotonic() + 2
        while time.monotonic() < retry_deadline and len(service.queries) < 2:
            time.sleep(0.01)
        assert service.queries == ["Missing Artist", "Missing Artist"]
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_list_remains_available_after_multiple_track_selections(monkeypatch):
    import music.presentation.telegram.popular_handlers as module
    from music.domain.session_fsm import MusicSessionPhase

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    monkeypatch.setattr(module, "record_user_callback", lambda _call: None)
    stores = []
    original_store = module.PopularArtistStateStore

    class CapturingStore(original_store):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            stores.append(self)

    monkeypatch.setattr(module, "PopularArtistStateStore", CapturingStore)
    searches = []

    def execute_music_search(*args, **kwargs):
        searches.append((args, kwargs))

    class TwoTrackService(FakeArtistService):
        def get_popular_tracks(self, query, *, deadline=None, cancel_event=None):
            return PopularArtistResult(
                artist=query,
                tracks=(
                    PopularArtistTrack("Song", query, duration_seconds=142),
                    PopularArtistTrack("Second Song", query, duration_seconds=201),
                ),
            )

    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        execute_music_search,
        artist_service=TwoTrackService(),
    )
    actor = SimpleNamespace(id=432, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=765)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            text.startswith("<b>Топ треков") for text, _kwargs in bot.edited
        ):
            time.sleep(0.01)
        list_message_id = 1
        callback_handler = bot.callback_handlers[0][1]
        for index in (0, 1):
            callback_handler(
                SimpleNamespace(
                    id=f"track-{index}-{len(searches)}",
                    data=f"artist:track:1:{index}",
                    message=SimpleNamespace(chat=chat, message_id=list_message_id),
                    from_user=actor,
                )
            )
        assert len(searches) == 2
        markup = bot.sent[0][2]["reply_markup"]
        labels = [button.text for row in markup.keyboard for button in row]
        assert labels[0] == "1. Song · 2:22"
        assert labels[-2:] == ["Другой артист", "Закрыть"]
        result_edit = next(
            (entry for entry in bot.edited if entry[0].startswith("<b>Топ треков")),
            None,
        )
        assert result_edit is not None
        assert result_edit[1]["reply_markup"] is not None
        assert len(bot.edited) == 2
        assert (
            stores[0].snapshot((chat.id, actor.id)).phase is MusicSessionPhase.POPULAR_LIST
        )
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_ambiguous_result_edit_does_not_replace_loading_message(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class TimeoutEditBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.edit_attempted = threading.Event()

        def edit_message_text(self, _text, **_kwargs):
            self.edit_attempted.set()
            raise TimeoutError("Telegram edit response timed out")

    bot = TimeoutEditBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=4568, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=7655)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))

    try:
        assert bot.edit_attempted.wait(timeout=2)
    finally:
        shutdown(wait_timeout=1)

    assert len(bot.sent) == 1
    assert bot.deleted == []
    assert bot.edited == []


def test_top_ten_ambiguous_terminal_edit_does_not_send_second_message(monkeypatch):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class TimeoutEditBot(FakeBot):
        def __init__(self):
            super().__init__()
            self.edit_attempted = threading.Event()

        def edit_message_text(self, _text, **_kwargs):
            self.edit_attempted.set()
            raise TimeoutError("Telegram edit response timed out")

    class MissingArtistService:
        def get_popular_tracks(self, _query, *, deadline=None, cancel_event=None):
            raise LookupError("artist not found")

    bot = TimeoutEditBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=MissingArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=4569, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=7656)

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Missing Artist"))

    try:
        assert bot.edit_attempted.wait(timeout=2)
        assert len(bot.sent) == 1
        assert bot.deleted == []
        assert bot.edited == []
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_retry_reuses_the_saved_artist_query(monkeypatch):
    import music.presentation.telegram.popular_handlers as module
    from music.infrastructure.cache.single_flight import SingleFlightTimeout

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    monkeypatch.setattr(module, "record_user_callback", lambda _call: None)

    class RetryArtistService:
        def __init__(self):
            self.queries = []

        def get_popular_tracks(self, query, *, deadline=None, cancel_event=None):
            self.queries.append(query)
            if len(self.queries) == 1:
                raise SingleFlightTimeout("catalog delay")
            return PopularArtistResult(
                artist=query,
                tracks=(PopularArtistTrack("Recovered Song", query),),
            )

    service = RetryArtistService()
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
    )
    actor = SimpleNamespace(id=543, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=654)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    callback_handler = bot.callback_handlers[0][1]

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Lil Peep"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            "задержки каталога" in text for text, _kwargs in bot.edited
        ):
            time.sleep(0.01)
        error_text, error_kwargs = bot.edited[-1]
        assert "Lil Peep" in error_text
        retry_button = next(
            button
            for row in error_kwargs["reply_markup"].keyboard
            for button in row
            if button.text == "Повторить"
        )
        callback_handler(
            SimpleNamespace(
                id="retry-lil-peep",
                data=retry_button.callback_data,
                message=SimpleNamespace(chat=chat, message_id=1),
                from_user=actor,
            )
        )

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(
            "Топ треков" in text for text, _kwargs in bot.edited
        ):
            time.sleep(0.01)

        assert service.queries == ["Lil Peep", "Lil Peep"]
        assert any("Топ треков" in text for text, _kwargs in bot.edited)
    finally:
        shutdown(wait_timeout=1)


def test_popular_state_store_uses_music_session_fsm():
    from music.domain.session_fsm import MusicSessionPhase
    from music.presentation.telegram.popular_state_store import (
        PopularArtistStateStore,
    )

    store = PopularArtistStateStore(ttl_seconds=60, max_entries=10)
    scope_key, generation = store.begin_prompt(100, 200)

    assert store.snapshot(scope_key).phase is MusicSessionPhase.POPULAR_AWAITING_ARTIST
    claim = store.claim_prompt_for_search(scope_key, "Radiohead")
    assert claim == (generation, None)
    result = PopularArtistResult(
        artist="Radiohead",
        tracks=(PopularArtistTrack(title="Creep", artist="Radiohead"),),
    )
    assert store.complete_search(scope_key, generation, result)
    assert store.snapshot(scope_key).phase is MusicSessionPhase.POPULAR_LIST

    store.cancel_scope(scope_key)

    snapshot = store.snapshot(scope_key)
    assert snapshot.phase is MusicSessionPhase.CANCELLED
    assert snapshot.result is None
    assert snapshot.query is None


def test_top_ten_close_callback_marks_session_cancelled(monkeypatch):
    import music.presentation.telegram.popular_handlers as module
    from music.domain.session_fsm import MusicSessionPhase

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    monkeypatch.setattr(module, "record_user_callback", lambda _call: None)
    stores = []
    original_store = module.PopularArtistStateStore

    class CapturingStore(original_store):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            stores.append(self)

    monkeypatch.setattr(module, "PopularArtistStateStore", CapturingStore)
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    actor = SimpleNamespace(id=654, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=765)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            text.startswith("<b>Топ треков") for text, _kwargs in bot.edited
        ):
            time.sleep(0.01)
        close_button = next(
            button
            for row in bot.edited[-1][1]["reply_markup"].keyboard
            for button in row
            if button.text == "Закрыть"
        )
        bot.callback_handlers[0][1](
            SimpleNamespace(
                id="close-popular",
                data=close_button.callback_data,
                message=SimpleNamespace(chat=chat, message_id=1),
                from_user=actor,
            )
        )
        assert stores[0].snapshot((chat.id, actor.id)).phase is MusicSessionPhase.CANCELLED
        assert (chat.id, 1) in bot.deleted
    finally:
        shutdown(wait_timeout=1)


def test_top_ten_other_artist_reopens_input_and_closes_old_list(monkeypatch):
    import music.presentation.telegram.popular_handlers as module
    from music.domain.session_fsm import MusicSessionPhase

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")
    monkeypatch.setattr(module, "record_user_callback", lambda _call: None)
    stores = []
    original_store = module.PopularArtistStateStore

    class CapturingStore(original_store):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            stores.append(self)

    monkeypatch.setattr(module, "PopularArtistStateStore", CapturingStore)
    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FakeArtistService(),
    )
    actor = SimpleNamespace(id=765, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=876)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(SimpleNamespace(chat=chat, from_user=actor, text="Example Artist"))

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            text.startswith("<b>Топ треков") for text, _kwargs in bot.edited
        ):
            time.sleep(0.01)
        other_button = next(
            button
            for row in bot.edited[-1][1]["reply_markup"].keyboard
            for button in row
            if button.text == "Другой артист"
        )
        bot.callback_handlers[0][1](
            SimpleNamespace(
                id="other-artist",
                data=other_button.callback_data,
                message=SimpleNamespace(chat=chat, message_id=1),
                from_user=actor,
            )
        )

        assert bot.sent[-1][1].startswith("<b>Чей топ треков")
        assert (chat.id, 1) in bot.deleted
        assert stores[0].snapshot((chat.id, actor.id)).phase is (
            MusicSessionPhase.POPULAR_AWAITING_ARTIST
        )
        assert stores[0].snapshot((chat.id, actor.id)).awaiting_input
    finally:
        shutdown(wait_timeout=1)


@pytest.mark.parametrize(
    ("failure", "expected_text"),
    [
        (LookupError("artist missing"), "не найден"),
        (RuntimeError("catalog unavailable"), "Попробуйте позже"),
        (SingleFlightTimeout("catalog timeout"), "из-за задержки каталога"),
    ],
)
def test_top_ten_worker_failure_renders_terminal_message_with_generation(
    monkeypatch,
    failure,
    expected_text,
):
    import music.presentation.telegram.popular_handlers as module

    monkeypatch.setattr(module, "log_incoming", lambda *_args, **_kwargs: "incoming")

    class FailingArtistService:
        def get_popular_tracks(self, _query, **_kwargs):
            raise failure

    bot = FakeBot()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=FailingArtistService(),
    )
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    actor = SimpleNamespace(id=8765, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=-1008765)
    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(
        SimpleNamespace(chat=chat, from_user=actor, text="Missing Artist")
    )

    deadline = time.monotonic() + 2
    try:
        while time.monotonic() < deadline and not any(
            expected_text in text for text, _kwargs in bot.edited
        ):
            time.sleep(0.01)
        assert any(
            expected_text in text for text, _kwargs in bot.edited
        )
    finally:
        shutdown(wait_timeout=1)


def test_again_prompt_send_failure_keeps_existing_result_menu(monkeypatch):
    monkeypatch.setattr(
        "music.presentation.telegram.popular_handlers.record_user_callback",
        lambda _call: None,
    )
    bot = FakeBot()
    service = FakeArtistService()
    shutdown = register_popular_handlers(
        bot,
        lambda *_args, **_kwargs: None,
        artist_service=service,
    )
    actor = SimpleNamespace(id=876, first_name="Tester", username="tester")
    chat = SimpleNamespace(id=987)
    open_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "open_popular_tracks"
    )
    receive_handler = next(
        function
        for _options, function in bot.message_handlers
        if function.__name__ == "receive_artist_name"
    )
    callback_handler = bot.callback_handlers[0][1]

    open_handler(SimpleNamespace(chat=chat, from_user=actor, text=POPULAR_BUTTON))
    receive_handler(
        SimpleNamespace(chat=chat, from_user=actor, text="Example Artist")
    )

    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not any(
        "Топ треков" in text for text, _kwargs in bot.edited
    ):
        time.sleep(0.01)
    result_text, result_kwargs = next(
        (text, kwargs)
        for text, kwargs in reversed(bot.edited)
        if "Топ треков" in text
    )
    assert "Топ треков" in result_text
    menu_message_id = result_kwargs["message_id"]
    again_button = next(
        button
        for row in result_kwargs["reply_markup"].keyboard
        for button in row
        if button.text == "Другой артист"
    )
    bot.send_message = lambda *_args, **_kwargs: None

    try:
        callback_handler(
            SimpleNamespace(
                id="again-send-failure",
                data=again_button.callback_data,
                message=SimpleNamespace(chat=chat, message_id=menu_message_id),
                from_user=actor,
            )
        )
        assert (chat.id, menu_message_id) not in bot.deleted
    finally:
        shutdown(wait_timeout=1)
