import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import config
import handlers.media_handlers as media_handlers

import services.groq_usage as groq_usage


class _FakeQuotaManager:
    def reserve_chat(self, *_args):
        return "chat"

    def reserve_whisper(self, *_args):
        return "whisper"

    def finalize_chat(self, *_args):
        return None

    def finalize_whisper(self, *_args):
        return None

    def mark_dispatched(self, *_args, **_kwargs):
        return None

    def mark_rate_limited(self, *_args):
        return None

    def mark_uncertain(self, *_args):
        return None

    def observe_headers(self, *_args, **_kwargs):
        return None


@pytest.fixture(autouse=True)
def use_fake_groq_quota_manager(monkeypatch):
    monkeypatch.setattr(
        groq_usage,
        "get_quota_manager",
        lambda: _FakeQuotaManager(),
    )


_media_shutdown_callbacks = []
_original_register_media_handlers = media_handlers.register_media_handlers


def _tracked_register_media_handlers(*args, **kwargs):
    shutdown = _original_register_media_handlers(*args, **kwargs)
    _media_shutdown_callbacks.append(shutdown)
    return shutdown


media_handlers.register_media_handlers = _tracked_register_media_handlers


@pytest.fixture(autouse=True)
def cleanup_media_workers(monkeypatch):
    monkeypatch.setattr(media_handlers, "_validate_audio_file", lambda _path, **_kwargs: None)
    yield
    while _media_shutdown_callbacks:
        shutdown = _media_shutdown_callbacks.pop()
        assert shutdown(wait_timeout=2.0)


_FAKE_TELEGRAM_BOTS = {}


class FakeBot:
    def __init__(self, download=None, file_size=4):
        self.token = f"fake-token-{id(self)}"
        _FAKE_TELEGRAM_BOTS[self.token] = self
        self.handlers = {}
        self.download = download if download is not None else b"audio"
        self.file_size = file_size
        self.replies = []
        self.sent = []
        self.actions = []

    def message_handler(self, content_types=None, **_kwargs):
        def register(function):
            for content_type in content_types or []:
                self.handlers[content_type] = function
            return function

        return register

    def get_file(self, _file_id, **_kwargs):
        return SimpleNamespace(file_path="remote/file", file_size=self.file_size)

    def download_file(self, _file_path):
        if isinstance(self.download, Exception):
            raise self.download
        return self.download

    def send_chat_action(self, chat_id, action, **_kwargs):
        self.actions.append((chat_id, action))
        return None

    def reply_to(self, message, text, **_kwargs):
        self.replies.append((message.chat.id, text))

    def send_message(self, chat_id, text, **_kwargs):
        self.sent.append((chat_id, text))


class FakeTelegramResponse:
    def __init__(self, bot):
        self.bot = bot
        self.headers = {}

    def raise_for_status(self):
        return None

    def json(self):
        return {
            "ok": True,
            "result": {
                "file_path": "remote/file",
                "file_size": self.bot.file_size,
            },
        }

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def iter_content(self, chunk_size):
        assert chunk_size == 65536
        if isinstance(self.bot.download, BaseException):
            raise self.bot.download
        if self.bot.download:
            yield self.bot.download


@pytest.fixture(autouse=True)
def use_fake_telegram_file_api(monkeypatch):
    def fake_get(url, **_kwargs):
        token = url.split("/bot", 1)[1].split("/", 1)[0]
        bot = _FAKE_TELEGRAM_BOTS[token]
        return FakeTelegramResponse(bot)

    monkeypatch.setattr(media_handlers.requests, "get", fake_get)
    yield
    _FAKE_TELEGRAM_BOTS.clear()


def make_voice_message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(
            id=200, first_name="Test", last_name=None, username="tester"
        ),
        message_id=1,
        date=None,
        caption=None,
        voice=SimpleNamespace(
            duration=5, file_id="same-file", file_unique_id="same-file"
        ),
    )


def register(
    bot,
    request_guard=None,
    cancel_music_search=None,
    cancel_popular_search=None,
    ai_service=None,
    *,
    wait_for_completion=True,
):
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=ai_service or MagicMock(),
        groq_client=MagicMock(),
        request_guard=request_guard,
        cancel_music_search=cancel_music_search,
        cancel_popular_search=cancel_popular_search,
    )
    if wait_for_completion:
        for content_type, handler in tuple(bot.handlers.items()):
            def run_and_wait(message, callback=handler):
                callback(message)
                if not shutdown.wait_for_shutdown(2.0):
                    raise AssertionError(
                        "media handler did not finish within test deadline"
                    )

            bot.handlers[content_type] = run_and_wait
    return shutdown


