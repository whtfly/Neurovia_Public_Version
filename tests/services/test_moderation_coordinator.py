import itertools
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telebot import types

os.environ.setdefault("TELEGRAM_TOKEN", "test-telegram-token")
os.environ.setdefault("GROQ_API_KEY", "test-groq-api-key")

from core.request_context import (
    flush_deferred_actions,
    request_context,
    set_update_admission_handler,
    set_update_pre_admission_handler,
    wrap_bot_handler_registration,
)
from security.moderation_coordinator import ModerationCoordinator, _remaining_mute_time
from security.request_guard import RequestGuard
from storage.moderation_repository import ModerationRepository


class FakeBot:
    def __init__(self):
        self.messages = []
        self.answers = []

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))

    def answer_callback_query(self, callback_id, text="", **kwargs):
        self.answers.append((callback_id, text, kwargs))


def admit_as_completed(coordinator, update, guard):
    with request_context(update):
        allowed = coordinator.admit_update(update, guard)
        flush_deferred_actions()
        return allowed


_message_ids = itertools.count(1000)


def make_message(
    user_id=123, chat_id=456, username="tester", text=None, content_type="sticker"
):
    payload = {
        "message_id": next(_message_ids),
        "date": 1760000000,
        "chat": {"id": chat_id, "type": "private"},
        "from": {
            "id": user_id,
            "is_bot": False,
            "first_name": "Test",
            "last_name": "User",
            "username": username,
        },
    }
    if content_type == "text":
        payload["text"] = text or "/start"
    elif content_type == "sticker":
        payload["sticker"] = {
            "file_id": "test-file",
            "file_unique_id": "test-unique-file",
            "type": "regular",
            "width": 1,
            "height": 1,
            "is_animated": False,
            "is_video": False,
        }
    elif content_type == "photo":
        payload["photo"] = [
            {
                "file_id": "test-photo",
                "file_unique_id": "test-unique-photo",
                "width": 1,
                "height": 1,
            }
        ]
    elif content_type == "voice":
        payload["voice"] = {
            "file_id": "test-voice",
            "file_unique_id": "test-unique-voice",
            "duration": 1,
        }
    elif content_type == "video":
        payload["video"] = {
            "file_id": "test-video",
            "file_unique_id": "test-unique-video",
            "width": 1,
            "height": 1,
            "duration": 1,
        }
    return types.Message.de_json(json.dumps(payload))


def make_callback(
    user_id=123, chat_id=456, callback_id="callback-1", data="music:menu"
):
    payload = {
        "id": callback_id,
        "from": {
            "id": user_id,
            "is_bot": False,
            "first_name": "Test",
            "username": "tester",
        },
        "chat_instance": "test-chat-instance",
        "data": data,
        "message": {
            "message_id": next(_message_ids),
            "date": 1760000000,
            "chat": {"id": chat_id, "type": "private"},
        },
    }
    return types.CallbackQuery.de_json(json.dumps(payload))


def test_eighth_update_warns_and_eleventh_applies_five_minute_mute(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=11)

    for _ in range(7):
        assert (
            coordinator.admit_update(make_message(content_type="video"), guard) is True
        )
    assert bot.messages == []

    eighth = make_message(content_type="video")
    with request_context(eighth):
        assert coordinator.admit_update(eighth, guard) is True
        assert bot.messages == []
        flush_deferred_actions()
    assert "Использовано 8 из 11 для входящих обновлений за последние 60 секунд." in bot.messages[-1][1]
    assert "10-е обновление приведёт к ограничению на 1 минуту, а 11-е — к ограничению на 5 минут" in bot.messages[-1][1]
    assert coordinator.admit_update(make_message(content_type="video"), guard) is True
    assert coordinator.admit_update(make_message(content_type="video"), guard) is False
    assert "ограничен на <b>1 минуту</b>" in bot.messages[-1][1]
    assert coordinator.admit_update(make_message(content_type="video"), guard) is False
    assert "Небольшая пауза в работе с Neurovia" in bot.messages[-1][1]
    assert "ограничен на <b>5 минут</b>" in bot.messages[-1][1]

    messages_after_ban = len(bot.messages)
    assert coordinator.admit_update(make_message(content_type="video"), guard) is False
    assert len(bot.messages) == messages_after_ban

    with repository.store._connection() as connection:
        rows = connection.execute(
            "SELECT mute_seconds, rejected_during_mute FROM moderation_mutes "
            "WHERE user_id = ? ORDER BY id",
            (123,),
        ).fetchall()
    assert [row["mute_seconds"] for row in rows] == [60, 300]
    # The 11th update escalates the short mute; the following update is
    # counted against the newly created five-minute mute.
    assert [row["rejected_during_mute"] for row in rows] == [1, 1]
    summary = repository.get_user_summary(123)
    assert summary["activity_24h"]["message:video"] == 12
    # The 11th update escalates the short mute; the next update is also
    # recorded as an attempt during the resulting long mute.
    assert summary["muted_attempts_24h"] == 2


