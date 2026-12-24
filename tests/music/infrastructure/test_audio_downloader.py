import threading

from music.infrastructure import audio_downloader


def test_download_skips_provider_during_cooldown_without_network(monkeypatch, tmp_path):
    monkeypatch.setattr(
        audio_downloader,
        "provider_is_available",
        lambda provider, operation="search": provider != "SoundCloud",
    )
    downloader = audio_downloader.AudioDownloader(
        threading.BoundedSemaphore(1),
        lambda semaphore, *_args: semaphore.acquire(blocking=False),
        lambda options: options,
    )
    failures = []

    result = downloader.download(
        "https://soundcloud.com/artist/track",
        tmp_path / "track",
        on_failure=failures.append,
    )

    assert result is None
    assert failures == ["provider_cooldown"]
    assert list(tmp_path.iterdir()) == []


def test_youtube_download_retries_once_with_android_when_no_formats(
    monkeypatch, tmp_path, caplog
):
    attempts = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            options["logger"].error(
                "ERROR: [youtube] Requested format is not available. "
                "Use --list-formats for a list of available formats"
            )
            attempts.append(
                list(
                    options.get("extractor_args", {})
                    .get("youtube", {})
                    .get("player_client", [])
                )
            )

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, urls):
            assert urls == ["https://www.youtube.com/watch?v=abcdefghijk"]
            if len(attempts) == 1:
                raise audio_downloader.yt_dlp.utils.DownloadError(
                    "Requested format is not available"
                )
            from pathlib import Path

            Path(self.options["outtmpl"] + ".mp3").write_bytes(b"audio")

    monkeypatch.setattr(audio_downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        audio_downloader,
        "provider_is_available",
        lambda _name, operation="search": True,
    )
    monkeypatch.setattr(
        audio_downloader,
        "record_provider_success",
        lambda _name, operation="search": None,
    )

    def build_options(options):
        options.setdefault("extractor_args", {}).setdefault("youtube", {})[
            "player_client"
        ] = ["ios", "web"]
        return options

    downloader = audio_downloader.AudioDownloader(
        threading.BoundedSemaphore(1),
        lambda semaphore, *_args: semaphore.acquire(blocking=False),
        build_options,
    )

    result = downloader.download(
        "https://www.youtube.com/watch?v=abcdefghijk",
        tmp_path / "track",
    )

    assert result == str(tmp_path / "track")
    assert attempts == [["ios", "web"], ["android"]]
    assert "Requested format is not available" not in caplog.text


def test_youtube_download_rotates_two_client_profiles_on_bot_check(
    monkeypatch, tmp_path
):
    attempts = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            attempts.append(
                tuple(
                    options.get("extractor_args", {})
                    .get("youtube", {})
                    .get("player_client", [])
                )
            )

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _urls):
            if len(attempts) < 3:
                raise audio_downloader.yt_dlp.utils.DownloadError(
                    "Sign in to confirm you're not a bot"
                )
            from pathlib import Path

            Path(self.options["outtmpl"] + ".mp3").write_bytes(b"audio")

    monkeypatch.setattr(audio_downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        audio_downloader,
        "provider_is_available",
        lambda _name, operation="search": True,
    )
    monkeypatch.setattr(
        audio_downloader,
        "record_provider_success",
        lambda _name, operation="search": None,
    )

    def build_options(options):
        from music.infrastructure.provider_runtime import YtDlpOptionsBuilder

        return YtDlpOptionsBuilder(
            proxy=None,
            player_clients=("ios", "web"),
            node_path=None,
            ffmpeg_path=None,
        ).build(options)

    downloader = audio_downloader.AudioDownloader(
        threading.BoundedSemaphore(1),
        lambda semaphore, *_args: semaphore.acquire(blocking=False),
        build_options,
    )

    result = downloader.download(
        "https://www.youtube.com/watch?v=abcdefghijk",
        tmp_path / "track",
    )

    assert result == str(tmp_path / "track")
    assert attempts == [
        ("ios", "web"),
        ("android_vr", "web"),
        ("tv_embedded", "ios"),
    ]


