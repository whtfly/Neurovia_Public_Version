import logging
import threading
from pathlib import Path
from types import SimpleNamespace

from music.presentation.telegram.music_cancellation import MusicCancellationWorkflow
from music.presentation.telegram.music_download_execution import (
    MusicDownloadExecutionMixin,
)
from music.presentation.telegram.music_download_outcome import (
    MusicDownloadOutcomeMixin,
)
from music.presentation.telegram.music_helpers import _build_music_reject_markup
from music.presentation.telegram.session import MusicSearchSession


class _CancelAfterUploadAdmissionLock:
    """Trigger cancellation immediately after the upload admission lock exits."""

    def __init__(self):
        self._lock = threading.RLock()
        self.context_count = 0
        self.cancel_result = None
        self.cancel_callback = None
        self._triggered = False

    def __enter__(self):
        self._lock.acquire()
        self.context_count += 1
        return self

    def __exit__(self, *_args):
        self._lock.release()
        if self.context_count == 2 and not self._triggered:
            self._triggered = True
            self.cancel_result = self.cancel_callback()
        return False


class _Bot:
    def __init__(self):
        self.sent_audio = []

    def send_chat_action(self, *_args):
        return None

    def send_audio(self, chat_id, *, audio, **_kwargs):
        payload = audio.read() if hasattr(audio, "read") else audio
        self.sent_audio.append((chat_id, payload))
        return SimpleNamespace(message_id=55)


class _DownloadWorker(MusicDownloadExecutionMixin):
    def __init__(self, tmp_path, session, sessions, sessions_lock):
        self._config = SimpleNamespace(
            TEMP_DIR=tmp_path,
            MAX_AUDIO_UPLOAD_BYTES=1_000_000,
        )
        self._sessions = sessions
        self._sessions_lock = sessions_lock
        self._session_storage_key = lambda chat_id, current: (
            chat_id,
            current.owner_id,
        )
        self._bot = _Bot()
        self._music_service = SimpleNamespace(
            get_cached_telegram_file_id=lambda *_args: None,
            cache_telegram_file_id=lambda *_args: True,
            invalidate_telegram_file_id=lambda *_args: True,
        )
        self._music_upload_semaphore = threading.BoundedSemaphore(1)
        self._logger = logging.getLogger("test.music.download.execution")
        self._awaiting_clue_ttl_seconds = 180
        self._is_current = lambda _chat_id, current: current is session
        self._acquire_session_slot = lambda semaphore, _session, timeout: (
            semaphore.acquire(timeout=timeout)
        )
        self._download_selected_track = self._download
        self._finalize_download_success = lambda *_args, **_kwargs: None
        self._handle_download_execution_error = self._raise_error

    @staticmethod
    def _raise_error(*_args, **_kwargs):
        raise AssertionError("download execution unexpectedly failed")

    def _download(self, _chat_id, _session, _track, _base_path, _attempt, _prefixes):
        path = Path(self._config.TEMP_DIR) / "audio.mp3"
        path.write_bytes(b"audio")
        return path, []


def test_upload_admission_is_visible_atomically_to_cancellation(tmp_path):
    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )
    sessions = {(100, 42): session}
    lock = _CancelAfterUploadAdmissionLock()
    worker = _DownloadWorker(tmp_path, session, sessions, lock)

    cancellation = MusicCancellationWorkflow(
        sessions=sessions,
        sessions_lock=lock,
        music_pending=SimpleNamespace(pop=lambda *_args, **_kwargs: None),
        music_task_queue=SimpleNamespace(cancel_session=lambda *_args: None),
        music_worker_manager=SimpleNamespace(
            release_unowned_session_guard=lambda _session: None,
            mark_shutdown=lambda: None,
        ),
        session_key=lambda chat_id, actor_id: (chat_id, actor_id),
        delete_session_messages=lambda *_args, **_kwargs: None,
        delete_music_screen=lambda *_args, **_kwargs: None,
        release_unowned_session_guard=lambda _session: None,
        logger=logging.getLogger("test.music.download.cancellation"),
    )
    lock.cancel_callback = lambda: cancellation.cancel(
        100,
        actor_id=42,
    )

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "url": "https://youtube.com/watch?v=track",
        },
        message_id=None,
        actor_id=42,
    )

    assert lock.cancel_result is True
    assert worker._bot.sent_audio == [(100, b"audio")]


