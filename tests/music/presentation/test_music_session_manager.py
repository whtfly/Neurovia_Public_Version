import logging
import time

from music.presentation.telegram.music_session_manager import MusicSessionManager


class FakeQueue:
    def __init__(self):
        self.cancelled = []

    def cancel_session(self, session):
        self.cancelled.append(session)


def make_manager(*, ttl=1800):
    pending = {}
    queue = FakeQueue()
    released = []
    bound = []
    deleted_messages = []
    deleted_screens = []
    pruned = []

    def delete_screen(
        chat_id,
        actor_id=None,
        *,
        preserve_active_session=False,
    ):
        assert preserve_active_session is True
        deleted_screens.append((chat_id, actor_id))

    manager = MusicSessionManager(
        music_pending=pending,
        music_task_queue=queue,
        release_unowned_session_guard=released.append,
        bind_session_context=lambda chat_id, session: bound.append(
            (chat_id, session.session_id)
        ),
        delete_session_messages=lambda chat_id, session, **_kwargs: deleted_messages.append(
            (chat_id, session.session_id)
        ),
        delete_music_screen=delete_screen,
        prune_ui_state=pruned.append,
        session_ttl_seconds=ttl,
        anonymous_session_key_offset=1 << 62,
        logger=logging.getLogger("test.music.session"),
    )
    return (
        manager,
        pending,
        queue,
        released,
        bound,
        deleted_messages,
        deleted_screens,
        pruned,
    )


def test_named_sessions_are_scoped_and_trace_context_is_preserved():
    manager, _pending, _queue, _released, bound, _deleted, _screens, _pruned = (
        make_manager()
    )

    alice = manager.create_session(100, ["alice clue"], actor_id=11, trace_id="trace-a")
    bob = manager.create_session(100, ["bob clue"], actor_id=22, trace_id="trace-b")

    assert manager.session_key(100, 11) != manager.session_key(100, 22)
    assert manager.current_session(100, actor_id=11) is alice
    assert manager.current_session(100, actor_id=22) is bob
    assert manager.current_session(100) is None
    assert alice.trace_id == "trace-a"
    assert bob.trace_id == "trace-b"
    assert bound[-2:] == [(100, alice.session_id), (100, bob.session_id)]


def test_anonymous_sessions_receive_unique_storage_keys():
    manager, *_ = make_manager()

    first = manager.create_session(-100, ["first"], actor_id=None)
    second = manager.create_session(-100, ["second"], actor_id=0)

    assert manager.session_storage_key(-100, first) != manager.session_storage_key(
        -100, second
    )
    assert manager.current_session(-100) is None


def test_cancel_if_current_releases_only_the_exact_session():
    manager, _pending, queue, released, _bound, deleted, screens, _pruned = (
        make_manager()
    )
    session = manager.create_session(100, ["clue"], actor_id=11)

    assert manager.cancel_if_current(100, session)
    assert session.cancel_event.is_set()
    assert queue.cancelled == [session]
    assert released == [session]
    assert deleted == [(100, session.session_id)]
    assert screens == [(100, 11)]
    assert not manager.cancel_if_current(100, session)


def test_expired_session_is_invalidated_and_cleaned_up():
    manager, pending, queue, released, _bound, deleted, screens, _pruned = make_manager(
        ttl=1
    )
    session = manager.create_session(100, ["clue"], actor_id=11)
    key = manager.session_key(100, 11)
    pending[key] = "music"
    session.last_activity = time.monotonic() - 2

    assert manager.current_session(100, actor_id=11) is None
    assert session.cancel_event.is_set()
    assert key not in manager.sessions
    assert key not in pending
    assert queue.cancelled == [session]
    assert released == [session]
    assert deleted == [(100, session.session_id)]
    assert screens == [(100, 11)]


def test_expired_anonymous_session_cleans_anonymous_ui_screen():
    manager, _pending, queue, _released, _bound, deleted, screens, _pruned = (
        make_manager(ttl=1)
    )
    session = manager.create_session(-100, ["anonymous clue"], actor_id=None)
    session.last_activity = time.monotonic() - 2

    manager.create_session(-100, ["next request"], actor_id=22)

    assert session.cancel_event.is_set()
    assert queue.cancelled == [session]
    assert deleted == [(-100, session.session_id)]
    assert screens == [(-100, 0)]


def test_anonymous_session_is_not_accessible_through_another_users_callback():
    manager, *_ = make_manager()
    session = manager.create_session(-100, ["anonymous clue"], actor_id=None)

    assert (
        manager.current_session(
            -100,
            session.session_id,
            actor_id=22,
        )
        is None
    )
    assert manager.is_current(-100, session) is True


def test_named_session_callback_requires_exact_owner():
    manager, *_ = make_manager()
    session = manager.create_session(-100, ["private clue"], actor_id=11)

    assert (
        manager.current_session(
            -100,
            session.session_id,
            actor_id=22,
        )
        is None
    )
    assert (
        manager.current_session(
            -100,
            session.session_id,
            actor_id=11,
        )
        is session
    )
