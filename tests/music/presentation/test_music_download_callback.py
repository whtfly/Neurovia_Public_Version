import logging
from types import SimpleNamespace

from music.presentation.telegram.music_download_callback import (
    MusicDownloadCallbackWorkflow,
)


class FakeBot:
    def __init__(self):
        self.messages = []
        self.edits = []

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))

    def edit_message_text(self, *args, **kwargs):
        self.edits.append((args, kwargs))


def make_call(data="ytdl:7:0:2", *, actor_id=42, message_id=99):
    return SimpleNamespace(
        id="callback-1",
        data=data,
        from_user=SimpleNamespace(id=actor_id),
        message=SimpleNamespace(
            chat=SimpleNamespace(id=100),
            message_id=message_id,
        ),
    )


def make_workflow(session):
    if not hasattr(session, "ui_generation"):
        session.ui_generation = 0
    bot = FakeBot()
    answered = []
    recorded = []
    downloads = []
    workflow = MusicDownloadCallbackWorkflow(
        bot=bot,
        current_session=lambda chat_id, session_id, actor_id=None: (
            session
            if session_id == session.session_id and actor_id == session.owner_id
            else None
        ),
        record_user_callback=recorded.append,
        start_download=lambda *args: downloads.append(args),
        logger=logging.getLogger("test.music.download_callback"),
        safe_answer_callback_query=lambda current_bot, call_id: answered.append(
            (current_bot, call_id)
        ),
    )
    return workflow, bot, answered, recorded, downloads


def test_valid_callback_is_recorded_and_dispatched():
    session = SimpleNamespace(
        session_id=7,
        owner_id=42,
        phase="audio_candidates",
        results_message_id=99,
    )
    workflow, bot, answered, recorded, downloads = make_workflow(session)
    call = make_call()

    workflow.handle(call)

    assert answered == [(bot, "callback-1")]
    assert recorded == [call]
    # Queue admission and the post-admission keyboard edit belong to the
    # download workflow, not to the callback validator.
    assert bot.edits == []
    assert downloads == [(100, session, 2, 99, 42)]


def test_stale_session_is_rejected_without_dispatch():
    session = SimpleNamespace(
        session_id=7,
        owner_id=42,
        phase="audio_candidates",
        results_message_id=99,
    )
    workflow, bot, _answered, recorded, downloads = make_workflow(session)

    workflow.handle(make_call(data="ytdl:8:0:2"))

    assert bot.messages and "устарела" in bot.messages[0][1]
    assert recorded == []
    assert downloads == []


def test_duplicate_download_is_rejected():
    session = SimpleNamespace(
        session_id=7,
        owner_id=42,
        phase="downloading",
        results_message_id=99,
    )
    workflow, bot, _answered, recorded, downloads = make_workflow(session)

    workflow.handle(make_call())

    assert bot.messages and "уже скачивается" in bot.messages[0][1]
    assert recorded == []
    assert downloads == []


def test_callback_from_another_message_is_ignored():
    session = SimpleNamespace(
        session_id=7,
        owner_id=42,
        phase="audio_candidates",
        results_message_id=99,
    )
    workflow, bot, _answered, recorded, downloads = make_workflow(session)

    workflow.handle(make_call(message_id=100))

    assert bot.messages == []
    assert recorded == []
    assert downloads == []


def test_legacy_download_callback_is_rejected_after_results_refresh():
    session = SimpleNamespace(
        session_id=7,
        owner_id=42,
        phase="audio_candidates",
        ui_generation=2,
        results_message_id=99,
    )
    workflow, bot, _answered, recorded, downloads = make_workflow(session)

    workflow.handle(make_call(data="ytdl:7:0:0", message_id=99))

    assert bot.messages and "устарела" in bot.messages[0][1]
    assert recorded == []
    assert downloads == []
