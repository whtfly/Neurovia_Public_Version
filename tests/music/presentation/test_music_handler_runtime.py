import logging
import threading

from music.presentation.telegram.music_handler_runtime import (
    build_music_handler_runtime,
)
from music.presentation.telegram.session import MusicSearchSession
from music.infrastructure.task_queue import MusicTaskQueue


class FakeBot:
    def send_message(self, chat_id, text):
        raise AssertionError(f"unexpected message: {chat_id} {text}")


def test_runtime_shares_session_lock_and_builds_context_binding():
    context = {}
    pruned = []
    deleted_messages = []
    deleted_screens = []
    runtime = build_music_handler_runtime(
        bot=FakeBot(),
        request_guard=None,
        music_pending={},
        get_trace_id=lambda: context.get("trace_id", "-"),
        set_trace_id=lambda value: context.__setitem__("trace_id", value),
        set_chat_id=lambda value: context.__setitem__("chat_id", value),
        set_user_id=lambda value: context.__setitem__("user_id", value),
        set_session_id=lambda value: context.__setitem__("session_id", value),
        delete_session_messages=lambda chat_id, session: deleted_messages.append(
            (chat_id, session.session_id)
        ),
        delete_music_screen=lambda chat_id, actor_id=None: deleted_screens.append(
            (chat_id, actor_id)
        ),
        prune_ui_state=lambda now=None: pruned.append(now),
        session_ttl_seconds=1800,
        anonymous_session_key_offset=1 << 62,
        logger=logging.getLogger("test.music.handler_runtime"),
        task_queue_factory=lambda: MusicTaskQueue(max_workers=4, max_pending=100),
    )

    assert runtime.session_manager.lock is runtime.sessions_lock
    assert runtime.worker_manager.sessions_lock is runtime.sessions_lock
    assert runtime.upload_semaphore.acquire(blocking=False)
    assert runtime.upload_semaphore.acquire(blocking=False)
    assert not runtime.upload_semaphore.acquire(blocking=False)
    runtime.upload_semaphore.release()
    runtime.upload_semaphore.release()

    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
        trace_id="trace-7",
    )
    context["trace_id"] = "trace-7"

    runtime.worker_manager.bind_session_context(100, session)

    assert context == {
        "trace_id": "trace-7",
        "chat_id": "100",
        "user_id": "42",
        "session_id": "7",
    }
    assert deleted_messages == []
    assert deleted_screens == []
    assert pruned == []

    runtime.task_queue.shutdown(wait_timeout=0.1)


def test_session_trace_replaces_callback_trace_for_session_lifecycle():
    context = {"trace_id": "callback-trace"}
    runtime = build_music_handler_runtime(
        bot=FakeBot(),
        request_guard=None,
        music_pending={},
        get_trace_id=lambda: context.get("trace_id", "-"),
        set_trace_id=lambda value: context.__setitem__("trace_id", value),
        set_chat_id=lambda value: context.__setitem__("chat_id", value),
        set_user_id=lambda value: context.__setitem__("user_id", value),
        set_session_id=lambda value: context.__setitem__("session_id", value),
        delete_session_messages=lambda *_args: None,
        delete_music_screen=lambda *_args, **_kwargs: None,
        prune_ui_state=lambda *_args, **_kwargs: None,
        session_ttl_seconds=1800,
        anonymous_session_key_offset=1 << 62,
        logger=logging.getLogger("test.music.handler_runtime"),
        task_queue_factory=lambda: MusicTaskQueue(max_workers=1, max_pending=1),
    )
    session = MusicSearchSession(
        session_id=9,
        cancel_event=threading.Event(),
        owner_id=42,
        trace_id="origin-trace",
    )

    runtime.worker_manager.bind_session_context(100, session)

    assert context["trace_id"] == "origin-trace"
    assert context["chat_id"] == "100"
    assert context["user_id"] == "42"
    assert context["session_id"] == "9"
    runtime.task_queue.shutdown(wait_timeout=0.1)
