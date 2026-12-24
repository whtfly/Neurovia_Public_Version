import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_lyrics_search import MusicLyricsSearchWorkflow
from music.presentation.telegram.session import MusicSearchSession


def test_lyrics_to_audio_fallback_runs_inside_single_worker():
    queued = []
    audio_calls = []

    class LyricsService:
        def search(self, *_args, **_kwargs):
            return {"candidates": []}

    def start_worker(target, **_kwargs):
        queued.append(True)
        target()
        return True

    def search_audio(*args, **kwargs):
        audio_calls.append((args, kwargs))

    workflow = MusicLyricsSearchWorkflow(
        lyrics_service=LyricsService(),
        is_current=lambda *_args: True,
        search_audio=search_audio,
        send_session_message=lambda *_args, **_kwargs: SimpleNamespace(message_id=10),
        clear_search_status=lambda *_args: None,
        start_music_worker=start_worker,
        set_session_id=lambda _session_id: None,
        detect_music_variant=lambda _query: None,
        format_music_clues_context=lambda _clues: "",
        normalise_track_identity=lambda artist, title: (str(artist), str(title)),
        is_noisy_lyric_candidate=lambda _candidate: False,
        types_module=SimpleNamespace(),
        logger=logging.getLogger("test.music.single-worker"),
    )
    session = MusicSearchSession(
        session_id=1,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["a lyric clue"],
    )

    workflow.run_lyrics_search(7, session, "a lyric clue")

    assert queued == [True]
    assert len(audio_calls) == 1
    assert audio_calls[0][1]["_inline"] is True
