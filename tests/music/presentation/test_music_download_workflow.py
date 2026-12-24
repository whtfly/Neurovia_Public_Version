import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_download import MusicDownloadWorkflow
from music.presentation.telegram.session import MusicSearchSession


def make_workflow(
    session,
    sessions,
    *,
    acquire_calls,
    worker_calls,
    worker_accepts=True,
    guard_allowed=True,
    send_results=None,
    clear_guard=None,
):
    return MusicDownloadWorkflow(
        bot=SimpleNamespace(),
        music_service=SimpleNamespace(),
        ai_service=SimpleNamespace(),
        sessions=sessions,
        sessions_lock=threading.RLock(),
        session_storage_key=lambda chat_id, current: (chat_id, current.owner_id or 0),
        clear_session_guard=clear_guard or (lambda _session: None),
        acquire_music_request=lambda *args, **kwargs: (
            acquire_calls.append((args, kwargs)) or (42, guard_allowed)
        ),
        set_session_id=lambda _session_id: None,
        is_current=lambda _chat_id, current: current is session,
        acquire_session_slot=lambda *_args, **_kwargs: True,
        music_upload_semaphore=threading.BoundedSemaphore(1),
        log_user_upload_result=lambda *_args, **_kwargs: None,
        filter_unavailable_audio_results=lambda _session, results: results,
        send_audio_results=send_results or (lambda *_args, **_kwargs: None),
        send_session_message=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        delete_music_screen=lambda *_args, **_kwargs: None,
        build_music_reject_markup=lambda _session: None,
        start_music_worker=lambda target, **kwargs: (
            worker_calls.append((target, kwargs)) or worker_accepts
        ),
        config_module=SimpleNamespace(TEMP_DIR=".", MAX_AUDIO_UPLOAD_BYTES=1000000),
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.download"),
    )


def test_stale_download_callback_is_rejected_before_guard_or_queue_admission():
    session = MusicSearchSession(
        session_id=5,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[{"title": "Track", "url": "https://example.com/track"}],
        results_message_id=100,
    )
    sessions = {(900, 42): session}
    acquire_calls = []
    worker_calls = []
    workflow = make_workflow(
        session, sessions, acquire_calls=acquire_calls, worker_calls=worker_calls
    )

    workflow.start_download(900, session, 0, message_id=101, actor_id=42)

    assert session.phase == "audio_candidates"
    assert acquire_calls == []
    assert worker_calls == []