def test_overall_warning_survives_action_rejection_during_update_admission(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")

    class HandlerBot(FakeBot):
        def message_handler(self, **options):
            def register(callback):
                self.registered_callback = callback
                return callback

            return register

    bot = HandlerBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)
    wrap_bot_handler_registration(bot)
    set_update_pre_admission_handler(None)
    set_update_admission_handler(lambda update: coordinator.admit_update(update, guard))
    handled = []
    try:

        @bot.message_handler()
        def handle(_message):
            handled.append(True)

        updates = [make_message(text="/start", content_type="text") for _ in range(3)]
        updates.extend(make_message(content_type="video") for _ in range(4))
        for update in updates:
            bot.registered_callback(update)

        rejected = make_message(text="/start", content_type="text")
        bot.registered_callback(rejected)
    finally:
        set_update_admission_handler(None)
        set_update_pre_admission_handler(None)

    assert len(handled) == 7
    assert any(
        "Использовано 8 из 11 для входящих обновлений за последние 60 секунд." in message
        for _chat_id, message, _kwargs in bot.messages
    )
    assert any(
        "ограничен на <b>1 минуту</b>" in message
        for _chat_id, message, _kwargs in bot.messages
    )


def test_non_telegram_or_incomplete_updates_do_not_create_moderation_users(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    coordinator = ModerationCoordinator(FakeBot(), repository)
    guard = RequestGuard(min_interval_seconds=0)

    incomplete = make_message(user_id=456)
    incomplete.message_id = None
    unrelated = SimpleNamespace(
        content_type="text",
        from_user=SimpleNamespace(id=456),
        chat=SimpleNamespace(id=456),
    )

    assert coordinator.admit_update(incomplete, guard) is True
    assert coordinator.admit_update(unrelated, guard) is True

    with repository.store._connection() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_users").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_attempts").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_activity").fetchone()[0]
            == 0
        )


def test_remaining_mute_time_uses_actual_expiry_delta():
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    mute_until = (now + timedelta(seconds=20)).isoformat()
    until, remaining = _remaining_mute_time(mute_until, now=now)

    assert until == now + timedelta(seconds=20)
    assert remaining == "20 сек."


def test_admin_updates_are_tracked_and_overall_warning_is_sent_without_sanctions(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -100123)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(
        min_interval_seconds=0,
        total_requests_per_minute=11,
        on_rejection=coordinator.handle_rejection,
        on_limit_warning=coordinator.handle_limit_warning,
    )

    message = make_message(user_id=123, chat_id=456, text="/start", content_type="text")
    assert coordinator.admit_update(message, guard) is True
    callback = make_callback(
        user_id=123, callback_id="admin-callback", data="music:menu"
    )
    assert coordinator.admit_update(callback, guard) is True

    for _ in range(5):
        assert (
            coordinator.admit_update(
                make_message(user_id=123, chat_id=456, content_type="video"),
                guard,
            )
            is True
        )
    assert bot.messages == []

    eighth = make_message(user_id=123, chat_id=456, content_type="video")
    with request_context(eighth):
        assert coordinator.admit_update(eighth, guard) is True
        flush_deferred_actions()

    summary = repository.get_user_summary(123)
    assert summary["activity_24h"]["message:text"] == 1
    assert summary["activity_24h"]["message:video"] == 6
    assert summary["activity_24h"]["start"] == 1
    assert summary["activity_24h"]["callback"] == 1
    assert summary["activity_24h"].get("music_action", 0) == 1
    with repository.store._connection() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_users").fetchone()[0]
            == 1
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_attempts").fetchone()[0]
            == 0
        )
        # Each distinct action has one rolling timestamp bucket, independent
        # of how many updates contributed to that action.
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_activity").fetchone()[0]
            == 5
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_mutes").fetchone()[0]
            == 0
        )
    assert len(guard._users[123].total_requests) == 8
    assert len(bot.messages) == 1
    assert "Использовано 8 из 11 для входящих обновлений за последние 60 секунд." in bot.messages[0][1]
    assert bot.answers == []


