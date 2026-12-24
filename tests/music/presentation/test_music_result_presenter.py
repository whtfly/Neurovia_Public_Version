import logging
import threading
from types import SimpleNamespace

from telebot import types

from music.presentation.telegram.music_result_presenter import MusicResultPresenter
from music.presentation.telegram.session import MusicSearchSession


class FakeBot:
    def __init__(self):
        self.sent = []
        self.deleted = []
        self.edited = []
        self.edit_error = None
        self.delete_error = None

    def send_message(self, chat_id, text, **kwargs):
        message = SimpleNamespace(message_id=len(self.sent) + 100)
        self.sent.append((chat_id, text, kwargs))
        return message

    def edit_message_text(self, text, *, chat_id, message_id, **kwargs):
        if self.edit_error is not None:
            raise self.edit_error
        self.edited.append((chat_id, message_id, text, kwargs))
        return SimpleNamespace(message_id=message_id)

    def delete_message(self, chat_id, message_id):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append((chat_id, message_id))


def make_presenter(*, current=True):
    bot = FakeBot()
    metrics = []
    presenter = MusicResultPresenter(
        bot=bot,
        is_current=lambda _chat_id, _session: current,
        filter_unavailable_audio_results=lambda _session, results: list(results),
        music_match_marker=lambda _track: "✓",
        record_product_metric=lambda *args, **kwargs: metrics.append((args, kwargs)),
        types_module=types,
        logger=logging.getLogger("test.music.presenter"),
        user_logger=logging.getLogger("test.music.presenter.user"),
    )
    session = MusicSearchSession(
        session_id=7,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    return presenter, bot, session, metrics


def test_send_session_message_tracks_message_ownership():
    presenter, bot, session, _metrics = make_presenter()

    message = presenter.send_session_message(
        100, session, "Searching", track_status=True
    )

    assert message.message_id == 100
    assert session.status_message_id == 100
    assert session.ui_message_ids == {100}
    assert bot.sent[0][1] == "Searching"


def test_send_audio_results_promotes_status_message_to_result_keyboard():
    presenter, bot, session, metrics = make_presenter()
    status = presenter.send_session_message(
        100, session, "Searching", track_status=True
    )

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "duration": 125, "source": "YouTube"}],
    )

    assert session.phase == "audio_candidates"
    assert session.audio_results[0]["title"] == "Track"
    assert session.results_message_id == status.message_id == 100
    assert session.status_message_id is None
    assert session.ui_message_ids == {100}
    assert len(bot.sent) == 1
    assert bot.edited[-1][1] == 100
    keyboard = bot.edited[-1][3]["reply_markup"]
    assert isinstance(keyboard, types.InlineKeyboardMarkup)
    assert len(keyboard.keyboard) == 1
    assert keyboard.keyboard[0][0].callback_data == "ytdl:7:1:0"
    assert all(
        button.text != "Текст песни"
        for row in keyboard.keyboard
        for button in row
    )
    assert len(metrics) == 1
    assert metrics[0][0][0] == "music_search"


def test_stale_session_does_not_publish_result_messages():
    presenter, bot, session, metrics = make_presenter(current=False)

    assert presenter.send_session_message(100, session, "stale") is None
    presenter.send_audio_results(100, session, [])

    assert bot.sent == []
    assert metrics == []


def test_result_presenter_truncates_title_and_artist_independently():
    presenter, bot, session, _metrics = make_presenter()

    presenter.send_audio_results(
        100,
        session,
        [
            {
                "title": "A Very Long Song Title That Must Be Cut",
                "artist": "An Extremely Long Performer Name",
                "duration": 125,
                "source": "YouTube",
            }
        ],
    )

    label = bot.sent[0][2]["reply_markup"].keyboard[0][0].text
    assert "A Very Long Song Tit..." in label
    assert "An Extremely..." in label