@pytest.mark.parametrize(
    "wait_timeout",
    [True, -1, float("nan"), float("inf"), "1", 10**1000, 1e100],
)
def test_media_shutdown_rejects_invalid_wait_timeout(wait_timeout):
    shutdown = register(FakeBot())

    with pytest.raises(ValueError, match="finite and non-negative"):
        shutdown(wait_timeout=wait_timeout)


def test_shutdown_cannot_miss_a_worker_submitted_concurrently(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor as RealThreadPoolExecutor

    future_submitted = threading.Event()
    allow_submit_return = threading.Event()
    ai_started = threading.Event()
    release_ai = threading.Event()
    shutdown_finished = threading.Event()
    shutdown_result = []

    class DelayedExecutor:
        def __init__(self, *args, **kwargs):
            self._executor = RealThreadPoolExecutor(*args, **kwargs)

        def submit(self, *args, **kwargs):
            future = self._executor.submit(*args, **kwargs)
            future_submitted.set()
            assert allow_submit_return.wait(timeout=2.0)
            return future

        def shutdown(self, *args, **kwargs):
            return self._executor.shutdown(*args, **kwargs)

    monkeypatch.setattr(media_handlers, "ThreadPoolExecutor", DelayedExecutor)
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"audio")
    monkeypatch.setattr(media_handlers, "audio_transcription", lambda *_args, **_kwargs: "recognized")

    def blocking_ai(*_args, **_kwargs):
        ai_started.set()
        assert release_ai.wait(timeout=2.0)

    monkeypatch.setattr(media_handlers, "process_ai_message", blocking_ai)
    bot = FakeBot()
    shutdown = register(
        bot,
        ai_service=MagicMock(),
        wait_for_completion=False,
    )

    handler_thread = threading.Thread(
        target=bot.handlers["voice"],
        args=(make_voice_message(),),
        daemon=True,
    )
    shutdown_thread = threading.Thread(
        target=lambda: (
            shutdown_result.append(shutdown(wait_timeout=0.05)),
            shutdown_finished.set(),
        ),
        daemon=True,
    )

    try:
        handler_thread.start()
        assert future_submitted.wait(timeout=1.0)
        assert ai_started.wait(timeout=1.0)
        shutdown_thread.start()
        assert not shutdown_finished.wait(timeout=0.05)
        allow_submit_return.set()
        assert shutdown_finished.wait(timeout=1.0)
        assert shutdown_result == [False]
        release_ai.set()
        handler_thread.join(timeout=1.0)
        shutdown_thread.join(timeout=1.0)
        assert not handler_thread.is_alive()
        assert not shutdown_thread.is_alive()
        assert shutdown(wait_timeout=1.0) is True
    finally:
        allow_submit_return.set()
        release_ai.set()
        handler_thread.join(timeout=1.0)
        shutdown_thread.join(timeout=1.0)


def test_shutdown_does_not_wait_for_a_stuck_media_download(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    download_started = threading.Event()
    release_download = threading.Event()

    def blocking_download(
        _bot,
        _file_id,
        *,
        cancel_event=None,
        download_tracker=None,
    ):
        if download_tracker is not None:
            download_tracker(1)
        try:
            download_started.set()
            release_download.wait(timeout=2.0)
            return b"audio"
        finally:
            if download_tracker is not None:
                download_tracker(-1)

    monkeypatch.setattr(media_handlers, "_download_file_bytes", blocking_download)
    bot = FakeBot()
    shutdown = register(
        bot,
        ai_service=MagicMock(),
        wait_for_completion=False,
    )
    bot.handlers["voice"](make_voice_message())

    assert download_started.wait(timeout=1.0)
    assert shutdown(wait_timeout=0.0) is False
    release_download.set()
    assert shutdown(wait_timeout=1.0) is True
    assert list(tmp_path.iterdir()) == []

def test_voice_whisper_hallucination_returns_unrecognized_speech_hint(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    process_ai = MagicMock()
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: "Thanks for watching!",
    )
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)

    register(bot, ai_service=MagicMock())
    bot.handlers["voice"](make_voice_message())

    process_ai.assert_not_called()
    assert bot.replies == [
        (
            100,
            "Не удалось разобрать слова в голосовом "
            "(возможно, слишком громкая музыка или шум). "
            "Напиши строчку текстом или название трека",
        )
    ]
    assert list(tmp_path.iterdir()) == []