def test_request_too_frequent_is_silently_rejected_without_fake_zero_limit():
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository=None)

    for _ in range(3):
        decision = SimpleNamespace(
            reason="request_too_frequent",
            retry_after=0.4,
            category="text",
            chat_id=456,
        )
        assert coordinator.handle_rejection(123, decision, 1) is True

    assert bot.messages == []


def test_repeated_category_refusal_notices_are_deduplicated_per_rolling_minute(
    monkeypatch,
):
    import security.moderation_coordinator as moderation_module

    now = [100.0]
    monkeypatch.setattr(moderation_module, "monotonic", lambda: now[0])
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository=None)

    def reject(category):
        decision = SimpleNamespace(
            reason="rate_limit",
            retry_after=30.0,
            category=category,
            chat_id=456,
        )
        assert coordinator.handle_rejection(123, decision, 5) is True

    reject("text")
    reject("text")
    reject("photo")
    assert len(bot.messages) == 2
    assert "текстовых запросов" in bot.messages[0][1]
    assert "фото-запросов" in bot.messages[1][1]

    # The same category can notify again after its 60-second suppression window.
    now[0] += 60.0
    reject("text")
    assert len(bot.messages) == 3
    assert "текстовых запросов" in bot.messages[2][1]


def test_request_guard_rejection_notifies_admin_without_moderation_escalation(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(
        request_limits={"text": 1},
        min_interval_seconds=0,
        on_rejection=coordinator.handle_rejection,
    )

    assert guard.try_acquire(
        123, category="text", reserve_concurrency=False, chat_id=456
    ).allowed
    rejected = guard.try_acquire(
        123, category="text", reserve_concurrency=False, chat_id=456
    )

    assert rejected.allowed is False
    assert rejected.moderation_handled is True
    assert len(bot.messages) == 1
    assert bot.messages[0][0] == 456
    assert "текстовых запросов" in bot.messages[0][1]
    assert "1 мин." in bot.messages[0][1]
    with repository.store._connection() as connection:
        for table in (
            "moderation_users",
            "moderation_episodes",
            "moderation_mutes",
            "moderation_activity",
        ):
            assert (
                connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            )


def test_admin_overall_limit_is_warning_only(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(
        min_interval_seconds=0,
        total_requests_per_minute=11,
        exempt_user_ids={123},
        on_rejection=coordinator.handle_rejection,
        on_limit_warning=coordinator.handle_limit_warning,
    )

    for _ in range(12):
        assert (
            coordinator.admit_update(
                make_message(user_id=123, chat_id=456, content_type="video"), guard
            )
            is True
        )

    assert len(bot.messages) == 1
    assert "Использовано 8 из 11 для входящих обновлений за последние 60 секунд." in bot.messages[0][1]
    with repository.store._connection() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_attempts").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_mutes").fetchone()[0]
            == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_episodes").fetchone()[0]
            == 0
        )


def test_admin_activity_storage_failure_does_not_block_admin_update(monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))

    class BrokenRepository:
        def record_activity(self, *args, **kwargs):
            raise RuntimeError("database unavailable")

    coordinator = ModerationCoordinator(FakeBot(), BrokenRepository())
    assert (
        coordinator.admit_update(
            make_message(user_id=123, text="/start", content_type="text"),
            RequestGuard(min_interval_seconds=0),
        )
        is True
    )


def test_blocked_user_is_ignored_before_global_counter(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    repository.set_blocked(123, True, admin_id=999)
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0)

    assert coordinator.admit_update(make_message(), guard) is False
    assert bot.messages == []
    assert 123 not in guard._users