def test_unavailable_soundcloud_is_removed_from_later_result_pages():
    from music.presentation.telegram.music_helpers import (
        _filter_unavailable_audio_results,
    )

    session = MusicSearchSession(
        session_id=12,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
    )
    session.unavailable_sources.add("soundcloud")
    results = [
        {"source": "SoundCloud", "url": "https://soundcloud.com/artist/track"},
        {"source": "YouTube", "url": "https://youtube.com/watch?v=track"},
        {"source": "Other", "url": "https://example.test/track"},
    ]

    assert _filter_unavailable_audio_results(session, results) == [
        results[1],
        results[2],
    ]


def test_cached_telegram_file_id_skips_provider_download(tmp_path):
    session = MusicSearchSession(
        session_id=8, cancel_event=threading.Event(), owner_id=42, phase="downloading"
    )
    sessions = {(100, 42): session}
    worker = _DownloadWorker(tmp_path, session, sessions, threading.RLock())
    worker._music_service.get_cached_telegram_file_id = lambda *_args: (
        "cached-telegram-file-id"
    )
    downloaded = []
    worker._download_selected_track = lambda *_args: (
        downloaded.append(True) or (None, [])
    )

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-8",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track8",
        },
        message_id=None,
        actor_id=42,
    )

    assert worker._bot.sent_audio == [(100, "cached-telegram-file-id")]
    assert downloaded == []
    assert session.phase == "completed"


def test_cached_upload_finalizer_failure_does_not_start_duplicate_download(tmp_path):
    session = MusicSearchSession(
        session_id=11, cancel_event=threading.Event(), owner_id=42, phase="downloading"
    )
    sessions = {(100, 42): session}
    worker = _DownloadWorker(tmp_path, session, sessions, threading.RLock())
    worker._music_service.get_cached_telegram_file_id = lambda *_args: "cached-file-id"
    download_calls = []
    handler_calls = []
    worker._download_selected_track = lambda *_args: (
        download_calls.append(True) or (None, [])
    )

    def fail_finalize(*_args):
        raise RuntimeError("UI finalization failed")

    worker._finalize_download_success = fail_finalize
    worker._handle_download_execution_error = lambda *args: handler_calls.append(args)

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-11",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track11",
        },
        message_id=None,
        actor_id=42,
    )

    assert worker._bot.sent_audio == [(100, "cached-file-id")]
    assert download_calls == []
    assert len(handler_calls) == 1
    assert handler_calls[0][5] is True
    assert handler_calls[0][6] is True


def test_confirmed_audio_upload_persists_telegram_file_id(tmp_path):
    class BotWithAudioFileId(_Bot):
        def send_audio(self, chat_id, *, audio, **_kwargs):
            payload = audio.read() if hasattr(audio, "read") else audio
            self.sent_audio.append((chat_id, payload))
            return SimpleNamespace(
                message_id=56,
                audio=SimpleNamespace(file_id="uploaded-file-id"),
            )

    session = MusicSearchSession(
        session_id=10, cancel_event=threading.Event(), owner_id=42, phase="downloading"
    )
    sessions = {(100, 42): session}
    worker = _DownloadWorker(tmp_path, session, sessions, threading.RLock())
    worker._bot = BotWithAudioFileId()
    cached = []
    worker._music_service.cache_telegram_file_id = lambda *args: (
        cached.append(args) or True
    )

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-10",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track10",
        },
        message_id=None,
        actor_id=42,
    )

    assert cached == [("YouTube", "track-10", "uploaded-file-id", "best")]
    assert session.candidates == [
        {
            "id": "track-10",
            "artist": "Artist",
            "title": "Track",
        }
    ]