def test_result_presenter_formats_invalid_duration_as_unknown():
    presenter, bot, session, _metrics = make_presenter()

    presenter.send_audio_results(
        100,
        session,
        [
            {
                "title": "Track",
                "artist": "Artist",
                "duration": float("inf"),
                "source": "YouTube",
            }
        ],
    )

    assert session.phase == "audio_candidates"
    keyboard = bot.sent[0][2]["reply_markup"]
    assert "?" in keyboard.keyboard[0][0].text


def test_metric_failure_does_not_fail_after_audio_results_are_published():
    bot = FakeBot()
    presenter = MusicResultPresenter(
        bot=bot,
        is_current=lambda _chat_id, _session: True,
        filter_unavailable_audio_results=lambda _session, results: list(results),
        music_match_marker=lambda _track: "✓",
        record_product_metric=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("metrics unavailable")
        ),
        types_module=types,
        logger=logging.getLogger("test.music.presenter"),
        user_logger=logging.getLogger("test.music.presenter.user"),
    )
    session = MusicSearchSession(
        session_id=8,
        cancel_event=threading.Event(),
        owner_id=42,
    )

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "url": "https://example.test/track"}],
    )

    assert len(bot.sent) == 1
    assert session.results_message_id == 100
    assert session.search_metric_recorded is True


def test_empty_results_after_filter_are_reported_as_no_results():
    bot = FakeBot()
    metrics = []
    presenter = MusicResultPresenter(
        bot=bot,
        is_current=lambda _chat_id, _session: True,
        filter_unavailable_audio_results=lambda _session, _results: [],
        music_match_marker=lambda _track: "✓",
        record_product_metric=lambda *args, **kwargs: metrics.append((args, kwargs)),
        types_module=types,
        logger=logging.getLogger("test.music.presenter"),
        user_logger=logging.getLogger("test.music.presenter.user"),
    )
    session = MusicSearchSession(
        session_id=9,
        cancel_event=threading.Event(),
        owner_id=42,
    )

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "source": "YouTube"}],
    )

    assert session.audio_results == []
    assert session.phase == "completed"
    assert "Не удалось получить подходящие аудиозаписи" in bot.sent[0][1]
    assert "Нашёл варианты" not in bot.sent[0][1]
    assert metrics[0][1]["is_error"] is True


def test_empty_results_with_unavailable_provider_keep_new_search_action():
    bot = FakeBot()
    metrics = []
    presenter = MusicResultPresenter(
        bot=bot,
        is_current=lambda _chat_id, _session: True,
        filter_unavailable_audio_results=lambda _session, _results: [],
        music_match_marker=lambda _track: "✓",
        record_product_metric=lambda *args, **kwargs: metrics.append((args, kwargs)),
        types_module=types,
        logger=logging.getLogger("test.music.presenter"),
        user_logger=logging.getLogger("test.music.presenter.user"),
    )
    session = MusicSearchSession(
        session_id=10,
        cancel_event=threading.Event(),
        owner_id=42,
    )
    session.unavailable_sources.add("YouTube")

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "source": "YouTube"}],
    )

    assert session.phase == "audio_candidates"
    assert "доступных источников" in bot.sent[0][1]
    keyboard = bot.sent[0][2]["reply_markup"]
    assert keyboard.keyboard[0][0].callback_data == "music:restart:10:42"
    assert metrics[0][1]["is_error"] is True


def test_empty_result_omits_empty_keyboard_and_logs_no_results(caplog):
    bot = FakeBot()
    metrics = []
    presenter = MusicResultPresenter(
        bot=bot,
        is_current=lambda _chat_id, _session: True,
        filter_unavailable_audio_results=lambda _session, _results: [],
        music_match_marker=lambda _track: "✓",
        record_product_metric=lambda *args, **kwargs: metrics.append((args, kwargs)),
        types_module=types,
        logger=logging.getLogger("test.music.presenter"),
        user_logger=logging.getLogger("test.music.presenter.user"),
    )
    session = MusicSearchSession(
        session_id=11,
        cancel_event=threading.Event(),
        owner_id=42,
    )

    with caplog.at_level(logging.INFO, logger="test.music.presenter.user"):
        presenter.send_audio_results(
            100,
            session,
            [{"title": "Track", "artist": "Artist"}],
        )

    assert bot.sent[0][2]["reply_markup"] is None
    assert "Не удалось получить подходящие аудиозаписи" in caplog.text
    assert "Нашёл варианты аудиозаписи" not in caplog.text
    assert metrics[0][1]["is_error"] is True