def test_admin_escalation_alert_contains_user_stats_and_controls(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -100123)
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)

    coordinator._notify_admins(
        123,
        {
            "username": "tester",
            "mute_count_24h": 10,
            "rejected_messages_24h": 42,
        },
    )

    chat_id, message, kwargs = bot.messages[0]
    assert chat_id == -100123
    assert "@tester" in message
    assert "123" in message
    assert "10" in message
    assert "42" in message
    markup = kwargs["reply_markup"]
    callback_data = {button.callback_data for row in markup.keyboard for button in row}
    assert callback_data == {
        "nvmod:block:123",
        "nvmod:unblock:123",
        "nvmod:reset:123",
        "nvmod:unmute:123",
    }


def test_callback_from_muted_user_is_answered_without_processing(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    now = datetime.now(timezone.utc)
    results = [
        repository.record_incoming_attempt(
            123,
            attempt_key=f"seed:{index}",
            now=now,
        )
        for index in range(11)
    ]
    assert results[-1]["status"] == "long_muted"

    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    callback = make_callback(callback_id="callback-1", data="music:menu")

    assert coordinator.admit_update(callback, RequestGuard()) is False
    assert bot.answers == [("callback-1", "", {})]
    assert bot.messages == []
    summary = repository.get_user_summary(123)
    # The summary counts five-minute mutes, not the preceding one-minute tier.
    assert summary["mute_count_24h"] == 1
    # The 11th seeded update escalates the short mute, then this callback
    # is another rejected attempt during the active five-minute mute.
    assert summary["muted_attempts_24h"] == 2


def test_help_action_warns_on_second_mutes_fourth_and_escalates_fifth(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    for index in range(2):
        update = make_message(text="/help", content_type="text")
        if index == 1:
            with request_context(update):
                assert coordinator.admit_update(update, guard)
                bot.send_message(456, "Основной ответ")
                flush_deferred_actions()
            assert bot.messages[-2][1] == "Основной ответ"
            assert "ПРЕДУПРЕЖДЕНИЕ О ЛИМИТЕ" in bot.messages[-1][1]
            assert "2 из 3" in bot.messages[-1][1]
        else:
            assert admit_as_completed(coordinator, update, guard)

    assert coordinator.admit_update(
        make_message(text="/help", content_type="text"), guard
    )
    assert not coordinator.admit_update(
        make_message(text="/help", content_type="text"), guard
    )
    assert "ограничен на <b>1 минуту</b>" in bot.messages[-1][1]
    fifth = make_message(text="/help", content_type="text")
    assert not coordinator.admit_update(fifth, guard)
    assert "ограничен на <b>5 минут</b>" in bot.messages[-1][1]
    summary = repository.get_user_summary(123)
    assert summary["activity_24h"]["help"] == 5


def test_only_music_menu_entrypoints_share_the_action_counter(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)

    def admit_action(update, *, is_callback=False):
        action = coordinator._classify_action(update, is_callback=is_callback)
        if action is None:
            return True
        with request_context(update):
            allowed = coordinator._admit_action(
                123,
                456,
                action,
                "tester",
                "Test",
                "User",
            )
            flush_deferred_actions()
            return allowed

    for entrypoint in ("/music", "/top-10", "/music", "/top-10"):
        assert admit_action(make_message(text=entrypoint, content_type="text"))
    assert "4 из 8" in bot.messages[-1][1]
    assert "Поиск музыки" not in bot.messages[-1][1]

    for entrypoint in ("Поиск музыки", "Музыка 🎵"):
        assert admit_action(make_message(text=entrypoint, content_type="text"))
    activity = repository.get_user_summary(123)["activity_24h"]
    assert activity.get("music_action", 0) == 4
    assert activity.get("category:text", 0) == 0

    for entrypoint in ("Топ треков", "/music", "/top-10"):
        assert admit_action(make_message(text=entrypoint, content_type="text"))
    callback = make_callback(callback_id="music-callback", data="music:menu")
    assert admit_action(callback, is_callback=True)
    assert repository.get_user_summary(123)["activity_24h"]["music_action"] == 8

    action = ("music_action", 8)
    for _ in range(8):
        update = make_message(user_id=789, text="/music", content_type="text")
        with request_context(update):
            assert coordinator._admit_action(
                789, 456, action, "tester", "Test", "User"
            )
            flush_deferred_actions()
    assert "4 из 8" in bot.messages[-1][1]

    short_mute_update = make_message(user_id=789, text="/music", content_type="text")
    with request_context(short_mute_update):
        assert not coordinator._admit_action(
            789, 456, action, "tester", "Test", "User"
        )
        flush_deferred_actions()
    assert "ограничен на <b>1 минуту</b>" in bot.messages[-1][1]

    escalation_update = make_message(user_id=789, text="/music", content_type="text")
    with request_context(escalation_update):
        assert not coordinator._admit_action(
            789, 456, action, "tester", "Test", "User"
        )
        flush_deferred_actions()
    assert "ограничен на <b>5 минут</b>" in bot.messages[-1][1]
    assert repository.get_user_summary(789)["activity_24h"]["music_action"] == 10


def test_duplicate_telegram_update_is_counted_once(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)
    update = make_message()
    update.message_id = 9001

    assert coordinator.admit_update(update, guard) is True
    assert coordinator.admit_update(update, guard) is False
    with repository.store._connection() as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM moderation_attempts WHERE user_id = ?", (123,)
        ).fetchone()[0]
    assert count == 1


def test_overall_limit_warns_on_eight_and_mutes_on_eleven(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(
        min_interval_seconds=0,
        total_requests_per_minute=11,
        on_rejection=coordinator.handle_rejection,
        on_limit_warning=coordinator.handle_limit_warning,
    )

    for _ in range(7):
        assert (
            coordinator.admit_update(make_message(content_type="video"), guard) is True
        )
    assert bot.messages == []

    eighth = make_message(content_type="video")
    with request_context(eighth):
        assert coordinator.admit_update(eighth, guard) is True
        flush_deferred_actions()
    eighth_messages = [
        message[1]
        for message in bot.messages
        if "Использовано 8 из 11 для входящих обновлений за последние 60 секунд." in message[1]
    ]
    assert len(eighth_messages) == 1
    assert "10-е обновление приведёт к ограничению на 1 минуту, а 11-е — к ограничению на 5 минут" in eighth_messages[0]

    assert coordinator.admit_update(make_message(content_type="video"), guard) is True
    assert coordinator.admit_update(make_message(content_type="video"), guard) is False
    assert coordinator.admit_update(make_message(content_type="video"), guard) is False

    with repository.store._connection() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_mutes").fetchone()[0]
            == 2
        )


def test_five_minute_mute_notice_explains_all_message_types_and_future_block(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    for _ in range(11):
        coordinator.admit_update(make_message(content_type="video"), guard)

    notice = bot.messages[-1][1]
    assert "Небольшая пауза в работе с Neurovia" in notice
    assert "ограничен на <b>5 минут</b>" in notice
    assert "Оставшееся время:" in notice
    assert "Окончание ограничения:" in notice
    assert "не обрабатываются" in notice


def test_escalation_warning_keeps_sliding_window_remaining_time():
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository=None)
    decision = SimpleNamespace(
        reason="rate_limit",
        retry_after=12.4,
        category="text",
        chat_id=456,
    )

    coordinator._send_first_warning(456, decision, "text", escalation=True)

    assert len(bot.messages) == 1
    assert "текстовых запросов" in bot.messages[0][1]
    assert "13 сек." in bot.messages[0][1]
    assert "Сейчас лимит достигнут." in bot.messages[0][1]


def test_active_long_mute_suppresses_warnings_and_closes_callbacks(
    tmp_path, monkeypatch
):
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=11)

    monkeypatch.setattr(
        repository,
        "record_incoming_attempt",
        lambda *args, **kwargs: {"status": "muted", "count_60s": 8},
    )

    assert coordinator.admit_update(make_message(user_id=987), guard) is False
    callback = make_callback(user_id=987, callback_id="muted-callback")
    assert coordinator.admit_update(callback, guard) is False

    assert bot.messages == []
    assert bot.answers == [("muted-callback", "", {})]