def test_soundcloud_download_uses_persistent_provider_cache(monkeypatch, tmp_path):
    captured = {}
    cache_dir = tmp_path / "soundcloud-cache"

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options
            captured["cachedir"] = options["cachedir"]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _urls):
            from pathlib import Path

            Path(self.options["outtmpl"] + ".mp3").write_bytes(b"audio")

    monkeypatch.setattr(
        audio_downloader,
        "_soundcloud_ytdlp_cache_dir",
        lambda: cache_dir,
    )
    monkeypatch.setattr(audio_downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        audio_downloader,
        "provider_is_available",
        lambda _name, operation="search": True,
    )
    monkeypatch.setattr(
        audio_downloader,
        "record_provider_success",
        lambda _name, operation="search": None,
    )
    downloader = audio_downloader.AudioDownloader(
        threading.BoundedSemaphore(1),
        lambda semaphore, *_args: semaphore.acquire(blocking=False),
        lambda options: options,
    )

    result = downloader.download(
        "https://soundcloud.com/artist/track",
        tmp_path / "track",
    )

    assert result == str(tmp_path / "track")
    assert captured["cachedir"] == cache_dir


def test_repeated_youtube_bot_checks_open_download_circuit(monkeypatch, tmp_path):
    from music.infrastructure.provider_runtime import _provider_circuit_breaker

    breaker = _provider_circuit_breaker("YouTube", "download")
    breaker.record_success()
    provider_attempts = []

    class FakeYoutubeDL:
        def __init__(self, _options):
            provider_attempts.append(True)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, _urls):
            raise audio_downloader.yt_dlp.utils.DownloadError(
                "Sign in to confirm you're not a bot"
            )

    from music.infrastructure.provider_runtime import YtDlpOptionsBuilder

    monkeypatch.setattr(audio_downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    downloader = audio_downloader.AudioDownloader(
        threading.BoundedSemaphore(1),
        lambda semaphore, *_args: semaphore.acquire(blocking=False),
        lambda options: YtDlpOptionsBuilder(
            proxy=None,
            player_clients=("ios", "web"),
            node_path=None,
            ffmpeg_path=None,
        ).build(options),
    )
    try:
        for attempt in range(2):
            assert (
                downloader.download(
                    "https://www.youtube.com/watch?v=abcdefghijk",
                    tmp_path / f"track-{attempt}",
                )
                is None
            )

        assert breaker.state.value == "open"
        attempts_after_open = len(provider_attempts)
        assert (
            downloader.download(
                "https://www.youtube.com/watch?v=abcdefghijk",
                tmp_path / "track-blocked",
            )
            is None
        )
        assert len(provider_attempts) == attempts_after_open
        assert breaker.retry_after_seconds > 0
    finally:
        breaker.record_success()


def test_download_normalizes_url_before_provider_selection_and_request(
    monkeypatch, tmp_path
):
    captured = {}
    provider_checks = []

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def download(self, urls):
            captured["urls"] = urls
            from pathlib import Path

            Path(self.options["outtmpl"] + ".mp3").write_bytes(b"audio")

    monkeypatch.setattr(audio_downloader.yt_dlp, "YoutubeDL", FakeYoutubeDL)
    monkeypatch.setattr(
        audio_downloader,
        "provider_is_available",
        lambda provider, operation="search": provider_checks.append(provider) or True,
    )
    monkeypatch.setattr(
        audio_downloader,
        "record_provider_success",
        lambda _name, operation="search": None,
    )
    downloader = audio_downloader.AudioDownloader(
        threading.BoundedSemaphore(1),
        lambda semaphore, *_args: semaphore.acquire(blocking=False),
        lambda options: options,
    )

    result = downloader.download(
        "  https://www.youtube.com/watch?v=abcdefghijk  ",
        tmp_path / "track",
    )

    assert result == str(tmp_path / "track")
    assert provider_checks == ["YouTube"]
    assert captured["urls"] == ["https://www.youtube.com/watch?v=abcdefghijk"]


def test_download_abandons_half_open_probe_when_capacity_is_unavailable(
    monkeypatch, tmp_path
):
    import time

    from music.infrastructure.provider_runtime import _provider_circuit_breaker

    breaker = _provider_circuit_breaker("YouTube", "download")
    breaker.record_success()
    try:
        breaker.record_failure(cooldown_seconds=0.01)
        breaker.record_failure(cooldown_seconds=0.01)
        with breaker._lock:
            breaker._open_until = time.monotonic() - 1

        monkeypatch.setattr(
            audio_downloader,
            "provider_is_available",
            lambda _provider, operation="search": breaker.is_available(),
        )
        downloader = audio_downloader.AudioDownloader(
            threading.BoundedSemaphore(1),
            lambda *_args: False,
            lambda options: options,
        )

        assert (
            downloader.download(
                "https://www.youtube.com/watch?v=abcdefghijk",
                tmp_path / "track",
            )
            is None
        )
        assert breaker.is_available()
    finally:
        breaker.record_success()
