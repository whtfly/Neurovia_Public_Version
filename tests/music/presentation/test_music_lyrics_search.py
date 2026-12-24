import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_lyrics_search import MusicLyricsSearchWorkflow
from music.presentation.telegram.session import MusicSearchSession


class FakeLyricsService:
    def __init__(self, result):
        self.result = result
        self.cancel_event = None

    def search(self, query, *, context=None, cancel_event=None):
        self.cancel_event = cancel_event
        return self.result


def test_lyrics_search_hands_verified_candidates_to_audio_search():
    service = FakeLyricsService(
        {
            "candidates": [
                {
                    "artist": "Artist",
                    "title": "Track",
                    "url": "https://example.com/track",
                }
            ],
        }
    )
    session = MusicSearchSession(
        session_id=12,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["remembered lyric line"],
    )
    audio_calls = []
    worker_names = []
    session_ids = []
    status_updates = []

    def start_worker(target, *, name, **_kwargs):
        worker_names.append(name)
        target()
        return True

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=service,
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=lambda *_args, **kwargs: (
            status_updates.append(kwargs) or SimpleNamespace(message_id=5)
        ),
        clear_search_status=lambda *_args: None,
        start_music_worker=start_worker,
        set_session_id=session_ids.append,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda clues: " | ".join(clues),
        normalise_track_identity=lambda artist, title: (
            str(artist).casefold(),
            str(title).casefold(),
        ),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric line")

    assert session_ids == [12]
    assert worker_names == ["music-lyrics-search-100-12"]
    assert service.cancel_event is session.cancel_event
    assert session.phase == "audio_search"
    assert session.candidates[0]["title"] == "Track"
    assert status_updates[0]["track_status"] is True
    assert len(audio_calls) == 1
    assert audio_calls[0][1]["song_candidates"] == session.candidates


def test_lyrics_search_closes_session_when_worker_queue_rejects_request():
    session = MusicSearchSession(
        session_id=13,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    cleared = []
    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService({"candidates": []}),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *_args, **_kwargs: None,
        send_session_message=lambda *_args, **_kwargs: None,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda *_args, **_kwargs: False,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "some lyric")

    assert session.phase == "completed"
    assert cleared == [session]


def test_lrclib_fallback_requires_lyrics_before_accepting_identity():
    class LyricsFallbackService(FakeLyricsService):
        def __init__(self):
            super().__init__({"candidates": []})
            self.require_lyrics = None

        def find_lyrics_record(
            self, _query, *, cancel_event=None, require_lyrics=True, genius_result=None
        ):
            self.require_lyrics = require_lyrics
            return {
                "id": "lrclib-1",
                "artistName": "Artist",
                "trackName": "Track",
                "source_url": "https://lrclib.net/api/get/lrclib-1",
            }

    service = LyricsFallbackService()
    session = MusicSearchSession(
        session_id=14,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["a remembered lyric fragment"],
    )
    audio_calls = []

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=service,
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=lambda *_args, **_kwargs: SimpleNamespace(message_id=7),
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (
            str(artist).casefold(),
            str(title).casefold(),
        ),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "a remembered lyric fragment")

    assert service.require_lyrics is True
    assert audio_calls
    assert audio_calls[0][1]["song_candidates"][0]["source"] == "lrclib"


def test_unverified_lyric_fallback_is_marked_as_lyric_query():
    session = MusicSearchSession(
        session_id=15,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["unverified lyric fragment"],
    )
    audio_calls = []
    status_updates = []
    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService({"candidates": []}),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=lambda *_args, **kwargs: (
            status_updates.append(kwargs) or SimpleNamespace(message_id=8)
        ),
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "unverified lyric fragment")

    assert len(audio_calls) == 1
    assert audio_calls[0][1]["lyric_query"] is True
    assert status_updates[0]["track_status"] is True


def test_audio_dispatch_failure_does_not_start_a_second_fallback_search():
    session = MusicSearchSession(
        session_id=21,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["remembered lyric line"],
    )
    audio_calls = []
    cleared = []

    def broken_audio_dispatch(*args, **kwargs):
        audio_calls.append((args, kwargs))
        raise TimeoutError("dispatch result is ambiguous")

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService(
            {
                "candidates": [
                    {
                        "artist": "Artist",
                        "title": "Track",
                        "url": "https://example.com/track",
                    }
                ]
            }
        ),
        is_current=lambda _chat_id, current: current is session,
        search_audio=broken_audio_dispatch,
        send_session_message=lambda *_args, **_kwargs: SimpleNamespace(message_id=9),
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (
            str(artist).casefold(),
            str(title).casefold(),
        ),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric line")

    assert len(audio_calls) == 1
    assert session.phase == "completed"
    assert cleared == [session]