def test_download_success_attaches_lyrics_and_reject_actions_to_audio():
    class Finalizer(MusicDownloadOutcomeMixin):
        def __init__(self, session):
            self._sessions = {(100, 42): session}
            self._sessions_lock = threading.RLock()
            self._session_storage_key = (
                lambda _chat_id, current: (100, current.owner_id)
            )
            self._is_current = lambda _chat_id, current: current is session
            self._ai_service = SimpleNamespace(
                remember_song=lambda *_args, **_kwargs: None
            )
            self._logger = logging.getLogger("test.music.download.finalizer")
            self._bot = SimpleNamespace(
                edited_markup=[],
                deleted=[],
                edit_message_reply_markup=lambda **kwargs: (
                    self._bot.edited_markup.append(kwargs)
                ),
                delete_message=lambda *args: self._bot.deleted.append(args),
            )
            self._build_music_reject_markup = _build_music_reject_markup
            self._log_user_upload_result = lambda *_args, **_kwargs: None
            self._clear_search_status = lambda *_args: None
            self._delete_music_screen = lambda *_args, **_kwargs: None

    session = MusicSearchSession(
        session_id=123,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )
    session.candidates = [
        {"id": "track-123", "artist": "Artist", "title": "Track"}
    ]
    finalizer = Finalizer(session)

    finalizer._finalize_download_success(
        100,
        session,
        {"artist": "Artist", "title": "Track", "source": "YouTube"},
        SimpleNamespace(message_id=55),
        1024,
        77,
        1,
    )

    assert session.phase == "completed"
    assert session.completed_audio_message_id == 55
    assert len(finalizer._bot.edited_markup) == 2
    assert finalizer._bot.edited_markup[0]["message_id"] == 55
    assert finalizer._bot.edited_markup[1] == {
        "chat_id": 100,
        "message_id": 77,
        "reply_markup": None,
    }
    assert finalizer._bot.deleted == []
    buttons = [
        button
        for row in finalizer._bot.edited_markup[0]["reply_markup"].keyboard
        for button in row
    ]
    assert [button.text for button in buttons] == ["Не та песня?", "Текст песни"]


def test_download_finalizer_preserves_lyrics_screen_markup():
    class Finalizer(MusicDownloadOutcomeMixin):
        def __init__(self, session):
            self._sessions = {(100, 42): session}
            self._sessions_lock = threading.RLock()
            self._session_storage_key = (
                lambda _chat_id, current: (100, current.owner_id)
            )
            self._is_current = lambda _chat_id, current: current is session
            self._ai_service = SimpleNamespace(
                remember_song=lambda *_args, **_kwargs: None
            )
            self._logger = logging.getLogger("test.music.download.lyrics_screen")
            self._bot = SimpleNamespace(
                edit_message_reply_markup=lambda **_kwargs: None,
                delete_message=lambda *_args: None,
            )
            self._build_music_reject_markup = _build_music_reject_markup
            self._log_user_upload_result = lambda *_args, **_kwargs: None
            self._clear_search_status = lambda *_args: None
            self.deleted_screens = []
            self._delete_music_screen = (
                lambda *args, **kwargs: self.deleted_screens.append((args, kwargs))
            )

    session = MusicSearchSession(
        session_id=124,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )
    session.candidates = [{"artist": "Artist", "title": "Track"}]
    finalizer = Finalizer(session)

    finalizer._finalize_download_success(
        100,
        session,
        {"artist": "Artist", "title": "Track"},
        SimpleNamespace(message_id=56),
        1024,
        None,
        1,
    )

    assert finalizer.deleted_screens == [
        (
            (100,),
            {
                "actor_id": 42,
                "preserve_lyrics_page_markup": True,
            },
        )
    ]


def test_download_markup_always_contains_both_actions_without_candidate():
    session = MusicSearchSession(
        session_id=125,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )

    markup = _build_music_reject_markup(session)

    assert [button.text for row in markup.keyboard for button in row] == [
        "Не та песня?",
        "Текст песни",
    ]


def test_invalid_cached_file_id_is_invalidated_then_normal_download_runs(tmp_path):
    class InvalidCachedIdBot(_Bot):
        def send_audio(self, chat_id, *, audio, **kwargs):
            if isinstance(audio, str):
                error = RuntimeError("Bad Request: wrong file identifier")
                error.error_code = 400
                raise error
            return super().send_audio(chat_id, audio=audio, **kwargs)

    session = MusicSearchSession(
        session_id=9, cancel_event=threading.Event(), owner_id=42, phase="downloading"
    )
    sessions = {(100, 42): session}
    worker = _DownloadWorker(tmp_path, session, sessions, threading.RLock())
    worker._bot = InvalidCachedIdBot()
    cached = []
    invalidated = []
    worker._music_service.get_cached_telegram_file_id = lambda *_args: "stale-file-id"
    worker._music_service.invalidate_telegram_file_id = lambda *args: (
        invalidated.append(args) or True
    )
    worker._download_selected_track = lambda *args: (
        cached.append(True) or ((Path(tmp_path) / "fallback.mp3"), [])
    )
    Path(tmp_path, "fallback.mp3").write_bytes(b"fallback")

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-9",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track9",
        },
        message_id=None,
        actor_id=42,
    )

    assert invalidated == [("YouTube", "track-9", "best")]
    assert cached == [True]
    assert worker._bot.sent_audio == [(100, b"fallback")]