def test_voice_uses_whisper_without_shazam_dependency(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    ai_service = MagicMock()
    transcribe = MagicMock(return_value="распознанная речь")
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "audio_transcription", transcribe)
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)

    register(bot, ai_service=ai_service)
    bot.handlers["voice"](make_voice_message())

    transcribe.assert_called_once()
    process_ai.assert_called_once()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("media_type", ["voice", "photo", "sticker", "video"])
def test_media_message_cancels_popular_artist_mode(media_type, monkeypatch):
    bot = FakeBot()
    cancelled = []
    cancel_popular_search = MagicMock(
        side_effect=lambda **kwargs: cancelled.append(kwargs)
    )
    monkeypatch.setattr(
        media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"image"
    )
    monkeypatch.setattr(
        media_handlers, "_describe_image", lambda *_args, **_kwargs: "описание"
    )
    monkeypatch.setattr(media_handlers, "process_ai_message", MagicMock())
    register(bot, cancel_popular_search=cancel_popular_search)

    message = make_voice_message()
    if media_type == "voice":
        message.voice.duration = config.MAX_VOICE_DURATION + 1
    elif media_type == "photo":
        message.photo = [SimpleNamespace(file_id="photo")]
    elif media_type == "sticker":
        message.sticker = SimpleNamespace(
            file_id="sticker",
            thumbnail=None,
            emoji="",
        )
    else:
        message.video = SimpleNamespace(file_id="video")

    bot.handlers[media_type](message)

    assert cancelled == [{"chat_id": 100, "actor_id": 200}]


def test_voice_permission_denied_returns_provider_notice_without_traceback(
    tmp_path,
    monkeypatch,
    caplog,
):
    class FakePermissionDeniedError(Exception):
        pass

    monkeypatch.setattr(
        media_handlers, "PermissionDeniedError", FakePermissionDeniedError
    )
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        MagicMock(side_effect=FakePermissionDeniedError("provider forbidden")),
    )
    register(bot)

    bot.handlers["voice"](make_voice_message())

    assert bot.replies[-1][1] == (
        "Голосовой сервис ИИ временно недоступен со стороны провайдера. "
        "Попробуй написать текстом."
    )
    assert "PROVIDER_FORBIDDEN" in caplog.text
    assert "Traceback" not in caplog.text
    assert list(tmp_path.iterdir()) == []


def test_voice_partial_download_failure_still_removes_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot(download=OSError("network interrupted"))
    bot.token = "test-token"
    def fail_download(*_args, **_kwargs):
        raise OSError("network interrupted")

    monkeypatch.setattr(media_handlers.requests, "get", fail_download)
    register(bot)

    bot.handlers["voice"](make_voice_message())

    assert list(tmp_path.iterdir()) == []
    assert bot.replies
    assert "Не получилось распознать" in bot.replies[-1][1]


def test_voice_uses_distinct_temp_files_for_same_telegram_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    entered = threading.Barrier(2)
    observed_paths = []
    observed_lock = threading.Lock()

    def transcribe(_client, *, file, **_kwargs):
        path = Path(file.name)
        with observed_lock:
            observed_paths.append(path)
        assert path.is_file()
        entered.wait(timeout=2)
        return "Распознанная речь"

    monkeypatch.setattr(media_handlers, "audio_transcription", transcribe)
    monkeypatch.setattr(media_handlers, "process_ai_message", MagicMock())
    bot = FakeBot()
    register(bot)
    handler = bot.handlers["voice"]

    threads = [
        threading.Thread(target=handler, args=(make_voice_message(),)) for _ in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=3)

    assert all(not thread.is_alive() for thread in threads)
    assert len(observed_paths) == 2
    assert observed_paths[0] != observed_paths[1]
    assert list(tmp_path.iterdir()) == []


def test_download_uses_one_deadline_for_file_metadata_and_stream(monkeypatch):
    clock = [0.0]
    observed = {}

    class MetadataResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def json(self):
            clock[0] = 4.0
            return {
                "ok": True,
                "result": {"file_path": "remote/audio", "file_size": 5},
            }

    class StreamResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            assert chunk_size == 65536
            yield b"audio"

    bot = FakeBot()

    def get(url, **kwargs):
        if url.endswith("/getFile"):
            observed["metadata_timeout"] = kwargs["timeout"]
            return MetadataResponse()
        observed["url"] = url
        observed["download_timeout"] = kwargs["timeout"]
        return StreamResponse()

    monkeypatch.setattr(media_handlers.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(media_handlers.requests, "get", get)

    result = media_handlers._download_file_bytes(bot, "file-id")

    assert result == b"audio"
    assert sum(observed["metadata_timeout"]) <= 11.0
    assert sum(observed["download_timeout"]) <= 8.0
    assert observed["url"].endswith("/file/bot" + bot.token + "/remote/audio")

def test_download_checks_deadline_after_stream_reaches_eof(monkeypatch):
    clock = [0.0]
    bot = FakeBot()

    class MetadataResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "ok": True,
                "result": {"file_path": "remote/audio", "file_size": 5},
            }

    class EmptyLateResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            assert chunk_size == 65536
            clock[0] = media_handlers.MEDIA_DOWNLOAD_TIMEOUT_SECONDS + 0.1
            return iter(())

    monkeypatch.setattr(media_handlers.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        media_handlers.requests,
        "get",
        MagicMock(side_effect=[MetadataResponse(), EmptyLateResponse()]),
    )

    with pytest.raises(TimeoutError, match="deadline"):
        media_handlers._download_file_bytes(bot, "file-id")