def test_music_categories_have_independent_warning_cooldowns(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    coordinator = ModerationCoordinator(
        FakeBot(),
        ModerationRepository(tmp_path / "moderation.sqlite3"),
    )
    updates = [
        make_message(text="first", content_type="text"),
        make_message(text="second", content_type="text"),
        make_message(text="third", content_type="text"),
    ]
    for update, category in zip(updates, ("music", "music_search", "music")):
        with request_context(update):
            coordinator.handle_limit_warning(123, category, 3, 3, 456)
            flush_deferred_actions()

    assert len(coordinator.bot.messages) == 2
    assert "музыкальных действий" in coordinator.bot.messages[0][1]
    assert "поисков музыки" in coordinator.bot.messages[1][1]



def test_action_classifier_uses_the_approved_command_and_menu_limits():
    expected = {
        "/start": ("start", 3),
        "/help": ("help", 3),
        "/music": ("music_action", 8),
        "/top-10": ("music_action", 8),
        "/reset": ("reset", 3),
        "/cancel": ("cancel", 8),
        "Возможности": ("help", 3),
        "Что я умею": ("help", 3),
        "Очистить историю": ("reset", 3),
        "Пошутить": ("random_joke", 8),
        "Случайная шутка": ("random_joke", 8),
        "Поиск музыки": None,
        "Музыка": None,
        "Музыка 🎵": None,
        "Топ треков": ("music_action", 8),
    }
    for command, result in expected.items():
        update = make_message(text=command, content_type="text")
        assert ModerationCoordinator._classify_action(update, is_callback=False) == result

    menu_callback = make_callback(data="music:menu")
    assert ModerationCoordinator._classify_action(menu_callback, is_callback=True) == (
        "music_action",
        8,
    )
    assert (
        ModerationCoordinator._classify_action(
            make_message(text="/top10", content_type="text"),
            is_callback=False,
        )
        is None
    )
    assert ModerationCoordinator._action_warning_threshold("start") == 2
    assert ModerationCoordinator._action_warning_threshold("help") == 2
    assert ModerationCoordinator._action_warning_threshold("music_action") == 4
    assert ModerationCoordinator._action_warning_threshold("reset") == 2
    assert ModerationCoordinator._action_warning_threshold("cancel") == 4
    assert ModerationCoordinator._action_warning_threshold("random_joke") == 5


def test_text_category_is_deferred_until_handler_classifies_the_message(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    for _ in range(5):
        message = make_message(text="обычный текст", content_type="text")
        with request_context(message):
            assert coordinator.admit_update(message, guard)
            flush_deferred_actions()

    assert bot.messages == []
    summary = repository.get_user_summary(123)
    assert summary["activity_24h"].get("category:text", 0) == 0


def test_photo_voice_and_sticker_categories_warn_then_mute_at_their_own_limits(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    for user_id, category, limit in (
        (201, "photo", 3),
        (202, "voice", 5),
        (203, "sticker", 6),
    ):
        for index in range(1, limit + 1):
            update = make_message(
                user_id=user_id,
                text="category update" if category == "text" else None,
                content_type=category,
            )
            if index == limit:
                with request_context(update):
                    assert coordinator.admit_update(update, guard)
                    bot.send_message(456, "Основной ответ")
                    flush_deferred_actions()
                assert bot.messages[-2][1] == "Основной ответ"
                assert f"{limit} из {limit}" in bot.messages[-1][1]
            else:
                assert admit_as_completed(coordinator, update, guard)

        rejected = make_message(user_id=user_id, content_type=category)
        previous_messages = len(bot.messages)
        with request_context(rejected):
            assert not coordinator.admit_update(rejected, guard)
            assert len(bot.messages) == previous_messages
            flush_deferred_actions()
        assert f"{limit + 1} из {limit}" in bot.messages[-1][1]
        assert "ограничен на <b>1 минуту</b>" in bot.messages[-1][1]



def test_admin_category_warning_is_recorded_without_automatic_mute(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=11)

    for _ in range(5):
        assert admit_as_completed(
            coordinator,
            make_message(user_id=123, text="обычный текст", content_type="text"),
            guard,
        )

    assert len(bot.messages) == 1
    assert "5 из 5" in bot.messages[0][1]
    assert repository.get_user_summary(123)["activity_24h"]["category:text"] == 5
    with repository.store._connection() as connection:
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM moderation_mutes WHERE user_id = ?", (123,)
            ).fetchone()[0]
            == 0
        )


def test_warning_caches_are_bounded_under_many_distinct_users(monkeypatch):
    import security.moderation_coordinator as moderation_module
    from core.request_context import trace_id_var

    monkeypatch.setattr(moderation_module, "monotonic", lambda: 100.0)
    coordinator = ModerationCoordinator(FakeBot(), repository=None)
    limit = moderation_module._MAX_WARNING_CACHE_ENTRIES

    for index in range(limit + 25):
        token = trace_id_var.set(f"trace-{index}")
        try:
            assert coordinator._claim_warning_slot(index + 1, "text") is True
        finally:
            trace_id_var.reset(token)
        assert coordinator._claim_rejection_notice_slot(index + 1, "text") is True

    assert len(coordinator._last_warning_at) == limit
    assert len(coordinator._warning_events) == limit
    assert len(coordinator._last_rejection_notice_at) == limit


def test_current_reply_keyboard_labels_are_classified_as_limited_actions():
    expected = {
        "Возможности": ("help", 3),
        "Что я умею": ("help", 3),
        "Пошутить": ("random_joke", 8),
        "Случайная шутка": ("random_joke", 8),
        "Очистить историю": ("reset", 3),
        "Топ треков": ("music_action", 8),
    }
    for label, result in expected.items():
        assert (
            ModerationCoordinator._classify_action(
                make_message(text=label, content_type="text"),
                is_callback=False,
            )
            == result
        )


def test_new_user_notification_is_sent_once_with_existing_admin_callbacks(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -1009876543210)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    first = make_message(user_id=654321, chat_id=456, username="first_user")
    assert coordinator.admit_update(first, guard) is True
    assert len(bot.messages) == 1

    chat_id, text, kwargs = bot.messages[0]
    assert chat_id == config.ADMIN_CHAT_ID
    assert "Новый пользователь Neurovia" in text
    assert "first_user" in text
    assert "Источник: Личные сообщения" in text
    buttons = [
        button.callback_data
        for row in kwargs["reply_markup"].keyboard
        for button in row
    ]
    assert buttons == ["nvadmin:user:654321", "nvmod:block:654321"]

    second = make_message(user_id=654321, chat_id=456, username="first_user")
    assert coordinator.admit_update(second, guard) is True
    assert len(bot.messages) == 1


def test_admin_first_seen_does_not_send_new_user_notification(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -1009876543210)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)

    assert (
        coordinator.admit_update(
            make_message(user_id=123, text="/start", content_type="text"),
            RequestGuard(min_interval_seconds=0),
        )
        is True
    )
    assert bot.messages == []