def test_already_deleted_previous_results_message_is_logged_without_traceback(caplog):
    presenter, bot, session, _metrics = make_presenter()
    status = presenter.send_session_message(
        100, session, "Searching", track_status=True
    )
    session.results_message_id = 99
    session.ui_message_ids.add(99)
    bot.delete_error = RuntimeError("Bad Request: message to delete not found")

    with caplog.at_level(logging.DEBUG, logger="test.music.presenter"):
        presenter.send_audio_results(100, session, [])

    assert "[MUSIC][UI][PREVIOUS_RESULTS_ALREADY_GONE]" in caplog.text
    assert "Traceback" not in caplog.text
    assert session.results_message_id == status.message_id
    assert session.status_message_id is None
    assert bot.sent[0][1] == "Searching"
    assert bot.edited[-1][1] == status.message_id


def test_send_session_message_edits_existing_status_instead_of_sending_again():
    presenter, bot, session, _metrics = make_presenter()
    session.status_message_id = 77
    session.ui_message_ids.add(77)

    message = presenter.send_session_message(
        100, session, "Checking more variants", track_status=True
    )

    assert message.message_id == 77
    assert bot.sent == []
    assert bot.edited[0][1:3] == (77, "Checking more variants")
    assert session.status_message_id == 77
    assert session.ui_message_ids == {77}


def test_send_session_message_replaces_old_status_when_edit_is_unavailable():
    presenter, bot, session, _metrics = make_presenter()
    session.status_message_id = 77
    session.ui_message_ids.add(77)
    bot.edit_error = RuntimeError("message can't be edited")

    message = presenter.send_session_message(
        100, session, "Checking more variants", track_status=True
    )

    assert message.message_id == 100
    assert len(bot.sent) == 1
    assert bot.deleted == [(100, 77)]
    assert session.status_message_id == 100
    assert session.ui_message_ids == {100}


def test_send_session_message_does_not_duplicate_unchanged_status():
    presenter, bot, session, _metrics = make_presenter()
    session.status_message_id = 77
    session.ui_message_ids.add(77)
    bot.edit_error = RuntimeError("Bad Request: message is not modified")

    message = presenter.send_session_message(
        100, session, "Searching", track_status=True
    )

    assert message.message_id == 77
    assert bot.sent == []
    assert bot.deleted == []
    assert session.status_message_id == 77


def test_empty_result_page_edits_previous_selection_message_in_place():
    presenter, bot, session, _metrics = make_presenter()
    session.results_message_id = 77
    session.ui_message_ids.add(77)

    presenter.send_audio_results(
        100,
        session,
        [],
        notice="Не удалось найти аудиозапись",
    )

    assert bot.deleted == []
    assert bot.sent == []
    assert bot.edited[-1][1] == 77
    assert bot.edited[-1][2] == "Не удалось найти аудиозапись"
    assert bot.edited[-1][3]["reply_markup"] is None
    assert session.results_message_id == 77
    assert session.ui_message_ids == {77}


def test_failed_previous_result_deletion_does_not_publish_duplicate_page():
    presenter, bot, session, _metrics = make_presenter()
    session.results_message_id = 77
    session.status_message_id = 88
    session.ui_message_ids.update({77, 88})
    bot.delete_error = TimeoutError("Telegram delete response timed out")

    try:
        presenter.send_audio_results(100, session, [])
    except TimeoutError:
        pass
    else:
        raise AssertionError("ambiguous deletion must not trigger a replacement page")

    assert bot.sent == []
    assert bot.edited == []
    assert session.results_message_id == 77
    assert session.status_message_id == 88
    assert session.ui_message_ids == {77, 88}