def test_download_does_not_start_transfer_after_metadata_exhausts_deadline(
    monkeypatch,
):
    bot = FakeBot()
    clock = [0.0]

    class MetadataResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def raise_for_status(self):
            return None

        def json(self):
            clock[0] = media_handlers.MEDIA_DOWNLOAD_TIMEOUT_SECONDS + 0.1
            return {
                "ok": True,
                "result": {"file_path": "remote/audio", "file_size": 5},
            }

    requests_get = MagicMock(return_value=MetadataResponse())
    monkeypatch.setattr(media_handlers.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(media_handlers.requests, "get", requests_get)

    with pytest.raises(TimeoutError, match="deadline"):
        media_handlers._download_file_bytes(bot, "file-id")

    assert requests_get.call_count == 1

def test_download_fails_closed_without_bounded_telegram_file_url():
    bot = FakeBot(download=b"unbounded fallback")
    bot.token = None

    with pytest.raises(RuntimeError, match="credentials are unavailable"):
        media_handlers._download_file_bytes(bot, "file-id")

def test_download_rejects_advertised_oversized_file_before_transfer():
    bot = FakeBot(
        download=b"ignored", file_size=media_handlers.MAX_MEDIA_DOWNLOAD_BYTES + 1
    )

    with pytest.raises(ValueError, match="Размер медиафайла"):
        media_handlers._download_file_bytes(bot, "file-id")

    assert bot.download == b"ignored"


def test_download_rejects_actual_oversized_payload():
    oversized = b"x" * (media_handlers.MAX_MEDIA_DOWNLOAD_BYTES + 1)
    bot = FakeBot(download=oversized, file_size=1)

    with pytest.raises(ValueError, match="Размер загруженного"):
        media_handlers._download_file_bytes(bot, "file-id")

def test_image_pixel_limit_is_checked_before_groq_call(monkeypatch):
    class FakeImage:
        size = (5001, 5001)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

    monkeypatch.setattr(
        media_handlers.Image, "open", lambda *_args, **_kwargs: FakeImage()
    )
    groq_client = MagicMock()

    with pytest.raises(ValueError, match="разрешение"):
        media_handlers._describe_image(groq_client, b"image", "describe")

    groq_client.chat.completions.create.assert_not_called()


def test_media_guard_is_released_when_handler_fails(monkeypatch):
    class Guard:
        released = []

        def try_acquire(self, *_args, **_kwargs):
            return SimpleNamespace(allowed=True, limit_warning=False)

        def release(self, user_id):
            self.released.append(user_id)

    guard = Guard()
    bot = FakeBot()
    register(bot, request_guard=guard)
    monkeypatch.setattr(
        media_handlers,
        "process_ai_message",
        MagicMock(side_effect=RuntimeError("simulated AI failure")),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(
            id=200, first_name="Test", last_name=None, username="tester"
        ),
        message_id=2,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    assert guard.released == [200]
    assert bot.replies

def test_media_groq_requests_disable_retries_and_use_bounded_timeout():
    groq_client = MagicMock()

    media_handlers._media_groq_client(groq_client)

    groq_client.with_options.assert_called_once_with(
        timeout=media_handlers.MEDIA_AI_TIMEOUT_SECONDS,
        max_retries=0,
    )


def test_voice_transcribes_with_whisper_and_cleans_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    groq_client = MagicMock()
    media_client = MagicMock()
    media_client.audio.transcriptions.create.return_value = "Распознанная речь"
    groq_client.with_options.return_value = media_client
    incoming_events = []
    event_order = []
    register_ai = MagicMock(
        side_effect=lambda *_args, **_kwargs: event_order.append("OUT")
    )
    monkeypatch.setattr(media_handlers, "process_ai_message", register_ai)

    def record_incoming(event, *_args, **_kwargs):
        incoming_events.append(event)
        event_order.append("IN")

    monkeypatch.setattr(media_handlers.user_logger, "info", record_incoming)

    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=groq_client,
    )

    bot.handlers["voice"](make_voice_message())
    assert shutdown.wait_for_shutdown(2.0)

    groq_client.with_options.assert_called_once_with(
        timeout=media_handlers.MEDIA_AI_TIMEOUT_SECONDS,
        max_retries=0,
    )
    media_client.audio.transcriptions.create.assert_called_once()
    assert register_ai.call_args.args[3] == "Распознанная речь"
    assert len(incoming_events) == 1
    assert incoming_events[0] == (
        "IN | chat=100 | user_id=200 | msg=1 | type=voice"
    )
    assert "tester" not in incoming_events[0]
    assert event_order == ["IN", "OUT"]
    assert list(tmp_path.iterdir()) == []


def test_photo_success_sends_vision_description_and_caption_to_ai(monkeypatch):
    import io
    from PIL import Image

    image_buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "white").save(image_buffer, format="PNG")
    bot = FakeBot(download=image_buffer.getvalue())

    groq_client = MagicMock()
    media_client = MagicMock()
    media_client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Белый квадрат"))]
    )
    groq_client.with_options.return_value = media_client
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)

    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=groq_client,
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(
            id=200, first_name="Test", last_name=None, username="tester"
        ),
        message_id=3,
        date=None,
        caption="Что на изображении?",
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)
    assert shutdown.wait_for_shutdown(2.0)

    prompt = process_ai.call_args.args[3]
    assert "Белый квадрат" in prompt
    assert "Что на изображении?" in prompt
    groq_client.with_options.assert_called_once_with(
        timeout=media_handlers.MEDIA_AI_TIMEOUT_SECONDS,
        max_retries=0,
    )


