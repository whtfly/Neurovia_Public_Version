import logging
import threading
from pathlib import Path
from types import SimpleNamespace

from music.presentation.telegram.music_download_provider import (
    MusicDownloadProviderMixin,
)
from music.presentation.telegram.session import MusicSearchSession


class RaisingDownloadService:
    @property
    def download(self):
        raise RuntimeError("provider unavailable")


class ProviderHarness(MusicDownloadProviderMixin):
    def __init__(self, temp_dir):
        self._music_service = RaisingDownloadService()
        self._config = SimpleNamespace(TEMP_DIR=temp_dir)
        self._logger = logging.getLogger("test.music.download_provider")

    def _is_current(self, _chat_id, _session):
        return True


def test_provider_download_failure_returns_empty_reasons_without_unbound_state(
    tmp_path,
):
    harness = ProviderHarness(tmp_path)
    session = MusicSearchSession(session_id=1, cancel_event=threading.Event())
    prefixes = []

    file_path, failure_reasons = harness._download_selected_track(
        10,
        session,
        {"url": "https://example.com/track"},
        Path(tmp_path) / "download",
        1,
        prefixes,
    )

    assert file_path is None
    assert failure_reasons == []
    assert len(prefixes) == 1
