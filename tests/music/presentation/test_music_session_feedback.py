import threading
from types import SimpleNamespace

from music.presentation.telegram import music_session_feedback
from music.presentation.telegram.music_session_feedback import MusicSessionFeedback
from music.presentation.telegram.session import MusicSearchSession


def test_session_feedback_remembers_rejected_track_identity():
    feedback = MusicSessionFeedback(
        bot=SimpleNamespace(),
        awaiting_clue_ttl_seconds=180,
        normalise_track_identity=lambda artist, title: (
            artist.casefold(),
            title.casefold(),
        ),
    )
    session = MusicSearchSession(
        session_id=1,
        cancel_event=threading.Event(),
        candidates=[
            {
                "id": "track-1",
                "artist": "Example Artist",
                "title": "Example Song",
            }
        ],
    )

    feedback.remember_rejected_candidate(session)

    assert session.rejected_track_ids == {"track-1"}
    assert session.rejected_tracks == {("example artist", "example song")}


def test_session_feedback_opens_bounded_clue_window(monkeypatch):
    clock = [123.0]
    monkeypatch.setattr(music_session_feedback.time, "monotonic", lambda: clock[0])
    bot = SimpleNamespace(send_message=lambda chat_id, text: (chat_id, text))
    feedback = MusicSessionFeedback(
        bot=bot,
        awaiting_clue_ttl_seconds=180,
        normalise_track_identity=lambda artist, title: (artist, title),
    )
    session = MusicSearchSession(
        session_id=2,
        cancel_event=threading.Event(),
    )

    feedback.activate_awaiting_clue(99, session)

    assert session.phase == "awaiting_clue"
    assert session.awaiting_clue_expires_at == 303.0


def test_session_feedback_tracks_prompt_for_cancellation_cleanup():
    sent = []
    feedback = MusicSessionFeedback(
        bot=SimpleNamespace(
            send_message=lambda chat_id, text: (
                sent.append((chat_id, text)) or SimpleNamespace(message_id=55)
            )
        ),
        awaiting_clue_ttl_seconds=180,
        normalise_track_identity=lambda artist, title: (artist, title),
    )
    session = MusicSearchSession(
        session_id=3,
        cancel_event=threading.Event(),
    )

    feedback.activate_awaiting_clue(99, session)

    assert session.ui_message_ids == {55}
    assert len(sent) == 1

    session.cancel_event.set()
    feedback.activate_awaiting_clue(99, session)

    assert len(sent) == 1