def test_unexpected_download_failure_restores_selectable_audio_results():
    from music.presentation.telegram.music_download_outcome import (
        MusicDownloadOutcomeMixin,
    )

    class Outcome(MusicDownloadOutcomeMixin):
        def __init__(self):
            self.restored = []
            self.messages = []
            self._awaiting_clue_ttl_seconds = 180
            self._logger = logging.getLogger("test.music.download.outcome")

        def _is_current(self, _chat_id, _session):
            return True

        def _log_user_upload_result(self, *_args, **_kwargs):
            raise RuntimeError("upload telemetry unavailable")

        def _send_audio_results(self, *args, **kwargs):
            self.restored.append((args, kwargs))

        def _send_session_message(self, *args, **kwargs):
            self.messages.append((args, kwargs))

    track = {
        "title": "Track",
        "artist": "Artist",
        "source": "YouTube",
        "url": "https://youtube.com/watch?v=track",
    }
    session = MusicSearchSession(
        session_id=24,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
        audio_results=[track],
        results_message_id=100,
    )
    outcome = Outcome()

    outcome._handle_download_execution_error(
        100,
        session,
        track,
        100,
        1,
        False,
        False,
        None,
        OSError("temporary filesystem failure"),
    )

    assert session.phase == "audio_candidates"
    assert len(outcome.restored) == 1
    assert outcome.restored[0][0][2] == [track]
    assert outcome.restored[0][1]["notice"]
    assert outcome.messages == []


def test_ambiguous_upload_removes_retry_keyboard_when_notice_delivery_fails():
    from music.presentation.telegram.music_download_outcome import (
        MusicDownloadOutcomeMixin,
    )

    class Bot:
        def __init__(self):
            self.deleted = []

        def delete_message(self, chat_id, message_id):
            self.deleted.append((chat_id, message_id))

    class Outcome(MusicDownloadOutcomeMixin):
        def __init__(self):
            self._bot = Bot()
            self._awaiting_clue_ttl_seconds = 180
            self._logger = logging.getLogger("test.music.download.outcome")

        def _is_current(self, _chat_id, _session):
            return True

        def _log_user_upload_result(self, *_args, **_kwargs):
            return None

        def _send_session_message(self, *_args, **_kwargs):
            raise TimeoutError("Telegram notice delivery is ambiguous")

    outcome = Outcome()
    session = MusicSearchSession(
        session_id=25,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )

    outcome._handle_download_execution_error(
        100,
        session,
        {"title": "Track", "artist": "Artist", "source": "YouTube"},
        77,
        1,
        True,
        False,
        1000,
        TimeoutError("Telegram upload confirmation timed out"),
    )

    assert session.phase == "awaiting_clue"
    assert session.awaiting_clue_expires_at is not None
    assert outcome._bot.deleted == [(100, 77)]


def test_no_alternative_download_failure_replaces_stale_result_keyboard(tmp_path):
    track = {
        "title": "Track",
        "artist": "Artist",
        "source": "YouTube",
        "url": "https://youtube.com/watch?v=unavailable",
    }
    session = MusicSearchSession(
        session_id=26,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
        audio_results=[track],
        results_message_id=77,
    )
    worker = _DownloadWorker(
        tmp_path,
        session,
        {(100, 42): session},
        threading.RLock(),
    )
    messages = []
    worker._download_selected_track = lambda *_args, **_kwargs: (None, [])
    worker._send_session_message = lambda *args, **kwargs: (
        messages.append((args, kwargs)) or SimpleNamespace(message_id=78)
    )

    worker._execute_download(
        100,
        session,
        track,
        message_id=77,
        actor_id=42,
    )

    assert session.phase == "awaiting_clue"
    assert messages[0][1]["track_results"] is True


def test_unexpected_download_failure_without_alternatives_replaces_old_keyboard():
    from music.presentation.telegram.music_download_outcome import (
        MusicDownloadOutcomeMixin,
    )

    class Outcome(MusicDownloadOutcomeMixin):
        def __init__(self):
            self.messages = []
            self._awaiting_clue_ttl_seconds = 180
            self._logger = logging.getLogger("test.music.download.outcome")

        def _is_current(self, _chat_id, _session):
            return True

        def _log_user_upload_result(self, *_args, **_kwargs):
            return None

        def _send_session_message(self, *args, **kwargs):
            self.messages.append((args, kwargs))

    session = MusicSearchSession(
        session_id=27,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
        audio_results=[],
        results_message_id=77,
    )
    outcome = Outcome()

    outcome._handle_download_execution_error(
        100,
        session,
        {"title": "Track", "artist": "Artist"},
        77,
        1,
        False,
        False,
        None,
        OSError("filesystem failure"),
    )

    assert session.phase == "awaiting_clue"
    assert outcome.messages[0][1]["track_results"] is True


