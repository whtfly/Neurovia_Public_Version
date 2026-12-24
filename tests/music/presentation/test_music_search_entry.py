import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from core.request_context import defer_until_after_handler, flush_deferred_actions, request_context

from music.presentation.telegram.music_search_entry import MusicSearchEntryWorkflow
from security.request_guard import GuardDecision
from music.presentation.telegram.session import MusicSearchSession


def test_direct_track_entry_creates_session_and_dispatches_audio_search():
    session = MusicSearchSession(
        session_id=19,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    created = []
    audio_calls = []
    sent = []

    def create_session(chat_id, clues, *, actor_id):
        created.append((chat_id, clues, actor_id))
        return session

    workflow = MusicSearchEntryWorkflow(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        request_guard=None,
        is_shutdown=lambda: False,
        acquire_music_request=lambda *_args, **_kwargs: (None, True),
        delete_music_screen=lambda *_args, **_kwargs: None,
        cancel_music_search=lambda *_args, **_kwargs: False,
        create_session=create_session,
        set_session_id=lambda _session_id: None,
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=lambda _session: None,
        release_unowned_session_guard=lambda _session: None,
        send_session_message=lambda *args, **kwargs: (
            sent.append((args, kwargs)) or SimpleNamespace(message_id=77)
        ),
        search_audio=lambda *args, **kwargs: audio_calls.append((args, kwargs)),
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=lambda *_args: None,
        clean_music_clue=lambda value: value.strip(),
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
    )

    workflow.execute_music_search(
        100,
        "Track request",
        actor_id=42,
        direct_track={"artist": "Artist", "title": "Track"},
    )

    assert created == [(100, ["Track request"], 42)]
    assert session.owner_id == 42
    assert session.guard_owner is None
    assert session.guard_user_id is None
    assert len(sent) == 1
    assert "🎵" in sent[0][0][2]
    assert "Пока ничего делать не нужно — пришлю подходящие варианты." in sent[0][0][2]
    assert "10–15 секунд" not in sent[0][0][2]
    assert sent[0][1]["track_status"] is True
    assert len(audio_calls) == 1
    assert audio_calls[0][0][0:2] == (100, session)
    assert audio_calls[0][0][2] == "Artist — Track"
    assert audio_calls[0][1]["song_candidates"] == [
        {"artist": "Artist", "title": "Track"}
    ]


def test_context_entry_uses_both_categories_without_legacy_admission():
    from security.admission import AdmissionContext
    from security.request_guard import GuardDecision

    session = MusicSearchSession(
        session_id=29,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    request_guard = Mock()
    request_guard.try_acquire.side_effect = [
        GuardDecision(True, request_id=41, category="music", chat_id=100),
        GuardDecision(True, request_id=42, category="music_search", chat_id=100),
    ]
    context = AdmissionContext(
        SimpleNamespace(
            chat=SimpleNamespace(id=100),
            from_user=SimpleNamespace(id=42),
            sender_chat=None,
        ),
        request_guard=request_guard,
    )
    context._outer_category_counted = True
    legacy_calls = []
    created = []
    workflow = MusicSearchEntryWorkflow(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        request_guard=request_guard,
        is_shutdown=lambda: False,
        acquire_music_request=lambda *args, **kwargs: (
            legacy_calls.append((args, kwargs)) or (None, True)
        ),
        delete_music_screen=lambda *_args, **_kwargs: None,
        cancel_music_search=lambda *_args, **_kwargs: False,
        create_session=lambda *args, **kwargs: (
            created.append((args, kwargs)) or session
        ),
        set_session_id=lambda _session_id: None,
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=lambda _session: None,
        release_unowned_session_guard=lambda _session: None,
        send_session_message=lambda *_args, **_kwargs: SimpleNamespace(message_id=88),
        search_audio=lambda *_args, **_kwargs: None,
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=lambda *_args: None,
        clean_music_clue=lambda value: value.strip(),
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
    )

    workflow.execute_music_search(
        100,
        "a lyric clue",
        actor_id=42,
        admission_context=context,
    )

    assert legacy_calls == []
    assert [
        call.kwargs["category"] for call in request_guard.try_acquire.call_args_list
    ] == ["music", "music_search"]
    assert request_guard.try_acquire.call_args_list[0].kwargs["count_request"] is True
    assert (
        request_guard.try_acquire.call_args_list[0].kwargs["reserve_concurrency"]
        is False
    )
    assert request_guard.release.call_count == 0
    assert not context.concurrency_reserved
    assert len(created) == 1


def test_transferred_guard_is_released_when_music_admission_raises():
    released = []
    request_guard = SimpleNamespace(release=released.append)

    def fail_admission(*_args, **_kwargs):
        raise RuntimeError("Telegram notification failed")

    workflow = MusicSearchEntryWorkflow(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        request_guard=request_guard,
        is_shutdown=lambda: False,
        acquire_music_request=fail_admission,
        delete_music_screen=lambda *_args, **_kwargs: None,
        cancel_music_search=lambda *_args, **_kwargs: False,
        create_session=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("session must not be created")
        ),
        set_session_id=lambda _session_id: None,
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=lambda _session: None,
        release_unowned_session_guard=lambda _session: None,
        send_session_message=lambda *_args, **_kwargs: None,
        search_audio=lambda *_args, **_kwargs: None,
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=lambda *_args: None,
        clean_music_clue=lambda value: value.strip(),
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
    )

    import pytest

    with pytest.raises(RuntimeError, match="Telegram notification failed"):
        workflow.execute_music_search(
            100,
            "Track request",
            actor_id=42,
            guard_checked=True,
        )

    assert released == [42]


def test_missing_status_message_releases_only_unowned_session_guard():
    import pytest

    def run_case(path):
        session = MusicSearchSession(
            session_id=23,
            cancel_event=threading.Event(),
            owner_id=42,
        )
        released = []
        music_service = SimpleNamespace(
            _split_artist_title=(
                (lambda _query: {"artist": "Artist", "title": "Track"})
                if path == "explicit_track"
                else (lambda _query: None)
            )
        )
        workflow = MusicSearchEntryWorkflow(
            bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
            request_guard=None,
            is_shutdown=lambda: False,
            acquire_music_request=lambda *_args, **_kwargs: ("guard", True),
            delete_music_screen=lambda *_args, **_kwargs: None,
            cancel_music_search=lambda *_args, **_kwargs: False,
            create_session=lambda *_args, **_kwargs: session,
            set_session_id=lambda _session_id: None,
            music_service=music_service,
            clean_provider_query_part=lambda value: str(value).strip(),
            clear_session_guard=lambda _session: pytest.fail(
                "unconditional session cleanup must not be used"
            ),
            release_unowned_session_guard=released.append,
            send_session_message=lambda *_args, **_kwargs: None,
            search_audio=lambda *_args, **_kwargs: pytest.fail("search must not start"),
            extract_artist_search_query=(
                (lambda _query: "Artist") if path == "artist" else (lambda _query: None)
            ),
            run_lyrics_search=lambda *_args: pytest.fail(
                "lyrics search must not start"
            ),
            clean_music_clue=lambda value: value.strip(),
            is_music_feedback_only=lambda _query: False,
            logger=logging.getLogger("test.music.entry"),
        )

        workflow.execute_music_search(
            100,
            "Artist - Track" if path == "explicit_track" else "Track request",
            actor_id=42,
            direct_track=(
                {"artist": "Artist", "title": "Track"}
                if path == "direct_track"
                else None
            ),
        )
        assert released == [session]

    for path in ("direct_track", "explicit_track", "artist", "lyrics"):
        run_case(path)


def test_music_category_rejection_notice_is_deferred_until_handler_finishes():
    sent = []
    bot = SimpleNamespace(
        send_message=lambda chat_id, text, **_kwargs: sent.append((chat_id, text))
    )
    context = SimpleNamespace(
        guard_decision=GuardDecision(
            False,
            reason="music_limit",
            limit_count=10,
            limit_value=9,
        ),
        category="music",
        release=Mock(),
    )
    workflow = MusicSearchEntryWorkflow(
        bot=bot,
        request_guard=Mock(),
        is_shutdown=lambda: False,
        acquire_music_request=Mock(),
        delete_music_screen=Mock(),
        cancel_music_search=Mock(),
        create_session=Mock(),
        set_session_id=Mock(),
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=Mock(),
        release_unowned_session_guard=Mock(),
        send_session_message=Mock(),
        search_audio=Mock(),
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=Mock(),
        clean_music_clue=lambda value: value.strip(),
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
        defer_until_after_handler=defer_until_after_handler,
    )

    update = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=42),
        text="Artist Song",
    )
    with request_context(update):
        workflow.execute_music_search(
            100,
            "Artist Song",
            actor_id=42,
            admission_context=context,
        )
        assert sent == []
        bot.send_message(100, "Основной ответ")
        flush_deferred_actions()

    assert sent[0] == (100, "Основной ответ")
    assert "10 из 9 музыкальных действий" in sent[1][1]