def test_voice_rejects_transcription_over_request_guard_limit(tmp_path, monkeypatch):
    from security.request_guard import RequestGuard

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    groq_client = MagicMock()
    media_client = MagicMock()
    media_client.audio.transcriptions.create.return_value = (
        "очень длинный распознанный текст"
    )
    groq_client.with_options.return_value = media_client
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    incoming_events = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "info",
        lambda event, *_args, **_kwargs: incoming_events.append(event),
    )

    guard = RequestGuard(min_interval_seconds=0, max_text_length=10)
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=groq_client,
        request_guard=guard,
    )

    bot.handlers["voice"](make_voice_message())
    assert shutdown.wait_for_shutdown(2.0)

    process_ai.assert_not_called()
    assert any("слишком длинный" in reply.lower() for _, reply in bot.replies)
    assert len(incoming_events) == 1
    assert incoming_events[0] == (
        "IN | chat=100 | user_id=200 | msg=1 | type=voice"
    )
    assert list(tmp_path.iterdir()) == []


def test_anonymous_video_sender_cannot_cancel_other_group_users_music_search():
    bot = FakeBot()
    cancel_music_search = MagicMock()
    register(bot, cancel_music_search=cancel_music_search)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=None,
        message_id=10,
        date=None,
        text=None,
    )

    bot.handlers["video"](message)

    cancel_music_search.assert_not_called()
    assert bot.replies


def test_media_music_search_transfers_existing_request_guard_lease(monkeypatch):
    from security.request_guard import RequestGuard

    guard = RequestGuard(
        requests_per_minute=2,
        min_interval_seconds=60,
        max_concurrent_per_user=1,
    )
    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: b"image-bytes",
    )
    monkeypatch.setattr(
        media_handlers,
        "_describe_image",
        lambda *_args, **_kwargs: "Описание изображения",
    )

    reservation_state = {}

    def start_music_search(chat_id, query, *, actor_id=None, guard_checked=False):
        reservation_state.update(
            chat_id=chat_id,
            query=query,
            actor_id=actor_id,
            guard_checked=guard_checked,
            in_flight=guard._users[actor_id].in_flight,
            requests=sum(
                len(items) for items in guard._users[actor_id].requests.values()
            ),
        )
        # Leave the reservation active to model ownership by the music worker.

    def process_ai(
        _bot,
        _ai_service,
        chat_id,
        user_text,
        *,
        on_music_search=None,
        **_kwargs,
    ):
        assert user_text.startswith("[Фото:")
        on_music_search(
            chat_id,
            "найденная песня",
            actor_id=200,
        )

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        on_music_search=start_music_search,
        request_guard=guard,
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=-100123),
        from_user=SimpleNamespace(
            id=200,
            first_name="Test",
            last_name=None,
            username="tester",
        ),
        message_id=90,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)
    assert shutdown.wait_for_shutdown(2.0)

    assert reservation_state == {
        "chat_id": -100123,
        "query": "найденная песня",
        "actor_id": 200,
        "guard_checked": True,
        "in_flight": 1,
        "requests": 1,
    }
    # The outer media handler must not release a slot owned by the worker.
    assert guard._users[200].in_flight == 1

    guard.release(200)
    assert guard._users[200].in_flight == 0


