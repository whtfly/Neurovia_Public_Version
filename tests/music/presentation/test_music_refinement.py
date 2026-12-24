import logging
import threading
from types import SimpleNamespace

from music.presentation.telegram.music_refinement import MusicRefinementWorkflow
from music.presentation.telegram.session import MusicSearchSession


def test_ordinary_message_does_not_interrupt_active_music_search():
    session = MusicSearchSession(
        session_id=21,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="lyrics_search",
        clues=["remembered lyric"],
    )
    workflow = MusicRefinementWorkflow(
        bot=object(),
        current_session=lambda *_args, **_kwargs: session,
        should_ignore_long_audio_refinement=lambda *_args: False,
        detect_session_music_variant=lambda *_args: None,
        acquire_music_request=lambda *_args, **_kwargs: (42, True),
        create_session=lambda *_args, **_kwargs: session,
        build_music_variant_query=lambda *_args: "",
        clear_session_guard=lambda _session: None,
        search_audio=lambda *_args, **_kwargs: None,
        is_explicit_music_rejection=lambda _text: False,
        is_music_feedback_only=lambda _text: False,
        remember_rejected_candidate=lambda _session: None,
        activate_awaiting_clue=lambda *_args, **_kwargs: None,
        cancel_music_search=lambda *_args, **_kwargs: False,
        extract_artist_search_query=lambda _text: None,
        set_session_id=lambda _session_id: None,
        system_reply_buttons=set(),
        looks_like_non_music_request=lambda _text: False,
        is_artist_hint=lambda _text: False,
        is_music_status_question=lambda _text: False,
        is_short_music_clue=lambda _text: False,
        is_music_refinement=lambda _text: False,
        clean_music_clue=lambda text: text,
        release_unowned_session_guard=lambda _session: None,
        run_explicit_lyrics_search=lambda *_args: None,
        run_lyrics_search=lambda *_args: None,
        logger=logging.getLogger("test.music.refinement"),
    )

    assert (
        workflow.handle_music_refinement(100, "ordinary conversation", actor_id=42)
        is False
    )


def test_refinement_status_message_is_owned_by_new_session():
    previous = MusicSearchSession(
        session_id=22,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="audio_candidates",
        clues=["previous clue"],
    )
    updated = MusicSearchSession(
        session_id=23,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["Artist"],
    )
    bot = SimpleNamespace(
        send_message=lambda *_args, **_kwargs: SimpleNamespace(message_id=77)
    )
    workflow = MusicRefinementWorkflow(
        bot=bot,
        current_session=lambda *_args, **_kwargs: previous,
        should_ignore_long_audio_refinement=lambda *_args: False,
        detect_session_music_variant=lambda *_args: None,
        acquire_music_request=lambda *_args, **_kwargs: (42, True),
        create_session=lambda *_args, **_kwargs: updated,
        build_music_variant_query=lambda *_args: "",
        clear_session_guard=lambda _session: None,
        search_audio=lambda *_args, **_kwargs: None,
        is_explicit_music_rejection=lambda _text: False,
        is_music_feedback_only=lambda _text: False,
        remember_rejected_candidate=lambda _session: None,
        activate_awaiting_clue=lambda *_args, **_kwargs: None,
        cancel_music_search=lambda *_args, **_kwargs: False,
        extract_artist_search_query=lambda _text: "Artist",
        set_session_id=lambda _session_id: None,
        system_reply_buttons=set(),
        looks_like_non_music_request=lambda _text: False,
        is_artist_hint=lambda _text: False,
        is_music_status_question=lambda _text: False,
        is_short_music_clue=lambda _text: False,
        is_music_refinement=lambda _text: False,
        clean_music_clue=lambda text: text,
        release_unowned_session_guard=lambda _session: None,
        run_explicit_lyrics_search=lambda *_args: None,
        run_lyrics_search=lambda *_args: None,
        logger=logging.getLogger("test.music.refinement"),
    )

    assert workflow.handle_music_refinement(
        100,
        "какие песни Artist знаешь",
        actor_id=42,
    )
    assert updated.ui_message_ids == {77}


def test_version_refinement_preserves_rejected_track_identities():
    previous = MusicSearchSession(
        session_id=30,
        cancel_event=threading.Event(),
        owner_id=42,
        phase="completed",
        clues=["remembered lyric"],
        candidates=[{"id": "genius-30", "artist": "Artist", "title": "Track"}],
    )
    previous.rejected_track_ids = {"lrclib-30"}
    previous.rejected_tracks = {("artist", "rejected title")}
    updated = MusicSearchSession(
        session_id=31,
        cancel_event=threading.Event(),
        owner_id=42,
        clues=["remembered lyric"],
    )
    bot = SimpleNamespace(
        send_message=lambda *_args, **_kwargs: SimpleNamespace(message_id=901)
    )
    searches = []
    workflow = MusicRefinementWorkflow(
        bot=bot,
        current_session=lambda *_args, **_kwargs: previous,
        should_ignore_long_audio_refinement=lambda *_args: False,
        detect_session_music_variant=lambda *_args: "slowed",
        acquire_music_request=lambda *_args, **_kwargs: (42, True),
        create_session=lambda *_args, **_kwargs: updated,
        build_music_variant_query=lambda *_args: "Artist Track slowed",
        clear_session_guard=lambda _session: None,
        search_audio=lambda *args, **kwargs: searches.append((args, kwargs)),
        is_explicit_music_rejection=lambda _text: False,
        is_music_feedback_only=lambda _text: False,
        remember_rejected_candidate=lambda _session: None,
        activate_awaiting_clue=lambda *_args, **_kwargs: None,
        cancel_music_search=lambda *_args, **_kwargs: False,
        extract_artist_search_query=lambda _text: None,
        set_session_id=lambda _session_id: None,
        system_reply_buttons=set(),
        looks_like_non_music_request=lambda _text: False,
        is_artist_hint=lambda _text: False,
        is_music_status_question=lambda _text: False,
        is_short_music_clue=lambda _text: False,
        is_music_refinement=lambda _text: False,
        clean_music_clue=lambda text: text,
        release_unowned_session_guard=lambda _session: None,
        run_explicit_lyrics_search=lambda *_args: None,
        run_lyrics_search=lambda *_args: None,
        logger=logging.getLogger("test.music.refinement"),
    )

    assert workflow.handle_music_refinement(
        100,
        "сделай slowed",
        actor_id=42,
    )

    assert updated.rejected_track_ids == {"lrclib-30"}
    assert updated.rejected_tracks == {("artist", "rejected title")}
    assert len(searches) == 1
