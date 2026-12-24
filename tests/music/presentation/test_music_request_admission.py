import logging
from types import SimpleNamespace

from music.presentation.telegram.music_request_admission import MusicRequestAdmission
from security.request_guard import RequestGuard
from storage.moderation_repository import ModerationRepository


class FakeBot:
    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text):
        self.messages.append((chat_id, text))


class FakeGuard:
    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.calls = []
        self.warnings = []

    def try_acquire(self, user_id, **kwargs):
        self.calls.append((user_id, kwargs))
        return self.decisions.pop(0)

    def notify_limit_warning(self, user_id, decision):
        self.warnings.append((user_id, decision))


def decision(
    *, allowed=True, reason="ok", limit_warning=False, moderation_handled=False
):
    return SimpleNamespace(
        allowed=allowed,
        reason=reason,
        limit_warning=limit_warning,
        moderation_handled=moderation_handled,
    )


def make_admission(guard, *, trace_id="-"):
    bot = FakeBot()
    admission = MusicRequestAdmission(
        bot=bot,
        request_guard=guard,
        get_trace_id=lambda: trace_id,
        logger=logging.getLogger("test.music.admission"),
    )
    return admission, bot


def test_no_request_guard_allows_without_reserving():
    admission, _bot = make_admission(None)

    assert admission.acquire(100, 42, 10) == (None, True)


def test_transferred_reservation_without_trace_does_not_count_twice():
    guard = FakeGuard([decision(), decision()])
    admission, _bot = make_admission(guard, trace_id="-")

    assert admission.acquire(100, 42, 10, transferred_reservation=True) == (42, True)

    assert len(guard.calls) == 2
    assert all(call[1]["count_request"] is False for call in guard.calls)
    assert guard.calls[0][1]["check_min_interval"] is False


def test_search_limit_failure_returns_denial_without_second_warning():
    general = decision(limit_warning=True)
    guard = FakeGuard(
        [
            general,
            decision(allowed=False, reason="music_search_limit"),
        ]
    )
    admission, bot = make_admission(guard)

    assert admission.acquire(100, 42, 10) == (42, False)

    assert len(guard.calls) == 2
    assert guard.warnings == [(42, general)]
    assert len(bot.messages) == 1
    assert "4 из 3 поисков музыки" in bot.messages[0][1]


def test_search_and_umbrella_warnings_are_both_reported():
    general = decision(limit_warning=True)
    search = decision(limit_warning=True)
    guard = FakeGuard([general, search])
    admission, _bot = make_admission(guard)

    assert admission.acquire(100, 42, 10) == (42, True)

    assert guard.warnings == [(42, general), (42, search)]


def test_download_callback_admission_skips_text_message_min_interval():
    guard = FakeGuard([decision()])
    admission, _bot = make_admission(guard)

    assert admission.acquire(100, 42, 0, count_search=False) == (42, True)

    assert len(guard.calls) == 1
    assert guard.calls[0][1]["check_min_interval"] is False
    assert guard.calls[0][1]["reserve_concurrency"] is False


def test_song_candidate_callback_skips_min_interval_but_counts_search():
    guard = FakeGuard([decision(), decision()])
    admission, _bot = make_admission(guard)

    assert admission.acquire(
        100,
        42,
        12,
        check_min_interval=False,
    ) == (42, True)

    assert len(guard.calls) == 2
    assert all(call[1]["check_min_interval"] is False for call in guard.calls)
    assert guard.calls[0][1]["category"] == "music"
    assert guard.calls[1][1]["category"] == "music_search"


def _persistent_music_guard(repository, warnings):
    return RequestGuard(
        total_requests_per_minute=11,
        request_limits={"music": 9, "music_search": 3},
        warning_thresholds={"music": 5, "music_search": 3},
        min_interval_seconds=0,
        activity_recorder=repository.record_activity,
        on_limit_warning=lambda user_id, category, count, limit, chat_id, retry_after=None: (
            warnings.append((user_id, category, count, limit))
        ),
    )


def test_music_search_sublimit_warns_on_three_and_mutes_on_four(tmp_path):
    repository = ModerationRepository(tmp_path / "music-search.sqlite3")
    warnings = []
    guard = _persistent_music_guard(repository, warnings)
    admission, _bot = make_admission(guard)

    for _ in range(3):
        assert admission.acquire(100, 42, 20)[1]

    assert ("42", "music_search", 3, 3) not in warnings
    assert (42, "music_search", 3, 3) in warnings
    assert repository.get_user_summary(42)["activity_24h"]["music_search"] == 3

    assert admission.acquire(100, 42, 20) == (42, False)
    assert repository.get_user_summary(42)["activity_24h"]["music_search"] == 4
    assert "4 из 3 поисков музыки" in admission._bot.messages[-1][1]


def test_three_searches_plus_six_top10_actions_fit_music_umbrella(tmp_path):
    repository = ModerationRepository(tmp_path / "music-umbrella.sqlite3")
    warnings = []
    guard = _persistent_music_guard(repository, warnings)
    admission, _bot = make_admission(guard)

    for _ in range(3):
        assert admission.acquire(100, 43, 20)[1]

    for _ in range(6):
        decision = guard.try_acquire(
            43,
            category="music",
            reserve_concurrency=False,
            check_min_interval=False,
            defer_limit_warning=True,
        )
        assert decision.allowed
        if decision.limit_warning:
            guard.notify_limit_warning(43, decision)

    summary = repository.get_user_summary(43)["activity_24h"]
    assert summary["music"] == 9
    assert summary["music_search"] == 3
    assert (43, "music", 5, 9) in warnings

    # The seventh Top-10 action is the tenth umbrella action and starts a mute.
    decision = guard.try_acquire(
        43,
        category="music",
        reserve_concurrency=False,
        check_min_interval=False,
        defer_limit_warning=True,
    )
    assert not decision.allowed
    assert decision.reason == "moderation_mute"
    assert decision.mute_seconds == 60
    summary = repository.get_user_summary(43)["activity_24h"]
    assert summary["music"] == 10
    assert summary["music_search"] == 3
