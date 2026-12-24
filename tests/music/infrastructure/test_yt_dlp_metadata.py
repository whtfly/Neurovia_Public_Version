import threading
from concurrent.futures import Future
from types import SimpleNamespace

import music.infrastructure.providers.yt_dlp_metadata as module
from music.infrastructure.providers.yt_dlp_metadata import YtDlpMetadataMixin


class MetadataHarness(YtDlpMetadataMixin):
    def __init__(self, dependencies):
        self.dependencies = dependencies
        self._discovery_provider_executor = None
        self._music_cache = None


def test_flat_metadata_resolution_tolerates_executor_rejection():
    dependencies = SimpleNamespace(
        search_executor=None,
        submit_with_context=lambda *_args, **_kwargs: None,
        extract_candidate_metadata=lambda *_args: {"artist": "Resolved"},
    )
    harness = MetadataHarness(dependencies)
    candidates = [
        {
            "url": "https://youtube.com/watch?v=1",
            "source": "YouTube",
            "is_flat": True,
        }
    ]

    assert harness._resolve_flat_candidate_metadata(candidates) == candidates


def test_flat_metadata_resolution_does_not_extend_deadline_for_submission(
    monkeypatch,
):
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])

    def submit(*_args, **_kwargs):
        clock[0] = 3.0
        future = Future()
        future.set_result({"artist": "Late Artist"})
        return future

    harness = MetadataHarness(
        SimpleNamespace(
            search_executor=None,
            submit_with_context=submit,
            extract_candidate_metadata=lambda *_args: None,
        )
    )
    candidates = [
        {
            "url": "https://youtube.com/watch?v=1",
            "source": "YouTube",
            "is_flat": True,
        }
    ]

    result = harness._resolve_flat_candidate_metadata(candidates)

    assert result == candidates


def test_flat_metadata_resolution_ignores_non_mapping_metadata():
    future = Future()
    future.set_result("not-a-mapping")
    harness = MetadataHarness(
        SimpleNamespace(
            search_executor=None,
            submit_with_context=lambda *_args, **_kwargs: future,
            extract_candidate_metadata=lambda *_args: None,
        )
    )
    candidates = [
        {
            "url": "https://youtube.com/watch?v=1",
            "source": "YouTube",
            "is_flat": True,
        }
    ]

    assert harness._resolve_flat_candidate_metadata(candidates) == candidates


def test_flat_metadata_resolution_does_not_erase_existing_values_with_none():
    future = Future()
    future.set_result(
        {"artist": None, "duration": None, "is_flat": True, "channel": "Channel"}
    )
    harness = MetadataHarness(
        SimpleNamespace(
            search_executor=None,
            submit_with_context=lambda *_args, **_kwargs: future,
            extract_candidate_metadata=lambda *_args: None,
        )
    )
    candidates = [
        {
            "url": "https://youtube.com/watch?v=1",
            "source": "YouTube",
            "artist": "Parsed Artist",
            "duration": 180,
            "is_flat": True,
        }
    ]

    result = harness._resolve_flat_candidate_metadata(candidates)

    assert result[0]["artist"] == "Parsed Artist"
    assert result[0]["duration"] == 180
    assert result[0]["channel"] == "Channel"


def test_flat_metadata_resolution_skips_high_confidence_identity():
    def unexpected_submit(*_args, **_kwargs):
        raise AssertionError("high-confidence flat candidate needs no metadata lookup")

    harness = MetadataHarness(
        SimpleNamespace(
            search_executor=None,
            submit_with_context=unexpected_submit,
            extract_candidate_metadata=lambda *_args: None,
        )
    )
    candidates = [
        {
            "url": "https://youtube.com/watch?v=1",
            "source": "YouTube",
            "artist": "Artist",
            "match_confidence": 0.9,
            "is_flat": True,
        }
    ]

    assert harness._resolve_flat_candidate_metadata(candidates) == candidates


def test_flat_metadata_resolution_skips_exact_distinctive_title_identity():
    def unexpected_submit(*_args, **_kwargs):
        raise AssertionError("confirmed distinctive title needs no metadata lookup")

    harness = MetadataHarness(
        SimpleNamespace(
            search_executor=None,
            submit_with_context=unexpected_submit,
            extract_candidate_metadata=lambda *_args: None,
        )
    )
    candidates = [
        {
            "url": "https://youtube.com/watch?v=1",
            "source": "YouTube",
            "artist": None,
            "match_confidence": 0.9,
            "identity_reason": "exact_distinctive_title",
            "is_flat": True,
        }
    ]

    assert harness._resolve_flat_candidate_metadata(candidates) == candidates