def test_command_addressed_to_other_bot_never_reaches_moderation_or_rate_guard(
    tmp_path, monkeypatch
):
    import core.request_context as request_context_module

    monkeypatch.setattr(
        request_context_module,
        "get_bot_identity",
        lambda: SimpleNamespace(username="NEUROVIA_bot"),
    )

    class HandlerBot(FakeBot):
        def message_handler(self, **kwargs):
            def decorator(callback):
                self.registered_callback = callback
                return callback

            return decorator

    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = HandlerBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0)
    wrap_bot_handler_registration(bot)
    set_update_pre_admission_handler(None)
    set_update_admission_handler(lambda update: coordinator.admit_update(update, guard))
    try:

        @bot.message_handler()
        def handle(_message):
            raise AssertionError("foreign-bot command must not reach handlers")

        assert (
            bot.registered_callback(
                make_message(text="/start@OtherBot", content_type="text")
            )
            is None
        )
    finally:
        set_update_admission_handler(None)
        set_update_pre_admission_handler(None)

    assert not guard._users
    with repository.store._connection() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM moderation_attempts").fetchone()[0]
            == 0
        )
    assert bot.messages == []


def test_first_callback_interaction_is_counted_and_notified_with_chat_source(
    tmp_path, monkeypatch
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -1009876543210)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    callback = make_callback(user_id=765432, chat_id=987, callback_id="first-callback")
    assert coordinator.admit_update(callback, guard) is True

    assert len(bot.messages) == 1
    assert "Источник: Личные сообщения" in bot.messages[0][1]
    assert repository.get_user_summary(765432)["total_messages_30d"] == 1


