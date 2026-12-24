import threading
import time

import pytest

from music.infrastructure import audio_downloader, provider_runtime


class FakeFFmpegProcess:
    pid = 4242

    def __init__(self, command_path):
        self.command_path = command_path
        self.terminated = threading.Event()
        self.killed = threading.Event()

    def name(self):
        return "ffmpeg.exe"

    def cmdline(self):
        return ["ffmpeg.exe", "-i", "input.webm", str(self.command_path) + ".mp3"]

    def terminate(self):
        self.terminated.set()

    def wait(self, timeout):
        return 0

    def kill(self):
        self.killed.set()


class FakeRootProcess:
    def __init__(self, child):
        self.child = child

    def children(self, recursive=True):
        assert recursive
        return [self.child]


def test_ffmpeg_watchdog_terminates_matching_process_on_cancel(monkeypatch, tmp_path):
    output_path = tmp_path / "dl_1_2_3_abcd1234"
    process = FakeFFmpegProcess(output_path)
    monkeypatch.setattr(
        provider_runtime.psutil,
        "Process",
        lambda _pid: FakeRootProcess(process),
    )
    cancel_event = threading.Event()

    def blocked_download():
        cancel_event.wait(timeout=1)
        return None

    timer = threading.Timer(0.05, cancel_event.set)
    timer.start()
    started_at = time.monotonic()
    try:
        with pytest.raises(provider_runtime.FFmpegWatchdogCancelled):
            provider_runtime.run_ffmpeg_convert_with_cancel(
                blocked_download,
                output_path=output_path,
                cancel_event=cancel_event,
                timeout_seconds=5.0,
                started_at=started_at,
            )
    finally:
        timer.cancel()

    assert process.terminated.is_set()
    assert time.monotonic() - started_at < 1.0


def test_ffmpeg_watchdog_kills_process_when_download_deadline_expires(
    monkeypatch, tmp_path
):
    output_path = tmp_path / "dl_1_2_3_abcd1234"
    process = FakeFFmpegProcess(output_path)
    monkeypatch.setattr(
        provider_runtime.psutil,
        "Process",
        lambda _pid: FakeRootProcess(process),
    )

    with pytest.raises(provider_runtime.FFmpegWatchdogTimeout):
        provider_runtime.run_ffmpeg_convert_with_cancel(
            lambda: None,
            output_path=output_path,
            cancel_event=None,
            timeout_seconds=0.01,
            started_at=time.monotonic() - 1.0,
        )

    assert process.terminated.is_set()


def test_ffmpeg_cancel_releases_audio_download_semaphore(monkeypatch, tmp_path):
    output_path = tmp_path / "dl_1_2_3_abcd1234"
    process = FakeFFmpegProcess(output_path)
    monkeypatch.setattr(
        provider_runtime.psutil,
        "Process",
        lambda _pid: FakeRootProcess(process),
    )
    cancel_event = threading.Event()

    class FakeYoutubeDL:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _urls):
            cancel_event.wait(timeout=1.0)

    monkeypatch.setattr(audio_downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        audio_downloader,
        "provider_is_available",
        lambda _provider, operation="search": True,
    )
    semaphore = threading.BoundedSemaphore(1)
    downloader = audio_downloader.AudioDownloader(
        semaphore,
        lambda slot, *_args: slot.acquire(blocking=False),
        lambda options: options,
    )
    timer = threading.Timer(0.05, cancel_event.set)
    timer.start()
    started_at = time.monotonic()
    try:
        result = downloader.download(
            "https://www.youtube.com/watch?v=abcdefghijk",
            output_path,
            cancel_event=cancel_event,
        )
    finally:
        timer.cancel()

    assert result is None
    assert process.terminated.is_set()
    assert time.monotonic() - started_at < 1.0
    assert semaphore.acquire(blocking=False)
    semaphore.release()


def test_ffmpeg_watchdog_keeps_scanning_for_child_spawned_after_cancel(
    monkeypatch, tmp_path
):
    output_path = tmp_path / "dl_1_2_3_latechild"
    process = FakeFFmpegProcess(output_path)

    class LateChildTree:
        calls = 0

        def children(self, recursive=True):
            assert recursive
            self.calls += 1
            return [process] if self.calls >= 2 else []

    process_tree = LateChildTree()
    monkeypatch.setattr(
        provider_runtime.psutil,
        "Process",
        lambda _pid: process_tree,
    )
    cancel_event = threading.Event()

    def blocked_download():
        cancel_event.set()
        assert process.terminated.wait(timeout=1.0)
        return None

    with pytest.raises(provider_runtime.FFmpegWatchdogCancelled):
        provider_runtime.run_ffmpeg_convert_with_cancel(
            blocked_download,
            output_path=output_path,
            cancel_event=cancel_event,
            timeout_seconds=5.0,
            started_at=time.monotonic(),
        )

    assert process_tree.calls >= 2
    assert process.terminated.is_set()


def test_ffmpeg_watchdog_checks_cancel_after_polling_loop_stops(monkeypatch, tmp_path):
    output_path = tmp_path / "dl_1_2_3_stop_race"
    process = FakeFFmpegProcess(output_path)
    cancel_event = threading.Event()
    watchdog = provider_runtime._FFmpegProcessWatchdog(
        output_path,
        cancel_event=cancel_event,
        timeout_seconds=5.0,
        started_at=time.monotonic(),
    )
    monkeypatch.setattr(watchdog, "_matching_processes", lambda: [process])
    watchdog.start()
    watchdog._stop_event.set()
    watchdog._thread.join(timeout=1.0)
    assert not watchdog._thread.is_alive()

    original_set = watchdog._stop_event.set

    def set_cancel_before_stop():
        cancel_event.set()
        original_set()

    monkeypatch.setattr(watchdog._stop_event, "set", set_cancel_before_stop)

    assert watchdog.stop() == "cancelled"
    assert process.terminated.is_set()