def test_music_search_sublimit_warning_and_rejection_are_deferred_in_order():
    sent = []
    bot = SimpleNamespace(
        send_message=lambda chat_id, text, **_kwargs: sent.append((chat_id, text))
    )
    primary = GuardDecision(
        True,
        request_id=41,
        category="music",
        limit_warning=True,
        limit_count=5,
        limit_value=9,
    )
    search = GuardDecision(
        False,
        reason="music_search_limit",
        limit_count=4,
        limit_value=3,
    )

    def flush_warning(_request_guard):
        defer_until_after_handler(
            lambda: bot.send_message(100, "Предупреждение: 5 из 9 музыкальных действий"),
            preserve_on_rejection=True,
        )

    context = SimpleNamespace(
        guard_decision=primary,
        category="music",
        acquire_additional_category=Mock(return_value=search),
        flush_deferred_warning=flush_warning,
        release=Mock(),
    )
    workflow = MusicSearchEntryWorkflow(
        bot=bot,
        request_guard=Mock(),
        is_shutdown=lambda: False,
        acquire_music_request=Mock(),
        delete_music_screen=Mock(),
        cancel_music_search=Mock(),
        create_session=Mock(),
        set_session_id=Mock(),
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=Mock(),
        release_unowned_session_guard=Mock(),
        send_session_message=Mock(),
        search_audio=Mock(),
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=Mock(),
        clean_music_clue=lambda value: value.strip(),
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
        defer_until_after_handler=defer_until_after_handler,
    )

    update = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=42),
        text="Artist Song",
    )
    with request_context(update):
        workflow.execute_music_search(
            100,
            "Artist Song",
            actor_id=42,
            admission_context=context,
        )
        assert sent == []
        bot.send_message(100, "Основной ответ")
        flush_deferred_actions()

    assert sent[0] == (100, "Основной ответ")
    assert "5 из 9" in sent[1][1]
    assert "4 из 3 поисков музыки" in sent[2][1]





