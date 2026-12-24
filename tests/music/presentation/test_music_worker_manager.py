import logging
import threading

from music.presentation.telegram.music_worker_manager import MusicWorkerManager
from music.presentation.telegram.session import MusicSearchSession


class FakeBot:
    def __init__(self, *, fail=False):
        self.messages = []
        self.fail = fail

    def send_message(self, chat_id, text):
        if self.fail:
            raise RuntimeError("Telegram unavailable")
        self.messages.append((chat_id, text))


class FakeQueue:
    def __init__(self, result=(True, "queued", 1)):
        self.result = result
        self.submissions = []

    def submit(self, owner_id, session, target, **kwargs):
        self.submissions.append((owner_id, session, target, kwargs))
        return self.result


def make_manager(*, queue_result=(True, "queued", 1)):
    bot = FakeBot()
    queue = FakeQueue(queue_result)
    bound = []
    manager = MusicWorkerManager(
        bot,
        queue,
        threading.RLock(),
        lambda chat_id, session: bound.append((chat_id, session.session_id)),
        anonymous_session_key_offset=10_000_000,
        logger=logging.getLogger("test.music.worker"),
    )
    return bot, queue, bound, manager


def make_session(*, owner_id=42, guard_user_id=None):
    return MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=owner_id,
        guard_user_id=guard_user_id,
    )


def test_start_preserves_named_owner_and_worker_callbacks():
    _bot, queue, bound, manager = make_manager()
    session = make_session(guard_user_id=42)

    assert manager.start(lambda: None, name="lyrics", chat_id=100, session=session)

    owner_id, queued_session, _target, callbacks = queue.submissions[0]
    assert owner_id == 42
    assert queued_session is session
    assert bound == [(100, 7)]

    callbacks["on_start"]()
    assert session.guard_owner == "lyrics"

    callbacks["on_finish"]()
    assert session.guard_owner is None


def test_start_uses_session_scoped_identity_for_anonymous_updates():
    _bot, queue, _bound, manager = make_manager()
    session = make_session(owner_id=None)

    assert manager.start(lambda: None, name="audio", chat_id=-100, session=session)
    assert queue.submissions[0][0] == 10_000_007


def test_queue_rejection_releases_unowned_guard_reservation():
    bot, _queue, _bound, manager = make_manager(
        queue_result=(False, "queue_full", 100)
    )
    session = make_session(guard_user_id=42)

    assert not manager.start(lambda: None, name="audio", chat_id=100, session=session)

    assert session.guard_user_id is None
    assert bot.messages and "Очередь" in bot.messages[0][1]


def test_shutdown_rejects_new_worker_and_releases_guard():
    bot, queue, _bound, manager = make_manager()
    session = make_session(guard_user_id=42)
    manager.mark_shutdown()

    assert not manager.start(lambda: None, name="audio", chat_id=100, session=session)

    assert queue.submissions == []
    assert "завершает работу" in bot.messages[0][1]


def test_worker_start_failure_completes_session_and_notifies_user():
    bot = FakeBot()

    class StartFailedQueue(FakeQueue):
        def submit(self, owner_id, session, target, **kwargs):
            self.submissions.append((owner_id, session, target, kwargs))
            # MusicTaskQueue invokes on_finish when Thread.start() fails.
            kwargs["on_finish"]()
            return True, "queued", 1

    queue = StartFailedQueue()
    manager = MusicWorkerManager(
        bot,
        queue,
        threading.RLock(),
        lambda *_args: None,
        anonymous_session_key_offset=10_000_000,
        logger=logging.getLogger("test.music.worker"),
    )
    session = make_session()
    session.phase = "audio_search"

    assert manager.start(
        lambda: None,
        name="audio",
        chat_id=100,
        session=session,
    )

    assert session.phase == "completed"
    assert bot.messages
    assert "Не удалось запустить" in bot.messages[0][1]


def test_queue_rejection_notification_failure_does_not_escape_or_leak_guard():
    bot = FakeBot(fail=True)
    queue = FakeQueue(result=(False, "queue_full", 100))
    manager = MusicWorkerManager(
        bot,
        queue,
        threading.RLock(),
        lambda *_args: None,
        anonymous_session_key_offset=10_000_000,
        logger=logging.getLogger("test.music.worker"),
    )
    session = make_session(guard_user_id=42)

    assert not manager.start(lambda: None, name="audio", chat_id=100, session=session)

    assert session.guard_user_id is None


def test_context_binding_failure_rejects_worker_and_releases_guard():
    bot = FakeBot()
    queue = FakeQueue()

    def fail_binding(*_args):
        raise RuntimeError("context unavailable")

    manager = MusicWorkerManager(
        bot,
        queue,
        threading.RLock(),
        fail_binding,
        anonymous_session_key_offset=10_000_000,
        logger=logging.getLogger("test.music.worker"),
    )
    session = make_session(guard_user_id=42)

    assert not manager.start(lambda: None, name="audio", chat_id=100, session=session)

    assert queue.submissions == []
    assert session.guard_user_id is None
    assert bot.messages
    assert "Не удалось запустить" in bot.messages[0][1]


def test_queue_submission_exception_rejects_worker_and_notifies_user():
    class BrokenQueue(FakeQueue):
        def submit(self, *_args, **_kwargs):
            raise RuntimeError("queue unavailable")

    bot = FakeBot()
    queue = BrokenQueue()
    manager = MusicWorkerManager(
        bot,
        queue,
        threading.RLock(),
        lambda *_args: None,
        anonymous_session_key_offset=10_000_000,
        logger=logging.getLogger("test.music.worker"),
    )
    session = make_session(guard_user_id=42)

    assert not manager.start(lambda: None, name="audio", chat_id=100, session=session)

    assert session.guard_user_id is None
    assert bot.messages
    assert "Не удалось запустить" in bot.messages[0][1]


def test_queue_position_notification_failure_keeps_accepted_worker():
    bot = FakeBot(fail=True)
    queue = FakeQueue(result=(True, "queued", 2))
    manager = MusicWorkerManager(
        bot,
        queue,
        threading.RLock(),
        lambda *_args: None,
        anonymous_session_key_offset=10_000_000,
        logger=logging.getLogger("test.music.worker"),
    )

    assert manager.start(
        lambda: None,
        name="audio",
        chat_id=100,
        session=make_session(),
    )
    assert len(queue.submissions) == 1


def test_worker_start_failure_uses_operation_recovery_callback():
    _bot, _queue, _bound, manager = make_manager()
    session = make_session()
    session.phase = "downloading"
    recovered = []

    class StartFailedQueue(FakeQueue):
        def submit(self, owner_id, queued_session, target, **kwargs):
            self.submissions.append((owner_id, queued_session, target, kwargs))
            kwargs["on_finish"]()
            return True, "queued", 1

    manager.task_queue = StartFailedQueue()
    assert manager.start(
        lambda: None,
        name="music-download",
        chat_id=100,
        session=session,
        on_start_failure=lambda: recovered.append(session.phase),
    )

    assert recovered == ["downloading"]
    assert session.phase == "downloading"
    assert not _bot.messages


def test_worker_start_uses_session_owner_without_guard_dependency():
    _bot, queue, _bound, manager = make_manager()
    session = make_session()

    assert manager.start(
        lambda: None,
        name="music-download",
        chat_id=100,
        session=session,
    )

    callbacks = queue.submissions[0][3]
    callbacks["on_start"]()

    assert session.guard_owner == "music-download"
    assert session.guard_user_id == 42
