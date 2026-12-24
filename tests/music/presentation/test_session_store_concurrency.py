import threading
import time
from types import SimpleNamespace

from music.domain.session_fsm import MusicSessionPhase
from music.presentation.telegram.session_store import SessionStore


def _make_store():
    return SessionStore(session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0))


def _session(session_id, phase=MusicSessionPhase.AUDIO_CANDIDATES):
    return SimpleNamespace(
        session_id=session_id,
        owner_id=42,
        phase=phase,
        cancel_event=threading.Event(),
        attempt_token=0,
        last_activity=time.monotonic(),
        results_message_id=900,
        upload_lock=threading.Lock(),
    )


def test_session_store_transition_is_compare_and_swap():
    store = _make_store()
    session = _session(1)
    store.sessions[(7, 42)] = session

    token = store.transition(
        7,
        session,
        MusicSessionPhase.AUDIO_CANDIDATES,
        MusicSessionPhase.DOWNLOAD_QUEUED,
        expected_message_id=900,
        require_message_match=True,
    )

    assert token == 1
    assert session.phase is MusicSessionPhase.DOWNLOAD_QUEUED
    assert (
        store.transition(
            7,
            session,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.DOWNLOAD_QUEUED,
        )
        is None
    )


def test_session_store_rejects_stale_message_id():
    store = _make_store()
    session = _session(1)
    store.sessions[(7, 42)] = session

    assert (
        store.transition(
            7,
            session,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.DOWNLOAD_QUEUED,
            expected_message_id=901,
            require_message_match=True,
        )
        is None
    )
    assert session.phase is MusicSessionPhase.AUDIO_CANDIDATES


def test_session_store_rollback_requires_matching_attempt_token():
    store = _make_store()
    session = _session(1)
    store.sessions[(7, 42)] = session
    token = store.transition(
        7,
        session,
        MusicSessionPhase.AUDIO_CANDIDATES,
        MusicSessionPhase.DOWNLOAD_QUEUED,
    )

    assert store.rollback_transition(
        7,
        session,
        attempt_token=token,
        expected_phase=MusicSessionPhase.DOWNLOAD_QUEUED,
        restore_phase=MusicSessionPhase.AUDIO_CANDIDATES,
    )
    assert not store.rollback_transition(
        7,
        session,
        attempt_token=token,
        expected_phase=MusicSessionPhase.DOWNLOAD_QUEUED,
        restore_phase=MusicSessionPhase.AUDIO_CANDIDATES,
    )


def test_cancel_does_not_wait_for_upload_lock():
    store = _make_store()
    session = _session(1)
    store.sessions[(7, 42)] = session
    assert session.upload_lock.acquire(blocking=False)

    completed = threading.Event()
    worker = threading.Thread(
        target=lambda: (store.cancel_if_current(7, session), completed.set())
    )
    try:
        worker.start()
        assert completed.wait(0.05)
        assert session.cancel_event.is_set()
        assert session.phase is MusicSessionPhase.CANCELLED
    finally:
        session.upload_lock.release()
        worker.join(timeout=1)


def test_expire_stale_invalidates_sessions_without_upload_lock():
    now = [100.0]
    store = SessionStore(
        session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0),
        clock=lambda: now[0],
    )
    session = _session(1)
    session.last_activity = 1.0
    store.sessions[(7, 42)] = session
    assert session.upload_lock.acquire(blocking=False)
    try:
        expired = store.expire_stale(30.0)
        assert expired == [session]
        assert session.cancel_event.is_set()
        assert session.phase is MusicSessionPhase.EXPIRED
    finally:
        session.upload_lock.release()


def test_create_replaces_previous_session_without_waiting_for_upload_lock():
    store = _make_store()
    first, previous = store.create(
        7, lambda session_id: _session(session_id), actor_id=42
    )
    assert previous is None
    assert first is store.get_current(7, actor_id=42)
    assert first.upload_lock.acquire(blocking=False)
    try:
        second, replaced = store.create(
            7,
            lambda session_id: _session(session_id),
            actor_id=42,
        )
        assert replaced is first
        assert second is store.get_current(7, actor_id=42)
        assert first.cancel_event.is_set()
        assert first.phase is MusicSessionPhase.CANCELLED
    finally:
        first.upload_lock.release()


def test_five_parallel_cas_transitions_have_one_winner():
    store = _make_store()
    session = _session(1)
    store.sessions[(7, 42)] = session
    results = []
    result_lock = threading.Lock()

    def select():
        token = store.transition(
            7,
            session,
            MusicSessionPhase.AUDIO_CANDIDATES,
            MusicSessionPhase.DOWNLOAD_QUEUED,
        )
        with result_lock:
            results.append(token)

    threads = [threading.Thread(target=select) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=1)

    assert all(not thread.is_alive() for thread in threads)
    assert sum(token is not None for token in results) == 1
    assert session.attempt_token == 1


def test_session_store_rejects_boolean_session_and_actor_ids():
    store = _make_store()
    session = _session(1)
    session.owner_id = 1
    store.sessions[(7, 1)] = session

    assert store.get_current(7, session_id=True, actor_id=1) is None
    assert store.get_current(7, session_id=1, actor_id=True) is None
    session.owner_id = True
    assert store.get_current(7, session_id=1, actor_id=1) is None