def test_ambiguous_progress_delivery_does_not_dispatch_second_search():
    session = MusicSearchSession(
        session_id=22,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["remembered lyric line"],
    )
    audio_calls = []
    cleared = []

    def ambiguous_send(*_args, **_kwargs):
        raise TimeoutError("Telegram delivery is ambiguous")

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService({"candidates": []}),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=ambiguous_send,
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric line")

    assert audio_calls == []
    assert session.phase == "completed"
    assert cleared == [session]


def test_lyrics_worker_start_failure_restores_clue_input():
    session = MusicSearchSession(
        session_id=41,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["remembered lyric"],
    )
    messages = []
    cleared = []

    def start_worker(_target, **kwargs):
        kwargs["on_start_failure"]()
        return True

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService({"candidates": []}),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *_args, **_kwargs: None,
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs))
            or SimpleNamespace(message_id=len(messages))
        ),
        clear_search_status=lambda _chat_id, current: cleared.append(current),
        start_music_worker=start_worker,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric")

    assert session.phase == "awaiting_clue"
    assert session.awaiting_clue_expires_at is not None
    assert messages[0][1]["track_results"] is True
    assert cleared == [session]


def test_anonymous_lyrics_candidates_do_not_show_unusable_selection_buttons():
    session = MusicSearchSession(
        session_id=42,
        cancel_event=threading.Event(),
        owner_id=None,
        clues=["remembered lyric"],
    )
    messages = []
    audio_calls = []
    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService(
            {
                "candidates": [
                    {"artist": "Artist One", "title": "Track One"},
                    {"artist": "Artist Two", "title": "Track Two"},
                ]
            }
        ),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs)) or SimpleNamespace(message_id=42)
        ),
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric")

    assert session.phase == "completed"
    assert audio_calls == []
    assert messages[0][1]["track_results"] is True
    assert "личного аккаунта" in messages[0][0]
    assert "reply_markup" not in messages[0][1]


def test_anonymous_lyrics_worker_start_failure_requires_personal_account():
    session = MusicSearchSession(
        session_id=44,
        cancel_event=threading.Event(),
        owner_id=None,
        clues=["remembered lyric"],
    )
    messages = []

    def start_worker(_target, **kwargs):
        kwargs["on_start_failure"]()
        return True

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService({"candidates": []}),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *_args, **_kwargs: None,
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs))
            or SimpleNamespace(message_id=len(messages))
        ),
        clear_search_status=lambda *_args: None,
        start_music_worker=start_worker,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric")

    assert session.phase == "completed"
    assert "личного аккаунта" in messages[0][0]


def test_anonymous_single_lyrics_candidate_skips_unusable_audio_search():
    session = MusicSearchSession(
        session_id=45,
        cancel_event=threading.Event(),
        owner_id=None,
        clues=["remembered lyric"],
    )
    messages = []
    audio_calls = []
    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService(
            {
                "candidates": [
                    {"artist": "Artist", "title": "Track"},
                ]
            }
        ),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs)) or SimpleNamespace(message_id=45)
        ),
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "remembered lyric")

    assert session.phase == "completed"
    assert audio_calls == []
    assert "личного аккаунта" in messages[0][0]


def test_anonymous_empty_lyrics_candidates_skip_direct_audio_fallback():
    session = MusicSearchSession(
        session_id=46,
        cancel_event=threading.Event(),
        owner_id=None,
        clues=["unverified lyric fragment"],
    )
    messages = []
    audio_calls = []
    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=FakeLyricsService({"candidates": []}),
        is_current=lambda _chat_id, current: current is session,
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        send_session_message=lambda _chat_id, _session, message, **kwargs: (
            messages.append((message, kwargs)) or SimpleNamespace(message_id=46)
        ),
        clear_search_status=lambda *_args: None,
        start_music_worker=lambda target, **_kwargs: target() or True,
        set_session_id=lambda _value: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=object(),
        logger=logging.getLogger("test.music.lyrics"),
    )

    workflow.run_lyrics_search(100, session, "unverified lyric fragment")

    assert session.phase == "completed"
    assert audio_calls == []
    assert "личного аккаунта" in messages[0][0]
