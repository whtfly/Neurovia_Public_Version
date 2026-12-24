import logging
import threading
from types import SimpleNamespace

from music.domain.session_fsm import MusicSessionPhase
from music.presentation.telegram.music_download import MusicDownloadWorkflow
from music.presentation.telegram.music_download_callback import (
    MusicDownloadCallbackWorkflow,
)
from music.presentation.telegram.session import MusicSearchSession
from music.presentation.telegram.session_store import SessionStore


class _Bot:
    def __init__(self):
        self.edited = []

    def edit_message_text(self, *args, **kwargs):
        self.edited.append((args, kwargs))


def _workflow(*, store, queued, restored, allowed=True):
    return MusicDownloadWorkflow(
        bot=_Bot(),
        music_service=object(),
        ai_service=object(),
        sessions=store.sessions,
        sessions_lock=store.lock,
        session_store=store,
        session_storage_key=store.storage_key,
        acquire_music_request=lambda *_args, **_kwargs: ("guard", allowed),
        set_session_id=lambda _value: None,
        is_current=lambda _chat, _session: True,
        acquire_session_slot=lambda *_args, **_kwargs: True,
        music_upload_semaphore=threading.BoundedSemaphore(1),
        log_user_upload_result=lambda *_args, **_kwargs: None,
        filter_unavailable_audio_results=lambda _session, items: items,
        send_audio_results=lambda *_args, **_kwargs: restored.append(True),
        send_session_message=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args, **_kwargs: None,
        delete_music_screen=lambda *_args, **_kwargs: None,
        build_music_reject_markup=lambda _session: None,
        start_music_worker=lambda *_args, **_kwargs: queued(),
        config_module=SimpleNamespace(),
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.download"),
    )


def _registered_session(store):
    session = MusicSearchSession(
        session_id=1,
        cancel_event=threading.Event(),
        owner_id=42,
        phase=MusicSessionPhase.AUDIO_CANDIDATES,
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "url": "https://example.test",
            }
        ],
        results_message_id=99,
    )
    store.sessions[(7, 42)] = session
    return session


def test_five_simultaneous_download_selections_enqueue_exactly_one_worker():
    store = SessionStore(session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0))
    session = _registered_session(store)
    submitted = []
    lock = threading.Lock()

    def submit():
        with lock:
            submitted.append(True)
        return True

    workflow = _workflow(store=store, queued=submit, restored=[])
    threads = [
        threading.Thread(
            target=workflow.start_download,
            args=(7, session, 0, 99, 42),
        )
        for _ in range(5)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=1)

    assert all(not thread.is_alive() for thread in threads)
    assert len(submitted) == 1
    assert session.phase is MusicSessionPhase.DOWNLOADING


def test_queue_rejection_rolls_back_phase_and_restores_audio_keyboard():
    store = SessionStore(session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0))
    session = _registered_session(store)
    restored = []
    workflow = _workflow(store=store, queued=lambda: False, restored=restored)

    workflow.start_download(7, session, 0, 99, 42)

    assert session.phase is MusicSessionPhase.AUDIO_CANDIDATES
    assert restored == [True]


def test_stale_audio_callback_generation_does_not_start_download():
    session = MusicSearchSession(
        session_id=1,
        cancel_event=threading.Event(),
        owner_id=42,
        phase=MusicSessionPhase.AUDIO_CANDIDATES,
        ui_generation=4,
        results_message_id=99,
    )
    started = []
    sent = []

    class Bot:
        def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    workflow = MusicDownloadCallbackWorkflow(
        bot=Bot(),
        current_session=lambda *_args, **_kwargs: session,
        record_user_callback=lambda _call: None,
        start_download=lambda *_args, **_kwargs: started.append(True),
        logger=logging.getLogger("test.music.callback"),
        safe_answer_callback_query=lambda *_args, **_kwargs: None,
    )
    call = SimpleNamespace(
        id="callback",
        data="ytdl:1:3:0",
        message=SimpleNamespace(
            chat=SimpleNamespace(id=7),
            message_id=99,
        ),
        from_user=SimpleNamespace(id=42),
    )

    workflow.handle(call)

    assert started == []
    assert sent and "устарела" in sent[0][1]


def test_request_guard_rejection_rolls_back_and_keeps_keyboard():
    store = SessionStore(session_key=lambda chat_id, actor_id: (chat_id, actor_id or 0))
    session = _registered_session(store)
    restored = []
    queued = []
    workflow = _workflow(
        store=store,
        queued=lambda: queued.append(True) or True,
        restored=restored,
        allowed=False,
    )

    workflow.start_download(7, session, 0, 99, 42)

    assert session.phase is MusicSessionPhase.AUDIO_CANDIDATES
    assert restored == [True]
    assert queued == []