def test_limit_warnings_are_suppressed_in_silent_admin_chat_but_sent_in_admin_dm(
    monkeypatch,
):
    import config

    monkeypatch.setattr(config, "ADMIN_IDS", frozenset({123}))
    monkeypatch.setattr(config, "ADMIN_CHAT_ID", -100123)
    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset({-100123}))
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository=None)
    decision = type(
        "Decision",
        (),
        {
            "reason": "rate_limit",
            "retry_after": 42.0,
        },
    )()

    coordinator.handle_limit_warning(123, "text", 5, 5, -100123, 42.0)
    coordinator._send_action_warning(123, -100123, "help", 2, 5, 42.0)
    coordinator._send_first_warning(-100123, decision, "text")

    assert bot.messages == []
    assert coordinator._last_warning_at == {}

    update = make_message(user_id=123, chat_id=123)
    with request_context(update):
        coordinator.handle_limit_warning(123, "text", 5, 5, 123, 42.0)
        flush_deferred_actions()

    assert len(bot.messages) == 1
    assert bot.messages[0][0] == 123
    assert "~42 сек." in bot.messages[0][1]


def test_action_warning_uses_dynamic_window_reset_timer(monkeypatch):
    import config

    monkeypatch.setattr(config, "SILENT_CHAT_IDS", frozenset())
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository=None)
    update = make_message(user_id=456, chat_id=456)

    with request_context(update):
        coordinator._send_action_warning(456, 456, "help", 2, 5, 42.0)
        flush_deferred_actions()

    assert len(bot.messages) == 1
    assert "До сброса счётчика: ~42 сек. (окно 60 сек.)" in bot.messages[0][1]


