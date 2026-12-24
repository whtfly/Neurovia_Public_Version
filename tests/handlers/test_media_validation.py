from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

import config
import handlers.media_handlers as media_handlers


def test_audio_validation_skips_ffprobe_when_not_configured(tmp_path, monkeypatch):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(config, "FFPROBE_PATH", None)
    popen = MagicMock(side_effect=AssertionError("ffprobe must not be launched"))
    monkeypatch.setattr(media_handlers.subprocess, "Popen", popen)

    media_handlers._validate_audio_file(audio)

    popen.assert_not_called()


def test_audio_validation_terminates_ffprobe_on_shutdown(tmp_path, monkeypatch):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    monkeypatch.setattr(config, "FFPROBE_PATH", "ffprobe")
    cancelled = threading.Event()

    class FakeProcess:
        returncode = None

        def __init__(self):
            self.communicate_calls = 0
            self.killed = False

        def communicate(self, timeout=None):
            self.communicate_calls += 1
            if self.communicate_calls == 1:
                cancelled.set()
                raise media_handlers.subprocess.TimeoutExpired("ffprobe", timeout)
            return "", ""

        def kill(self):
            self.killed = True

    process = FakeProcess()
    monkeypatch.setattr(media_handlers.subprocess, "Popen", lambda *_a, **_k: process)

    with pytest.raises(RuntimeError, match="cancelled"):
        media_handlers._validate_audio_file(audio, cancel_event=cancelled)

    assert process.killed is True
    assert process.communicate_calls == 2
