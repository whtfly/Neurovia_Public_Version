import logging
from types import SimpleNamespace

from music.presentation.telegram.music_lyrics_input import MusicLyricsInputWorkflow


def _workflow(pending, messages):
    return MusicLyricsInputWorkflow(
        bot=SimpleNamespace(
            send_message=lambda chat_id, text: (
                messages.append((chat_id, text)) or SimpleNamespace(message_id=10)
            )
        ),
        music_pending=pending,
        get_message_actor_id=lambda _message: 42,
        session_key=lambda chat_id, actor_id: (chat_id, actor_id),
        log_lyrics_event=lambda *_args, **_kwargs: None,
        delete_music_screen=lambda *_args, **_kwargs: None,
        create_session=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("invalid input must not create a session")
        ),
        run_explicit_lyrics_search=lambda *_args: None,
        log_incoming=lambda *_args: "",
        user_logger=logging.getLogger("test.music.lyrics.input.user"),
        max_input_chars=500,
    )


def test_invalid_lyrics_input_keeps_one_shot_mode_for_retry():
    pending = {(100, 42): "lyrics"}
    messages = []
    workflow = _workflow(pending, messages)

    workflow.receive(
        SimpleNamespace(
            chat=SimpleNamespace(id=100),
            from_user=SimpleNamespace(id=42),
            text="x" * 501,
        )
    )

    assert pending[(100, 42)] == "lyrics"
    assert messages
    assert "500" in messages[-1][1]


def test_empty_lyrics_input_keeps_one_shot_mode_for_retry():
    pending = {(100, 42): "lyrics"}
    messages = []
    workflow = _workflow(pending, messages)

    workflow.receive(
        SimpleNamespace(
            chat=SimpleNamespace(id=100),
            from_user=SimpleNamespace(id=42),
            text="   ",
        )
    )

    assert pending[(100, 42)] == "lyrics"
    assert messages
    assert "Напиши" in messages[-1][1]