def test_telegram_message_confirms_upload_before_optional_metadata_access(tmp_path):
    class MessageWithBrokenAudioProperty:
        message_id = 57

        @property
        def audio(self):
            raise RuntimeError("Telegram audio metadata unavailable")

    class BotWithBrokenMetadata(_Bot):
        def send_audio(self, chat_id, *, audio, **_kwargs):
            payload = audio.read() if hasattr(audio, "read") else audio
            self.sent_audio.append((chat_id, payload))
            return MessageWithBrokenAudioProperty()

    session = MusicSearchSession(
        session_id=19,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
        audio_results=[{"title": "Track", "artist": "Artist"}],
        results_message_id=77,
    )
    worker = _DownloadWorker(
        tmp_path,
        session,
        {(100, 42): session},
        threading.RLock(),
    )
    worker._bot = BotWithBrokenMetadata()
    handled = []
    worker._handle_download_execution_error = lambda *args: handled.append(args)

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-19",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track19",
        },
        message_id=77,
        actor_id=42,
    )

    assert worker._bot.sent_audio == [(100, b"audio")]
    assert session.upload_delivery_confirmed is True
    assert session.phase == "completed"
    assert session.audio_results == []
    assert session.results_message_id is None
    assert handled
    assert handled[0][5] is True
    assert handled[0][6] is True


def test_cached_upload_capacity_timeout_does_not_redownload_provider_audio(tmp_path):
    session = MusicSearchSession(
        session_id=23,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
        audio_results=[
            {
                "title": "Track",
                "artist": "Artist",
                "source": "YouTube",
                "url": "https://youtube.com/watch?v=track23",
            }
        ],
        results_message_id=77,
    )
    worker = _DownloadWorker(
        tmp_path,
        session,
        {(100, 42): session},
        threading.RLock(),
    )
    worker._music_service.get_cached_telegram_file_id = lambda *_args: "cached-id"
    worker._acquire_session_slot = lambda *_args, **_kwargs: False
    downloaded = []
    messages = []
    restored = []
    worker._download_selected_track = lambda *_args: (
        downloaded.append(True) or (None, [])
    )
    worker._send_session_message = lambda *args, **kwargs: (
        messages.append((args, kwargs)) or SimpleNamespace(message_id=78)
    )
    worker._send_audio_results = lambda *args, **kwargs: restored.append((args, kwargs))

    worker._execute_download(
        100,
        session,
        session.audio_results[0],
        message_id=77,
        actor_id=42,
    )

    assert downloaded == []
    assert session.phase == "audio_candidates"
    assert messages == []
    assert len(restored) == 1
    assert "одновременных отправок" in restored[0][1]["notice"]


def test_cached_upload_continues_when_chat_action_fails(tmp_path):
    class BotWithFailedChatAction(_Bot):
        def send_chat_action(self, *_args):
            raise RuntimeError("Telegram chat action unavailable")

    session = MusicSearchSession(
        session_id=24,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )
    worker = _DownloadWorker(
        tmp_path,
        session,
        {(100, 42): session},
        threading.RLock(),
    )
    worker._bot = BotWithFailedChatAction()
    worker._music_service.get_cached_telegram_file_id = lambda *_args: "cached-id"
    downloaded = []
    worker._download_selected_track = lambda *_args: (
        downloaded.append(True) or (None, [])
    )

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-24",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track24",
        },
        message_id=None,
        actor_id=42,
    )

    assert worker._bot.sent_audio == [(100, "cached-id")]
    assert downloaded == []
    assert session.phase == "completed"


def test_provider_upload_continues_when_chat_action_fails(tmp_path):
    class BotWithFailedChatAction(_Bot):
        def send_chat_action(self, *_args):
            raise RuntimeError("Telegram chat action unavailable")

    session = MusicSearchSession(
        session_id=25,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="downloading",
    )
    worker = _DownloadWorker(
        tmp_path,
        session,
        {(100, 42): session},
        threading.RLock(),
    )
    worker._bot = BotWithFailedChatAction()

    worker._execute_download(
        100,
        session,
        {
            "title": "Track",
            "artist": "Artist",
            "track_id": "track-25",
            "source": "YouTube",
            "url": "https://youtube.com/watch?v=track25",
        },
        message_id=None,
        actor_id=42,
    )

    assert worker._bot.sent_audio == [(100, b"audio")]
    assert session.phase == "completed"