def test_transferred_admission_slot_is_released_after_music_session_creation():
    from security.admission import AdmissionContext

    session = MusicSearchSession(
        session_id=91,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    request_guard = Mock()
    request_guard.reclassify_request.return_value = GuardDecision(
        True, request_id=41, category="music", chat_id=100
    )
    request_guard.try_acquire.return_value = GuardDecision(
        True, request_id=42, category="music_search", chat_id=100
    )
    update = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=42),
        sender_chat=None,
    )
    context = AdmissionContext(update, request_guard=request_guard)
    context.guard_decision = GuardDecision(
        True, request_id=41, category="text", chat_id=100
    )
    context.category = "text"
    context.concurrency_reserved = True
    assert context.handoff_to_background()

    workflow = MusicSearchEntryWorkflow(
        bot=SimpleNamespace(send_message=lambda *_args, **_kwargs: None),
        request_guard=request_guard,
        is_shutdown=lambda: False,
        acquire_music_request=Mock(),
        delete_music_screen=Mock(),
        cancel_music_search=Mock(return_value=False),
        create_session=Mock(return_value=session),
        set_session_id=Mock(),
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=Mock(),
        release_unowned_session_guard=Mock(),
        send_session_message=Mock(return_value=SimpleNamespace(message_id=77)),
        search_audio=Mock(),
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=Mock(),
        clean_music_clue=lambda value: value.strip(),
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
    )

    workflow.execute_music_search(
        100,
        "a lyric clue",
        actor_id=42,
        admission_context=context,
    )

    request_guard.release.assert_called_once_with(42)
    assert not context.concurrency_reserved
    assert not context.transferred_to_background


def test_transferred_admission_slot_is_released_on_early_music_search_rejection():
    from security.admission import AdmissionContext

    request_guard = Mock()
    update = SimpleNamespace(
        chat=SimpleNamespace(id=100),
        from_user=SimpleNamespace(id=42),
        sender_chat=None,
    )
    context = AdmissionContext(update, request_guard=request_guard)
    context.concurrency_reserved = True
    context.request_guard = request_guard
    assert context.handoff_to_background()

    workflow = MusicSearchEntryWorkflow(
        bot=SimpleNamespace(send_message=Mock()),
        request_guard=request_guard,
        is_shutdown=lambda: False,
        acquire_music_request=Mock(),
        delete_music_screen=Mock(),
        cancel_music_search=Mock(),
        create_session=Mock(),
        set_session_id=Mock(),
        music_service=SimpleNamespace(),
        clean_provider_query_part=lambda value: str(value).strip(),
        clear_session_guard=Mock(),
        release_unowned_session_guard=Mock(),
        send_session_message=Mock(),
        search_audio=Mock(),
        extract_artist_search_query=lambda _query: None,
        run_lyrics_search=Mock(),
        clean_music_clue=lambda _value: "",
        is_music_feedback_only=lambda _query: False,
        logger=logging.getLogger("test.music.entry"),
    )

    workflow.execute_music_search(
        100,
        "not a usable clue",
        actor_id=42,
        admission_context=context,
    )

    request_guard.release.assert_called_once_with(42)
    assert not context.concurrency_reserved
    assert not context.transferred_to_background