def test_anonymous_media_music_search_keeps_session_anonymous_and_guard_chat_scoped(
    monkeypatch,
):
    from security.request_guard import RequestGuard

    chat_id = -100123
    guard_id = abs(chat_id)
    guard = RequestGuard(
        requests_per_minute=2,
        min_interval_seconds=60,
        max_concurrent_per_user=1,
    )
    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: b"image-bytes",
    )
    monkeypatch.setattr(
        media_handlers,
        "_describe_image",
        lambda *_args, **_kwargs: "Описание изображения",
    )

    received = {}

    def start_music_search(
        received_chat_id,
        query,
        *,
        actor_id=None,
        guard_checked=False,
    ):
        received.update(
            chat_id=received_chat_id,
            query=query,
            actor_id=actor_id,
            guard_checked=guard_checked,
        )

    def process_ai(
        _bot,
        _ai_service,
        chat,
        _user_text,
        *,
        on_music_search=None,
        **_kwargs,
    ):
        on_music_search(chat, "анонимная песня", actor_id=None)

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
        on_music_search=start_music_search,
        request_guard=guard,
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id),
        from_user=None,
        message_id=91,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)
    assert shutdown.wait_for_shutdown(2.0)

    assert received == {
        "chat_id": chat_id,
        "query": "анонимная песня",
        "actor_id": None,
        "guard_checked": True,
    }
    assert guard._users[guard_id].in_flight == 1
    assert sum(len(items) for items in guard._users[guard_id].requests.values()) == 1

    guard.release(guard_id)
    assert guard._users[guard_id].in_flight == 0


def test_photo_rate_limit_rejects_before_download_or_vision(monkeypatch):
    from security.request_guard import RequestGuard

    bot = FakeBot()
    downloads = []
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: downloads.append("download") or b"image",
    )
    monkeypatch.setattr(
        media_handlers, "_describe_image", lambda *_args, **_kwargs: "описание"
    )
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    guard = RequestGuard(
        request_limits={"photo": 1},
        min_interval_seconds=0,
    )
    register(bot, request_guard=guard)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=22,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)
    bot.handlers["photo"](message)

    assert downloads == ["download"]
    assert process_ai.call_count == 1
    assert "фотографий" in bot.sent[-1][1].lower()
    assert "через" in bot.sent[-1][1].lower()


def test_sticker_uses_its_own_six_per_minute_bucket(monkeypatch):
    from security.request_guard import RequestGuard

    bot = FakeBot()
    downloads = []
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: downloads.append("download") or b"image",
    )
    monkeypatch.setattr(
        media_handlers, "_describe_image", lambda *_args, **_kwargs: "эмоция"
    )
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    guard = RequestGuard(
        request_limits={"sticker": 6},
        min_interval_seconds=0,
    )
    register(bot, request_guard=guard)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=23,
        date=None,
        caption=None,
        sticker=SimpleNamespace(
            file_id="sticker",
            thumbnail=None,
            emoji="",
        ),
    )

    for _ in range(7):
        bot.handlers["sticker"](message)

    assert downloads == ["download"] * 6
    assert process_ai.call_count == 6
    assert bot.sent
    assert "стикеров" in bot.sent[-1][1]


@pytest.mark.parametrize(
    ("transcription_result", "transcription_error"),
    [
        ("", None),
        (None, None),
        (None, RuntimeError("Whisper unavailable")),
    ],
)
def test_voice_logs_one_in_event_when_transcription_is_empty_or_fails(
    tmp_path,
    monkeypatch,
    transcription_result,
    transcription_error,
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    incoming_events = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "info",
        lambda event, *_args, **_kwargs: incoming_events.append(event),
    )

    def transcribe(*_args, **_kwargs):
        if transcription_error is not None:
            raise transcription_error
        return transcription_result

    monkeypatch.setattr(media_handlers, "audio_transcription", transcribe)
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
    )

    bot.handlers["voice"](make_voice_message())
    assert shutdown.wait_for_shutdown(2.0)

    assert len(incoming_events) == 1
    assert incoming_events[0] == (
        "IN | chat=100 | user_id=200 | msg=1 | type=voice"
    )
    assert list(tmp_path.iterdir()) == []