def test_result_presenter_drops_malformed_items_and_unhashable_version_types():
    presenter, bot, session, _metrics = make_presenter()

    presenter.send_audio_results(
        100,
        session,
        [
            None,
            {
                "title": "Track",
                "artist": "Artist",
                "duration": 120,
                "source": "YouTube",
                "version_type": ["malformed"],
            },
        ],
    )

    assert len(session.audio_results) == 1
    assert session.phase == "audio_candidates"
    keyboard = bot.sent[0][2]["reply_markup"]
    assert isinstance(keyboard, types.InlineKeyboardMarkup)
    assert "Track" in keyboard.keyboard[0][0].text


def test_result_presenter_treats_non_sequence_payload_as_empty_results():
    presenter, bot, session, _metrics = make_presenter()

    presenter.send_audio_results(100, session, None)

    assert session.audio_results == []
    assert session.phase == "completed"
    assert len(bot.sent) == 1
    assert bot.sent[0][2]["reply_markup"] is None


def test_ambiguous_result_edit_does_not_delete_or_send_replacement():
    presenter, bot, session, _metrics = make_presenter()
    status = presenter.send_session_message(
        100, session, "Searching", track_status=True
    )
    bot.edit_error = TimeoutError("Telegram edit response timed out")

    try:
        presenter.send_audio_results(
            100,
            session,
            [{"title": "Track", "artist": "Artist", "duration": 125}],
        )
    except TimeoutError:
        pass
    else:
        raise AssertionError("ambiguous edit must be propagated to the caller")

    assert bot.deleted == []
    assert len(bot.sent) == 1
    assert session.results_message_id == status.message_id
    assert session.status_message_id is None


def test_definitive_result_edit_rejection_replaces_status_once():
    presenter, bot, session, _metrics = make_presenter()
    status = presenter.send_session_message(
        100, session, "Searching", track_status=True
    )
    bot.edit_error = RuntimeError("Bad Request: message can't be edited")

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "duration": 125}],
    )

    assert bot.deleted == [(100, status.message_id)]
    assert len(bot.sent) == 2
    assert session.results_message_id == 101
    assert session.status_message_id is None
    assert session.ui_message_ids == {101}


def test_progress_reuses_existing_result_message_id():
    presenter, bot, session, _metrics = make_presenter()
    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "duration": 125}],
    )
    result_message_id = session.results_message_id

    presenter.send_session_message(
        100,
        session,
        "Searching for more audio variants",
        track_status=True,
    )

    assert session.results_message_id is None
    assert session.status_message_id == result_message_id
    assert len(bot.sent) == 1
    assert bot.edited[-1][1] == result_message_id
    assert bot.edited[-1][2] == "Searching for more audio variants"


def test_repeated_result_page_edits_existing_message_instead_of_sending_again():
    presenter, bot, session, _metrics = make_presenter()
    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "duration": 125}],
    )
    result_message_id = session.results_message_id

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track (Remix)", "artist": "Artist", "duration": 130}],
    )

    assert len(bot.sent) == 1
    assert bot.deleted == []
    assert bot.edited[-1][1] == result_message_id
    assert session.results_message_id == result_message_id


def test_untracked_session_message_does_not_replace_active_status():
    presenter, bot, session, _metrics = make_presenter()
    session.status_message_id = 99
    session.ui_message_ids.add(99)

    message = presenter.send_session_message(100, session, "One-off notice")

    assert message.message_id == 100
    assert bot.edited == []
    assert len(bot.sent) == 1
    assert session.status_message_id == 99
    assert session.ui_message_ids == {99, 100}


def test_anonymous_results_do_not_show_unusable_download_buttons():
    presenter, bot, session, _metrics = make_presenter()
    session.owner_id = None

    presenter.send_audio_results(
        100,
        session,
        [{"title": "Track", "artist": "Artist", "source": "YouTube"}],
    )

    assert bot.sent[0][2]["reply_markup"] is None
    assert "личного аккаунта" in bot.sent[0][1]
