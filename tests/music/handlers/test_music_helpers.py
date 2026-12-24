from music.presentation.telegram import music_handlers
from music.presentation.telegram import music_helpers


def test_music_handler_uses_canonical_music_match_marker():
    assert music_handlers._music_match_marker is music_helpers._music_match_marker


def test_music_match_marker_uses_explicit_identity_status():
    assert music_helpers._music_match_marker({"identity_status": "confirmed"}) == "✓"
    assert music_helpers._music_match_marker({"identity_status": "uncertain"}) == "≈"
    assert music_helpers._music_match_marker({"identity_status": "alternative"}) == "?"


def test_youtube_detection_accepts_provider_and_canonical_urls():
    assert music_helpers._is_youtube_audio_result({"source": "YouTube"})
    assert music_helpers._is_youtube_audio_result({"url": "https://youtu.be/example"})
    assert not music_helpers._is_youtube_audio_result(
        {"source": "SoundCloud", "url": "https://soundcloud.com/example"}
    )


def test_raw_query_fallback_requires_resolved_track_identity():
    candidate = {"artist": "The Example", "title": "Known Song"}

    assert music_helpers._query_matches_candidate_identity(
        "найди песню The Example Known Song", candidate
    )
    assert not music_helpers._query_matches_candidate_identity(
        "найди какую-нибудь музыку", candidate
    )



def test_completed_audio_markup_has_lyrics_and_reject_actions():
    import threading

    from telebot import types

    from music.presentation.telegram.session import MusicSearchSession

    session = MusicSearchSession(
        session_id=123,
        cancel_event=threading.Event(),
        owner_id=456,
        phase="completed",
    )
    session.candidates = [{"id": "track-id", "artist": "Artist", "title": "Track"}]

    markup = music_helpers._build_music_reject_markup(session, types)

    assert [button.text for row in markup.keyboard for button in row] == [
        "Не та песня?",
        "Текст песни",
    ]
    assert markup.keyboard[0][0].callback_data == "music:reject:123:456"
    assert markup.keyboard[0][1].callback_data == "music:audio:lyrics:123:456"
