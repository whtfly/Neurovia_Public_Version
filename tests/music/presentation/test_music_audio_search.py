import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_audio_search import MusicAudioSearchWorkflow
from music.presentation.telegram.session import MusicSearchSession


class FakeMusicService:
    def __init__(self):
        self.received_cancel_event = None

    def search(self, query, cancel_event=None):
        self.received_cancel_event = cancel_event
        return [
            {"title": "Track", "artist": "Artist", "url": "https://example.com/track"}
        ]


def test_audio_search_runs_in_worker_and_publishes_only_for_current_session():
    service = FakeMusicService()
    session = MusicSearchSession(
        session_id=8, cancel_event=threading.Event(), owner_id=42
    )
    published = []
    cleared = []
    session_ids = []

    def start_worker(target, **_kwargs):
        target()
        return True

    workflow = MusicAudioSearchWorkflow(
        music_service=service,
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda chat_id, current, results, **_kwargs: (
            published.append((chat_id, current, results))
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=start_worker,
        set_session_id=session_ids.append,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert session_ids == [8]
    assert service.received_cancel_event is session.cancel_event
    assert len(published) == 1
    assert published[0][0] == 100
    assert published[0][1] is session
    assert published[0][2][0]["title"] == "Track"
    assert cleared == [session]


def test_audio_search_closes_session_when_worker_queue_rejects_request():
    session = MusicSearchSession(
        session_id=9,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    cleared = []
    workflow = MusicAudioSearchWorkflow(
        music_service=FakeMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda *_args, **_kwargs: None,
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda *_args, **_kwargs: False,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert session.phase == "completed"
    assert cleared == [session]


def test_audio_search_error_returns_session_to_clue_input():
    class BrokenMusicService:
        def search(self, *_args, **_kwargs):
            raise TimeoutError("provider unavailable")

    session = MusicSearchSession(
        session_id=10,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    cleared = []
    message_options = []
    workflow = MusicAudioSearchWorkflow(
        music_service=BrokenMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **kwargs: (
            message_options.append(kwargs) or SimpleNamespace(message_id=8)
        ),
        send_audio_results=lambda *_args, **_kwargs: None,
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert session.phase == "awaiting_clue"
    assert session.awaiting_clue_expires_at is not None
    assert message_options[0]["track_results"] is True
    assert cleared == [session]


def test_lyric_fragment_fallback_uses_uncertain_direct_discovery():
    class LyricFallbackService:
        def __init__(self):
            self.discovery_cancel_event = None
            self.lyric_query = False
            self.search_called = False

        def search(self, *_args, **_kwargs):
            self.search_called = True
            raise AssertionError("raw lyric fallback must not use ordinary MusicSearch")

        def search_with_discovery(self, query, cancel_event=None, lyric_query=False):
            self.discovery_cancel_event = cancel_event
            self.lyric_query = lyric_query
            return [
                {
                    "title": "Possibly Related Track",
                    "url": "https://example.com/uncertain",
                    "identity_status": "uncertain",
                    "identity_reason": "direct_lyric_query_fallback",
                }
            ]

    service = LyricFallbackService()
    session = MusicSearchSession(
        session_id=11, cancel_event=threading.Event(), owner_id=42
    )
    published = []
    workflow = MusicAudioSearchWorkflow(
        music_service=service,
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda _chat_id, _session, results, **_kwargs: (
            published.extend(results)
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "remembered lyric fragment", lyric_query=True)

    assert not service.search_called
    assert service.discovery_cancel_event is session.cancel_event
    assert service.lyric_query is True
    assert published[0]["identity_status"] == "uncertain"


def test_late_extended_search_progress_is_ignored_after_no_results():
    class DelayedProgressService:
        def __init__(self):
            self.progress_callback = None

        def search_candidates_with_fallback(
            self,
            candidates,
            query,
            max_results=5,
            cancel_event=None,
            progress_callback=None,
        ):
            self.progress_callback = progress_callback
            return None

    service = DelayedProgressService()
    session = MusicSearchSession(
        session_id=12, cancel_event=threading.Event(), owner_id=42
    )
    messages = []
    workflow = MusicAudioSearchWorkflow(
        music_service=service,
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda _chat_id, current, _results, **kwargs: (
            messages.append(kwargs.get("notice", "no results"))
            or setattr(current, "results_message_id", len(messages))
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(
        100,
        session,
        "lyric fragment",
        song_candidates=[{"artist": "Artist", "title": "Track"}],
    )
    assert session.phase == "awaiting_clue"
    assert len(messages) == 1
    assert messages[0].startswith("Не получилось найти подходящую аудиозапись")

    # Simulate a provider/cascade callback arriving after the worker finalized.
    service.progress_callback()

    assert len(messages) == 1


def test_progress_callback_cannot_publish_after_terminal_no_results_message():
    progress_checked = threading.Event()
    allow_progress_return = threading.Event()
    terminal_sent = threading.Event()
    messages = []

    class RacingProgressService:
        def search_candidates_with_fallback(
            self,
            candidates,
            query,
            max_results=5,
            cancel_event=None,
            progress_callback=None,
        ):
            callback_thread = threading.Thread(
                target=progress_callback,
                name="progress-callback",
                daemon=True,
            )
            callback_thread.start()
            assert progress_checked.wait(timeout=2)
            return None

    session = MusicSearchSession(
        session_id=13,
        cancel_event=threading.Event(),
        owner_id=42,
    )

    def is_current(_chat_id, current):
        if threading.current_thread().name == "progress-callback":
            progress_checked.set()
            assert allow_progress_return.wait(timeout=2)
        return current is session

    def send_message(_chat_id, _session, message, **_kwargs):
        messages.append(message)
        if message.startswith("Не получилось найти подходящую аудиозапись"):
            terminal_sent.set()
        return SimpleNamespace(message_id=len(messages))

    def start_worker(target, **_kwargs):
        threading.Thread(target=target, name="audio-worker", daemon=True).start()
        return True

    workflow = MusicAudioSearchWorkflow(
        music_service=RacingProgressService(),
        is_current=is_current,
        send_session_message=send_message,
        send_audio_results=lambda _chat_id, current, _results, **kwargs: (
            messages.append(kwargs.get("notice", "no results"))
            or setattr(current, "results_message_id", len(messages))
            or terminal_sent.set()
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=start_worker,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(
        100,
        session,
        "lyric fragment",
        song_candidates=[{"artist": "Artist", "title": "Track"}],
    )
    assert progress_checked.wait(timeout=2)
    allow_progress_return.set()
    assert terminal_sent.wait(timeout=2)

    assert messages[-1].startswith("Не получилось найти подходящую аудиозапись")
    assert (
        messages.count(
            (
                "Проверяю дополнительные варианты аудиозаписи. "
                "Это может занять немного больше времени."
            )
        )
        == 1
    )


def test_audio_search_does_not_send_second_error_when_status_cleanup_fails():
    class EmptyMusicService:
        def search(self, *_args, **_kwargs):
            return None

    session = MusicSearchSession(
        session_id=14,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    messages = []

    def send_message(_chat_id, _session, message, **_kwargs):
        messages.append(message)
        return SimpleNamespace(message_id=len(messages))

    def broken_cleanup(_chat_id, _session):
        raise RuntimeError("status cleanup failed")

    workflow = MusicAudioSearchWorkflow(
        music_service=EmptyMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda _chat_id, current, _results, **kwargs: (
            messages.append(kwargs.get("notice", "no results"))
            or setattr(current, "results_message_id", len(messages))
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=broken_cleanup,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "unknown track")

    assert len(messages) == 1
    assert messages[0].startswith("Не получилось найти подходящую аудиозапись")


def test_audio_search_metric_failure_does_not_replace_no_results_response():
    class EmptyMusicService:
        def search(self, *_args, **_kwargs):
            return None

    session = MusicSearchSession(
        session_id=15,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    messages = []

    def broken_metric(*_args, **_kwargs):
        raise RuntimeError("metrics unavailable")

    workflow = MusicAudioSearchWorkflow(
        music_service=EmptyMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda _chat_id, current, _results, **kwargs: (
            messages.append(kwargs.get("notice", "no results"))
            or setattr(current, "results_message_id", len(messages))
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=broken_metric,
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "unknown track")

    assert len(messages) == 1
    assert messages[0].startswith("Не получилось найти подходящую аудиозапись")


def test_filtered_empty_results_return_session_to_clue_input():
    session = MusicSearchSession(
        session_id=16,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    messages = []

    def send_audio_results(_chat_id, current, _results):
        current.audio_results = []
        current.phase = "completed"
        messages.append("Не удалось получить подходящие аудиозаписи")

    workflow = MusicAudioSearchWorkflow(
        music_service=FakeMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=send_audio_results,
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert messages == ["Не удалось получить подходящие аудиозаписи"]
    assert session.phase == "awaiting_clue"
    assert session.awaiting_clue_expires_at is not None


def test_audio_results_send_timeout_does_not_publish_a_second_error_message():
    session = MusicSearchSession(
        session_id=31,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    messages = []
    cleared = []

    def send_results(_chat_id, current, results):
        current.audio_results = list(results)
        current.phase = "audio_candidates"
        messages.append("results")
        raise TimeoutError("Telegram response timed out after send")

    workflow = MusicAudioSearchWorkflow(
        music_service=FakeMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda _chat_id, _session, message, **_kwargs: (
            messages.append(message) or SimpleNamespace(message_id=len(messages))
        ),
        send_audio_results=send_results,
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert messages == ["results"]
    assert session.phase == "audio_candidates"
    assert cleared == [session]


def test_no_results_send_timeout_does_not_publish_a_second_error_message():
    class EmptyMusicService:
        def search(self, *_args, **_kwargs):
            return None

    session = MusicSearchSession(
        session_id=32,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    messages = []
    cleared = []

    def send_message(_chat_id, _session, message, **_kwargs):
        messages.append(message)
        raise TimeoutError("Telegram response timed out after send")

    workflow = MusicAudioSearchWorkflow(
        music_service=EmptyMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda *_args, **_kwargs: None,
        send_audio_results=lambda _chat_id, _session, _results, **kwargs: (
            messages.append(kwargs.get("notice", "no results"))
            or (_ for _ in ()).throw(
                TimeoutError("Telegram response timed out after send")
            )
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "unknown track")

    assert len(messages) == 1
    assert messages[0].startswith("Не получилось найти подходящую аудиозапись")
    assert session.phase == "awaiting_clue"
    assert cleared == [session]


def test_audio_worker_does_not_publish_after_session_phase_is_closed():
    search_started = threading.Event()
    release_search = threading.Event()
    published = []
    messages = []
    workers = []

    class SlowMusicService:
        def search(self, *_args, **_kwargs):
            search_started.set()
            assert release_search.wait(timeout=2)
            return [
                {
                    "title": "Track",
                    "artist": "Artist",
                    "url": "https://example.com/track",
                }
            ]

    session = MusicSearchSession(
        session_id=33,
        cancel_event=threading.Event(),
        owner_id=42,
    )

    def start_worker(target, **_kwargs):
        worker = threading.Thread(target=target, name="audio-worker", daemon=True)
        workers.append(worker)
        worker.start()
        return True

    workflow = MusicAudioSearchWorkflow(
        music_service=SlowMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda _chat_id, _session, message, **_kwargs: (
            messages.append(message) or SimpleNamespace(message_id=len(messages))
        ),
        send_audio_results=lambda *_args, **_kwargs: published.append("results"),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=start_worker,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")
    assert search_started.wait(timeout=2)
    with session.ui_lock:
        session.phase = "completed"
    release_search.set()
    workers[0].join(timeout=2)

    assert not workers[0].is_alive()
    assert published == []
    assert messages == []


def test_progress_message_failure_does_not_abort_audio_provider_search():
    class ProgressFailService:
        def search_candidates_with_fallback(
            self,
            _candidates,
            _query,
            max_results=5,
            cancel_event=None,
            progress_callback=None,
        ):
            progress_callback()
            return [
                {
                    "artist": "Artist",
                    "title": "Track",
                    "url": "https://youtube.com/watch?v=track",
                    "identity_status": "confirmed",
                }
            ]

    session = MusicSearchSession(
        session_id=23,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    published = []

    def send_session_message(_chat_id, _session, message, **_kwargs):
        if message.startswith("Проверяю дополнительные варианты"):
            raise TimeoutError("Telegram progress update is ambiguous")
        return SimpleNamespace(message_id=1)

    workflow = MusicAudioSearchWorkflow(
        music_service=ProgressFailService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=send_session_message,
        send_audio_results=lambda _chat_id, _current, results, **_kwargs: (
            published.extend(results)
        ),
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(
        100,
        session,
        "lyric fragment",
        song_candidates=[{"artist": "Artist", "title": "Track"}],
    )

    assert len(published) == 1
    assert published[0]["title"] == "Track"
    assert session.phase == "audio_candidates"


def test_audio_worker_start_failure_restores_clue_input():
    session = MusicSearchSession(
        session_id=40,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    messages = []
    cleared = []

    def start_worker(_target, **kwargs):
        kwargs["on_start_failure"]()
        return True

    workflow = MusicAudioSearchWorkflow(
        music_service=FakeMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs))
            or SimpleNamespace(message_id=len(messages))
        ),
        send_audio_results=lambda *_args, **_kwargs: None,
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=start_worker,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert session.phase == "awaiting_clue"
    assert session.awaiting_clue_expires_at is not None
    assert messages[0][1]["track_results"] is True
    assert cleared == [session]


def test_anonymous_audio_worker_start_failure_requires_personal_account():
    session = MusicSearchSession(
        session_id=43,
        cancel_event=threading.Event(),
        owner_id=None,
    )
    messages = []

    def start_worker(_target, **kwargs):
        kwargs["on_start_failure"]()
        return True

    workflow = MusicAudioSearchWorkflow(
        music_service=FakeMusicService(),
        is_current=lambda _chat_id, current: current is session,
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs))
            or SimpleNamespace(message_id=len(messages))
        ),
        send_audio_results=lambda *_args, **_kwargs: None,
        clean_provider_query_part=lambda value: str(value),
        is_noisy_lyric_candidate=lambda _candidate: False,
        query_matches_candidate_identity=lambda _query, _candidate: False,
        record_product_metric=lambda *_args, **_kwargs: None,
        clear_search_status=lambda *_args: None,
        start_music_worker=start_worker,
        set_session_id=lambda _value: None,
        awaiting_clue_ttl_seconds=180,
        logger=logging.getLogger("test.music.audio"),
        user_logger=logging.getLogger("test.music.audio.user"),
    )

    workflow.search_audio(100, session, "Track")

    assert session.phase == "completed"
    assert "личного аккаунта" in messages[0][0]