def test_rejected_download_worker_restores_audio_result_keyboard():
    session = MusicSearchSession(
        session_id=6,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    sessions = {(900, 42): session}
    acquire_calls = []
    worker_calls = []
    restored = []
    workflow = make_workflow(
        session,
        sessions,
        acquire_calls=acquire_calls,
        worker_calls=worker_calls,
        worker_accepts=False,
        send_results=lambda *args, **kwargs: restored.append((args, kwargs)),
    )

    workflow.start_download(900, session, 0, message_id=100, actor_id=42)

    assert session.phase == "audio_candidates"
    assert len(restored) == 1
    assert restored[0][0][2] == session.audio_results


def test_download_rate_limit_restores_audio_result_keyboard():
    session = MusicSearchSession(
        session_id=8,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    sessions = {(900, 42): session}
    acquire_calls = []
    worker_calls = []
    restored = []
    workflow = make_workflow(
        session,
        sessions,
        acquire_calls=acquire_calls,
        worker_calls=worker_calls,
        guard_allowed=False,
        send_results=lambda *args, **kwargs: restored.append((args, kwargs)),
    )

    workflow.start_download(900, session, 0, message_id=100, actor_id=42)

    assert session.phase == "audio_candidates"
    assert worker_calls == []
    assert len(restored) == 1


def test_download_guard_exception_restores_selectable_results():
    session = MusicSearchSession(
        session_id=9,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    sessions = {(900, 42): session}
    acquire_calls = []
    worker_calls = []
    restored = []
    workflow = make_workflow(
        session,
        sessions,
        acquire_calls=acquire_calls,
        worker_calls=worker_calls,
        send_results=lambda *args, **kwargs: restored.append((args, kwargs)),
    )

    def fail_admission(*_args, **_kwargs):
        raise RuntimeError("request guard unavailable")

    workflow._acquire_music_request = fail_admission
    workflow.start_download(900, session, 0, message_id=100, actor_id=42)

    assert session.phase == "audio_candidates"
    assert worker_calls == []
    assert len(restored) == 1
    assert restored[0][0][2] == session.audio_results


def test_repeated_download_attempts_use_distinct_temporary_names(tmp_path, monkeypatch):
    import music.presentation.telegram.music_download_execution as execution_module

    monkeypatch.setattr(execution_module.time, "time", lambda: 100.0)
    session = MusicSearchSession(
        session_id=12,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
        audio_results=[
            {"title": "First", "url": "https://youtube.com/first"},
            {"title": "Second", "url": "https://youtube.com/second"},
        ],
    )
    workflow = make_workflow(
        session,
        {(900, 42): session},
        acquire_calls=[],
        worker_calls=[],
    )
    workflow._config.TEMP_DIR = tmp_path
    paths = []

    def fake_download(_chat_id, _session, _track, base_path, _attempt_id, _prefixes):
        paths.append(base_path)
        return None, []

    workflow._download_selected_track = fake_download
    first_track, second_track = session.audio_results
    workflow._execute_download(900, session, first_track, None, 42)
    workflow._execute_download(900, session, second_track, None, 42)

    assert len(paths) == 2
    assert paths[0].parent == tmp_path
    assert paths[1].parent == tmp_path
    assert paths[0].name.startswith("dl_900_12_1_")
    assert paths[1].name.startswith("dl_900_12_2_")
    assert paths[0] != paths[1]


def test_async_worker_start_failure_restores_download_candidates():
    session = MusicSearchSession(
        session_id=20,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    sessions = {(900, 42): session}
    restored = []
    worker_kwargs = {}

    def start_worker(_target, **kwargs):
        worker_kwargs.update(kwargs)
        kwargs["on_start_failure"]()
        return True

    workflow = make_workflow(
        session,
        sessions,
        acquire_calls=[],
        worker_calls=[],
        send_results=lambda *args, **kwargs: restored.append((args, kwargs)),
    )
    workflow._start_music_worker = start_worker

    workflow.start_download(900, session, 0, message_id=100, actor_id=42)

    assert session.phase == "audio_candidates"
    assert len(restored) == 1
    assert restored[0][0][2] == session.audio_results
    assert callable(worker_kwargs["on_start_failure"])


def test_download_admission_does_not_claim_request_guard_concurrency_slot():
    session = MusicSearchSession(
        session_id=21,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    sessions = {(900, 42): session}
    worker_calls = []
    released = []
    workflow = make_workflow(
        session,
        sessions,
        acquire_calls=[],
        worker_calls=worker_calls,
    )
    workflow._clear_session_guard = lambda current: released.append(current)

    workflow.start_download(900, session, 0, message_id=100, actor_id=42)

    assert session.guard_user_id == 42
    assert session.guard_owner is None
    assert released == []
    assert len(worker_calls) == 1


def test_download_worker_does_not_release_another_request_concurrency_slot():
    from security.request_guard import RequestGuard
    from music.presentation.telegram.music_request_admission import (
        MusicRequestAdmission,
    )
    from music.presentation.telegram.music_worker_manager import MusicWorkerManager

    class Queue:
        def __init__(self):
            self.callbacks = None

        def submit(self, _owner_id, _session, _target, **kwargs):
            self.callbacks = kwargs
            return True, "queued", 0

    guard = RequestGuard(min_interval_seconds=0)
    active = guard.try_acquire(42, reserve_concurrency=True)
    assert active.allowed
    assert guard._users[42].in_flight == 1

    queue = Queue()
    manager = MusicWorkerManager(
        SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        queue,
        threading.RLock(),
        lambda *_args: None,
        anonymous_session_key_offset=10_000_000_000,
        logger=logging.getLogger("test.music.download.guard"),
    )
    admission = MusicRequestAdmission(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        request_guard=guard,
        get_trace_id=lambda: "music-download-test",
        logger=logging.getLogger("test.music.download.guard"),
    )
    session = MusicSearchSession(
        session_id=22,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    workflow = make_workflow(
        session,
        {(900, 42): session},
        acquire_calls=[],
        worker_calls=[],
    )
    workflow._acquire_music_request = admission.acquire
    workflow._start_music_worker = manager.start

    workflow.start_download(900, session, 0, message_id=100, actor_id=42)
    queue.callbacks["on_start"]()
    queue.callbacks["on_finish"]()

    assert session.guard_user_id == 42
    assert session.guard_owner is None
    assert guard._users[42].in_flight == 1
    assert guard._global_in_flight == 1
    guard.release(42)


def test_late_worker_start_failure_cannot_overwrite_restored_result_keyboard():
    callback_started = threading.Event()
    callback_finished = threading.Event()
    events = []
    session = MusicSearchSession(
        session_id=23,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://youtube.com/watch?v=track",
            }
        ],
        results_message_id=100,
    )
    callback_thread = None
    start_failure_callback = None

    class Bot:
        def edit_message_text(self, *_args, **_kwargs):
            nonlocal callback_thread
            callback_thread = threading.Thread(target=run_start_failure_callback)
            callback_thread.start()
            assert callback_started.wait(timeout=1)
            callback_finished.wait(timeout=0.05)
            events.append("preparing")

    def send_results(*_args, **_kwargs):
        with session.ui_lock:
            events.append("results")

    def run_start_failure_callback():
        callback_started.set()
        start_failure_callback()
        callback_finished.set()

    def start_worker(_target, **kwargs):
        nonlocal start_failure_callback
        start_failure_callback = kwargs["on_start_failure"]
        return True

    workflow = make_workflow(
        session,
        {(900, 42): session},
        acquire_calls=[],
        worker_calls=[],
        send_results=send_results,
    )
    workflow._bot = Bot()
    workflow._start_music_worker = start_worker

    workflow.start_download(900, session, 0, message_id=100, actor_id=42)
    assert callback_thread is not None
    callback_thread.join(timeout=1)

    assert not callback_thread.is_alive()
    assert session.phase == "audio_candidates"
    assert events == ["preparing", "results"]