def test_successful_metadata_extraction_is_not_flat_without_artist(monkeypatch):
    class FakeYDL:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            return {
                "artist": None,
                "uploader": "Uploader Channel",
                "channel": "Uploader Channel",
                "duration": 123,
            }

    monkeypatch.setattr(
        module, "provider_is_available", lambda _source, operation="search": True
    )
    monkeypatch.setattr(
        module, "record_provider_success", lambda _source, operation="search": None
    )
    monkeypatch.setattr(module.yt_dlp, "YoutubeDL", FakeYDL)
    harness = MetadataHarness(
        SimpleNamespace(
            youtube_metadata_semaphore=object(),
            soundcloud_search_semaphore=object(),
            acquire_provider_slot=lambda *_args: True,
            build_ydl_options=lambda options: options,
        )
    )

    result = harness._extract_candidate_metadata(
        {
            "source": "YouTube",
            "url": "https://www.youtube.com/watch?v=metadata-test",
        }
    )

    assert result is not None
    assert result["is_flat"] is False
    assert result["artist_verified"] is False
    assert result["artist"] is None
    assert result["channel"] == "Uploader Channel"


def test_successful_metadata_extraction_marks_explicit_artist_verified(monkeypatch):
    class FakeYDL:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            return {"artist": "Verified Artist", "duration": 123}

    monkeypatch.setattr(
        module, "provider_is_available", lambda _source, **_kwargs: True
    )
    monkeypatch.setattr(
        module, "record_provider_success", lambda _source, **_kwargs: None
    )
    monkeypatch.setattr(module.yt_dlp, "YoutubeDL", FakeYDL)
    harness = MetadataHarness(
        SimpleNamespace(
            youtube_metadata_semaphore=object(),
            soundcloud_search_semaphore=object(),
            acquire_provider_slot=lambda *_args: True,
            build_ydl_options=lambda options: options,
        )
    )

    result = harness._extract_candidate_metadata(
        {
            "source": "YouTube",
            "url": "https://www.youtube.com/watch?v=artist-test",
        }
    )

    assert result is not None
    assert result["is_flat"] is False
    assert result["artist_verified"] is True
    assert result["artist"] == "Verified Artist"


def test_metadata_extraction_discards_result_when_cancelled_in_flight(monkeypatch):
    cancel_event = threading.Event()
    successes = []

    class FakeYDL:
        def __init__(self, _options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def extract_info(self, _url, download=False):
            assert download is False
            cancel_event.set()
            return {"artist": "Must Not Be Used", "duration": 123}

    monkeypatch.setattr(
        module, "provider_is_available", lambda _source, **_kwargs: True
    )
    monkeypatch.setattr(
        module,
        "record_provider_success",
        lambda source, **kwargs: successes.append((source, kwargs)),
    )
    monkeypatch.setattr(module.yt_dlp, "YoutubeDL", FakeYDL)
    harness = MetadataHarness(
        SimpleNamespace(
            youtube_metadata_semaphore=object(),
            soundcloud_search_semaphore=object(),
            acquire_provider_slot=lambda *_args: True,
            build_ydl_options=lambda options: options,
        )
    )

    result = harness._extract_candidate_metadata(
        {
            "source": "YouTube",
            "url": "https://www.youtube.com/watch?v=cancelled-metadata",
        },
        cancel_event,
    )

    assert result is None
    assert successes == []


def test_flat_metadata_resolution_does_not_submit_after_parent_deadline(monkeypatch):
    submitted = []
    monkeypatch.setattr(module.time, "monotonic", lambda: 10.0)
    harness = MetadataHarness(
        SimpleNamespace(
            search_executor=object(),
            submit_with_context=lambda *args, **kwargs: submitted.append(args),
            extract_candidate_metadata=lambda *_args: None,
        )
    )
    candidates = [
        {
            "url": "https://youtube.test/late",
            "is_flat": True,
            "artist": None,
            "match_confidence": 0.1,
        }
    ]

    result = harness._resolve_flat_candidate_metadata(
        candidates,
        deadline=9.0,
    )

    assert result == candidates
    assert submitted == []