def test_overall_warning_is_deferred_after_handler_without_precharging_text_category(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    for _ in range(4):
        assert admit_as_completed(
            coordinator,
            make_message(text="category text", content_type="text"),
            guard,
        )
    for _ in range(3):
        assert admit_as_completed(
            coordinator,
            make_message(content_type="video"),
            guard,
        )

    eighth = make_message(text="category text", content_type="text")
    with request_context(eighth):
        assert coordinator.admit_update(eighth, guard)
        assert bot.messages == []
        bot.send_message(456, "Основной ответ")
        flush_deferred_actions()

    assert bot.messages[0][1] == "Основной ответ"
    warnings = [message for _chat, message, _kwargs in bot.messages[1:]]
    assert any("8 из 11" in message for message in warnings)
    assert not any("5 из 5" in message for message in warnings)


@pytest.mark.parametrize(
    ("command", "action_name", "limit"),
    [
        ("/start", "start", 3),
        ("/music", "music_action", 8),
    ],
)
def test_command_action_escalates_to_five_minutes_during_short_mute(
    tmp_path, monkeypatch, command, action_name, limit
):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    guard = RequestGuard(min_interval_seconds=0, total_requests_per_minute=100)

    for _ in range(limit + 1):
        assert coordinator.admit_update(
            make_message(text=command, content_type="text"),
            guard,
        ) is (_ < limit)

    assert "ограничен на <b>1 минуту</b>" in bot.messages[-1][1]

    assert not coordinator.admit_update(
        make_message(text=command, content_type="text"),
        guard,
    )
    assert "ограничен на <b>5 минут</b>" in bot.messages[-1][1]
    assert f"{limit + 2} из {limit}" in bot.messages[-1][1]
    assert (
        repository.get_user_summary(123)["activity_24h"][action_name]
        == limit + 2
    )

    with repository.store._connection() as connection:
        rows = connection.execute(
            "SELECT mute_seconds, rejected_during_mute FROM moderation_mutes "
            "WHERE user_id = ? ORDER BY id",
            (123,),
        ).fetchall()
    assert [row["mute_seconds"] for row in rows] == [60, 300]
    assert [row["rejected_during_mute"] for row in rows] == [1, 0]


def test_sticker_cooldown_notice_includes_attempt_counter(tmp_path, monkeypatch):
    import config

    monkeypatch.setattr(config, "ADMIN_CHAT_ID", 0)
    monkeypatch.setattr(config, "ADMIN_IDS", frozenset())
    repository = ModerationRepository(tmp_path / "moderation.sqlite3")
    bot = FakeBot()
    coordinator = ModerationCoordinator(bot, repository)
    update = make_message(text="sticker", content_type="sticker")
    decision = SimpleNamespace(
        reason="category_cooldown",
        retry_after=3.0,
        category="sticker",
        limit_count=1,
        limit_value=1,
        chat_id=456,
    )

    with request_context(update):
        coordinator._send_first_warning(456, decision, "sticker")
        flush_deferred_actions()

    assert "1 из 1" in bot.messages[-1][1]
    assert "стикеров" in bot.messages[-1][1]
    assert "3 секунды" in bot.messages[-1][1]