def test_rejected_voice_request_is_omitted_from_ingress_log(monkeypatch):
    bot = FakeBot()
    incoming_events = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "info",
        lambda event, *_args, **_kwargs: incoming_events.append(event),
    )

    class RejectingGuard:
        max_text_length = 100

        def try_acquire(self, *_args, **_kwargs):
            return SimpleNamespace(allowed=False, reason="busy")

    register(bot, request_guard=RejectingGuard())
    bot.handlers["voice"](make_voice_message())

    assert incoming_events == []


def test_parallel_voice_transcriptions_keep_text_and_user_ids_isolated(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    barrier = threading.Barrier(2)
    bot = FakeBot()
    incoming_events = []
    event_lock = threading.Lock()

    def download(_bot, file_id, **_kwargs):
        return file_id.encode("utf-8")

    def transcribe(_client, *, file, **_kwargs):
        barrier.wait(timeout=3)
        return file.read().decode("utf-8")

    monkeypatch.setattr(media_handlers, "_download_file_bytes", download)
    monkeypatch.setattr(media_handlers, "audio_transcription", transcribe)

    def record_incoming(event, *_args, **_kwargs):
        with event_lock:
            incoming_events.append(event)

    monkeypatch.setattr(media_handlers.user_logger, "info", record_incoming)
    monkeypatch.setattr(media_handlers, "process_ai_message", MagicMock())

    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
    )
    messages = []
    for user_id in (200, 201):
        message = make_voice_message()
        message.from_user.id = user_id
        message.message_id = user_id
        message.voice.file_id = f"recognized-{user_id}"
        messages.append(message)

    threads = [
        threading.Thread(target=bot.handlers["voice"], args=(message,))
        for message in messages
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert shutdown.wait_for_shutdown(2.0)
    assert len(incoming_events) == 2
    assert any("user_id=200" in event for event in incoming_events)
    assert any("user_id=201" in event for event in incoming_events)
    assert all("recognized-" not in event for event in incoming_events)
    assert list(tmp_path.iterdir()) == []


def test_voice_whisper_quota_failure_uses_feature_specific_notice_and_user_error_log(
    tmp_path,
    monkeypatch,
):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    user_errors = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "error",
        lambda event, *args: user_errors.append(event % args if args else event),
    )
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GroqQuotaExceeded("whisper-large-v3", "requests_per_minute", 30)
        ),
    )
    register(bot)

    bot.handlers["voice"](make_voice_message())

    assert bot.sent[-1][1].startswith("Распознавание голосовых временно ограничено.")
    assert "requests_per_minute" not in bot.sent[-1][1]
    assert user_errors == [
        "ERROR | chat=100 | user_id=200 | reason=whisper_quota_exceeded"
    ]
    assert list(tmp_path.iterdir()) == []


def test_voice_processing_failure_records_neutral_user_error(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    user_errors = []
    monkeypatch.setattr(
        media_handlers.user_logger,
        "error",
        lambda event, *args: user_errors.append(event % args if args else event),
    )
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        MagicMock(side_effect=RuntimeError("private transcription detail")),
    )
    register(bot)

    bot.handlers["voice"](make_voice_message())

    assert bot.replies[-1][1] == "Не получилось распознать голосовое сообщение."
    assert "private transcription detail" not in bot.replies[-1][1]
    assert user_errors == [
        "ERROR | chat=100 | user_id=200 | reason=voice_processing_failed"
    ]
    assert list(tmp_path.iterdir()) == []


def test_photo_keeps_one_typing_status_through_vision_and_ai(monkeypatch):
    bot = FakeBot()
    lifecycle = {"started": False, "stopped": False}
    typing_status = object()

    class TrackingStatus:
        def __init__(self, _bot, _chat_id):
            pass

        def __enter__(self):
            lifecycle["started"] = True
            return typing_status

        def __exit__(self, *_args):
            lifecycle["stopped"] = True

    monkeypatch.setattr(media_handlers, "TypingStatus", TrackingStatus)
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"image")
    monkeypatch.setattr(media_handlers, "_describe_image", lambda *_args: "описание")

    def process_ai(*_args, **kwargs):
        assert lifecycle == {"started": True, "stopped": False}
        assert kwargs["typing_status"] is typing_status

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
    )
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=10,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)
    assert shutdown.wait_for_shutdown(2.0)

    assert lifecycle == {"started": True, "stopped": True}
    assert bot.actions == []


