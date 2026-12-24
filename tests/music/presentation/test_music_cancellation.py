import logging
import threading

from music.presentation.telegram.music_cancellation import MusicCancellationWorkflow
from music.presentation.telegram.session import MusicSearchSession


class FakeQueue:
    def __init__(self, shutdown_result=True):
        self.cancelled = []
        self.shutdown_result = shutdown_result
        self.shutdown_timeouts = []
        self.begin_shutdown_called = False

    def cancel_session(self, session):
        self.cancelled.append(session)

    def begin_shutdown(self):
        self.begin_shutdown_called = True

    def wait_for_shutdown(self, timeout):
        self.shutdown_timeouts.append(timeout)
        return self.shutdown_result


class FakeWorkerManager:
    def __init__(self):
        self.shutdown_marked = False

    def mark_shutdown(self):
        self.shutdown_marked = True


def make_session(session_id, owner_id, phase="audio_candidates"):
    return MusicSearchSession(
        session_id=session_id,
        cancel_event=threading.Event(),
        owner_id=owner_id,
        phase=phase,
    )


def make_workflow(sessions, pending, *, shutdown_result=True):
    queue = FakeQueue(shutdown_result)
    worker_manager = FakeWorkerManager()
    deleted_messages = []
    full_ui_deletions = []
    deleted_screens = []
    released = []

    def delete_screen(
        chat_id,
        actor_id=None,
        *,
        preserve_active_session=False,
    ):
        assert preserve_active_session is True
        deleted_screens.append((chat_id, actor_id))

    workflow = MusicCancellationWorkflow(
        sessions=sessions,
        sessions_lock=threading.RLock(),
        music_pending=pending,
        music_task_queue=queue,
        music_worker_manager=worker_manager,
        session_key=lambda chat_id, actor_id: (chat_id, actor_id),
        delete_session_messages=lambda chat_id, session, *, full_ui=False: (
            deleted_messages.append((chat_id, session.session_id)),
            full_ui_deletions.append(full_ui),
        ),
        delete_music_screen=delete_screen,
        release_unowned_session_guard=released.append,
        logger=logging.getLogger("test.music.cancellation"),
    )
    return (
        workflow,
        queue,
        worker_manager,
        deleted_messages,
        deleted_screens,
        released,
        full_ui_deletions,
    )


def test_cancel_is_scoped_to_one_named_user():
    alice = make_session(1, 11)
    bob = make_session(2, 22)
    sessions = {(100, 11): alice, (100, 22): bob}
    pending = {(100, 11): "lyrics", (100, 22): "continue"}
    (
        workflow,
        queue,
        _worker,
        deleted,
        screens,
        released,
        full_ui_deletions,
    ) = make_workflow(sessions, pending)

    result = workflow.cancel(100, actor_id=11)

    assert result is False
    assert sessions == {(100, 22): bob}
    assert pending == {(100, 22): "continue"}
    assert alice.cancel_event.is_set()
    assert not bob.cancel_event.is_set()
    assert queue.cancelled == [alice]
    assert released == [alice]
    assert deleted == [(100, 1)]
    assert full_ui_deletions == [True]
    assert screens == [(100, 11)]


def test_anonymous_cancel_does_not_cancel_named_users():
    anonymous = make_session(1, None)
    named = make_session(2, 22)
    sessions = {(100, 0): anonymous, (100, 22): named}
    pending = {(100, 0): "lyrics", (100, 22): "continue"}
    (
        workflow,
        queue,
        _worker,
        _deleted,
        _screens,
        _released,
        full_ui_deletions,
    ) = make_workflow(sessions, pending)

    workflow.cancel(100, actor_id=0)

    assert sessions == {(100, 22): named}
    assert anonymous.cancel_event.is_set()
    assert not named.cancel_event.is_set()
    assert queue.cancelled == [anonymous]
    assert full_ui_deletions == [True]


def test_clear_awaiting_clue_only_completes_the_clue_window():
    session = make_session(1, 11, phase="awaiting_clue")
    sessions = {(100, 11): session}
    (
        workflow,
        queue,
        _worker,
        deleted,
        screens,
        released,
        full_ui_deletions,
    ) = make_workflow(sessions, {(100, 11): "lyrics"})

    result = workflow.cancel(100, actor_id=11, clear_awaiting_clue=True)

    assert result is False
    assert session.phase == "completed"
    assert session.awaiting_clue_expires_at is None
    assert not session.cancel_event.is_set()
    assert queue.cancelled == []
    assert deleted == []
    assert screens == []
    assert released == []
    assert full_ui_deletions == []


def test_shutdown_marks_workers_and_reports_incomplete_queue_shutdown():
    session = make_session(1, 11)
    sessions = {(100, 11): session}
    (
        workflow,
        queue,
        worker,
        _deleted,
        screens,
        _released,
        full_ui_deletions,
    ) = make_workflow(
        sessions, {(100, 11): "lyrics"}, shutdown_result=False
    )

    result = workflow.cancel(shutdown=True, wait_timeout=1.25)

    assert result is False
    assert worker.shutdown_marked is True
    assert queue.cancelled == [session]
    assert queue.begin_shutdown_called is True
    assert queue.shutdown_timeouts == [1.25]
    assert session.cancel_event.is_set()
    assert sessions == {}
    assert full_ui_deletions == [False]
    assert screens == [(100, None)]