def test_voice_keeps_one_typing_status_through_transcription_and_ai(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    lifecycle = {"started": False, "stopped": False}
    typing_status = object()

    class TrackingStatus:
        def __init__(self, _bot, _chat_id):
            pass

        def __enter__(self):
            lifecycle["started"] = True
            return typing_status

        def __exit__(self, *_args):
            lifecycle["stopped"] = True

    monkeypatch.setattr(media_handlers, "TypingStatus", TrackingStatus)
    monkeypatch.setattr(media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"voice")
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: "распознанная речь",
    )

    def process_ai(*_args, **kwargs):
        assert lifecycle == {"started": True, "stopped": False}
        assert kwargs["typing_status"] is typing_status

    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    shutdown = media_handlers.register_media_handlers(
        bot=bot,
        ai_service=MagicMock(),
        groq_client=MagicMock(),
    )

    bot.handlers["voice"](make_voice_message())
    assert shutdown.wait_for_shutdown(2.0)

    assert lifecycle == {"started": True, "stopped": True}
    assert bot.actions == []


def test_daily_whisper_quota_disables_voice_only(tmp_path, monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "audio_transcription",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GroqQuotaExceeded("whisper-large-v3", "audio_seconds_per_day", 3600)
        ),
    )
    register(bot)

    message = make_voice_message()
    message.chat.id = 101
    bot.handlers["voice"](message)

    notice = bot.sent[-1][1]
    assert "дневная квота исчерпана" in notice
    assert "Текстовые сообщения и фотографии по-прежнему работают" in notice
    assert list(tmp_path.iterdir()) == []


def test_daily_vision_quota_rejects_photo_without_falling_back_to_chat(monkeypatch):
    from storage.sqlite_groq_quota import GroqQuotaExceeded

    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: b"image",
    )
    monkeypatch.setattr(
        media_handlers,
        "_describe_image",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            GroqQuotaExceeded("vision-model", "tokens_per_day", 3600)
        ),
    )
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    register(bot)

    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=11,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )
    bot.handlers["photo"](message)

    process_ai.assert_not_called()
    assert "Обработка фотографий временно недоступна" in bot.sent[-1][1]
    assert "текстовые сообщения и голосовые сообщения" in bot.sent[-1][1].lower()


def test_photo_request_is_counted_once_across_media_and_ai_handlers(monkeypatch):
    from security.request_guard import RequestGuard

    bot = FakeBot()
    monkeypatch.setattr(
        media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"image"
    )
    monkeypatch.setattr(
        media_handlers, "_describe_image", lambda *_args, **_kwargs: "описание"
    )
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    guard = RequestGuard(
        request_limits={"photo": 3},
        warning_thresholds={"photo": 3},
        min_interval_seconds=0,
    )
    register(bot, request_guard=guard)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=200, first_name="Test", username="tester"),
        message_id=24,
        date=None,
        caption=None,
        photo=[SimpleNamespace(file_id="photo")],
    )

    bot.handlers["photo"](message)

    assert len(guard._users[200].requests["photo"]) == 1
    assert process_ai.call_count == 1
    assert process_ai.call_args.kwargs["guard_checked"] is True
    assert process_ai.call_args.kwargs["guard_decision"].allowed is True


def test_voice_reply_to_text_passes_reply_context_without_redownloading_reply(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(config, "TEMP_DIR", tmp_path)
    bot = FakeBot()
    process_ai = MagicMock()
    monkeypatch.setattr(media_handlers, "process_ai_message", process_ai)
    monkeypatch.setattr(
        media_handlers, "_download_file_bytes", lambda *_args, **_kwargs: b"voice"
    )
    monkeypatch.setattr(
        media_handlers, "audio_transcription", lambda *_args, **_kwargs: "Что за песня?"
    )
    message = make_voice_message()
    message.reply_to_message = SimpleNamespace(
        text="A long lyric fragment from the song",
        caption=None,
    )
    register(bot)

    bot.handlers["voice"](message)

    assert (
        process_ai.call_args.kwargs["routing_context"]
        == "A long lyric fragment from the song"
    )
    assert list(tmp_path.iterdir()) == []


def test_media_global_capacity_rejects_before_expensive_processing(monkeypatch):
    bot = FakeBot()
    downloads = []

    class BlockedSlots:
        def acquire(self, *, blocking=False):
            assert blocking is False
            return False

        release = MagicMock()

    monkeypatch.setattr(
        media_handlers.threading,
        "BoundedSemaphore",
        lambda _capacity: BlockedSlots(),
    )
    monkeypatch.setattr(
        media_handlers,
        "_download_file_bytes",
        lambda *_args, **_kwargs: downloads.append("download") or b"voice",
    )
    register(bot)
    message = make_voice_message()

    bot.handlers["voice"](message)

    assert downloads == []
    assert "слишком много медиа" in bot.replies[-1][1].lower()

