import logging
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.bot_status import (
    BotStatusSettings,
    BotStatusSync,
    load_bot_status_settings,
)


class FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def json(self):
        return self._body


class FakeHttp:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def post(self, url, *, json, timeout):
        self.calls.append((url, json, timeout))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        return response


def enabled_settings(**overrides):
    values = {
        "enabled": True,
        "base_name": "Neurovia AI",
        "online_suffix": "🟢",
        "maintenance_suffix": "🛠",
        "offline_suffix": "🔴",
    }
    values.update(overrides)
    return BotStatusSettings(**values)


def test_display_name_formats_all_lifecycle_states():
    settings = enabled_settings()

    assert settings.display_name("online") == "Neurovia AI 🟢"
    assert settings.display_name("maintenance") == "Neurovia AI 🛠"
    assert settings.display_name("offline") == "Neurovia AI 🔴"


def test_display_name_rejects_more_than_64_characters():
    settings = enabled_settings(base_name="N" * 63)

    with pytest.raises(ValueError, match="64 characters"):
        settings.display_name("online")


def test_load_settings_rejects_empty_status_suffix():
    with pytest.raises(ValueError, match="suffix must not be empty"):
        load_bot_status_settings({"BOT_STATUS_NAME_OFFLINE": "   "})


def test_load_settings_defaults_to_disabled_and_validates_all_names():
    settings = load_bot_status_settings({})

    assert settings.enabled is False
    assert settings.display_name("online") == "Neurovia AI 🟢"

    with pytest.raises(ValueError, match="64 characters"):
        load_bot_status_settings(
            {
                "BOT_BASE_NAME": "N" * 63,
                "BOT_STATUS_NAME_ONLINE": "🟢",
            }
        )


def test_sync_updates_only_when_remote_name_differs():
    http = FakeHttp(
        [
            FakeResponse({"ok": True, "result": {"name": "Old name"}}),
            FakeResponse({"ok": True, "result": True}),
        ]
    )
    sync = BotStatusSync("123:secret", enabled_settings(), http=http)

    assert sync.sync("online") is True
    assert sync.sync("online") is True

    assert len(http.calls) == 2
    assert http.calls[0][0].endswith("/getMyName")
    assert http.calls[1][0].endswith("/setMyName")
    assert http.calls[1][1] == {"name": "Neurovia AI 🟢"}
    assert http.calls[0][2] == (1.5, 3.0)


def test_sync_skips_set_my_name_when_remote_name_already_matches():
    http = FakeHttp([FakeResponse({"ok": True, "result": {"name": "Neurovia AI 🟢"}})])
    sync = BotStatusSync("123:secret", enabled_settings(), http=http)

    assert sync.sync("online") is True
    assert len(http.calls) == 1


def test_sync_is_disabled_without_api_requests():
    http = FakeHttp([])
    sync = BotStatusSync("123:secret", BotStatusSettings(), http=http)

    assert sync.sync("online") is False
    assert http.calls == []


def test_429_retry_after_suppresses_followup_requests():
    clock = Mock(return_value=100.0)
    http = FakeHttp(
        [
            FakeResponse(
                {
                    "ok": False,
                    "error_code": 429,
                    "parameters": {"retry_after": 30},
                },
                status_code=429,
            )
        ]
    )
    sync = BotStatusSync(
        "123:secret",
        enabled_settings(),
        http=http,
        clock=clock,
    )

    assert sync.sync("online") is False
    clock.return_value = 129.9
    assert sync.sync("offline") is False
    assert len(http.calls) == 1
    clock.return_value = 130.0
    http.responses = iter(
        [
            FakeResponse({"ok": True, "result": {"name": "Old name"}}),
            FakeResponse({"ok": True, "result": True}),
        ]
    )
    assert sync.sync("offline") is True
    assert len(http.calls) == 3


def test_429_without_retry_after_uses_conservative_backoff():
    clock = Mock(return_value=100.0)
    http = FakeHttp(
        [FakeResponse({"ok": False, "error_code": 429}, status_code=429)]
    )
    sync = BotStatusSync(
        "123:secret",
        enabled_settings(),
        http=http,
        clock=clock,
    )

    assert sync.sync("online") is False
    assert sync._last_429_at == 100.0
    assert sync._retry_after_until == 160.0
    assert sync.sync("offline") is False
    assert len(http.calls) == 1


def test_network_errors_are_best_effort_and_logged(caplog):
    http = FakeHttp([TimeoutError("network timeout")])
    sync = BotStatusSync("123:secret", enabled_settings(), http=http)

    with caplog.at_level(logging.WARNING):
        assert sync.sync("offline") is False

    assert "Could not synchronize main bot display name" in caplog.text


def test_unknown_status_does_not_call_telegram():
    http = FakeHttp([])
    sync = BotStatusSync("123:secret", enabled_settings(), http=http)

    assert sync.sync("paused") is False
    assert http.calls == []


def test_control_manager_monitor_sets_offline_after_unexpected_exit():
    from control_manager import ControlManager

    manager = ControlManager.__new__(ControlManager)
    manager.supervisor = SimpleNamespace(
        status=lambda: {"running": False, "expected_running": True}
    )
    manager.bot_status_sync = Mock()
    manager._unexpected_exit_reported = False
    manager._status_monitor_stop = threading.Event()

    def sync_offline(status):
        manager._status_monitor_stop.set()
        assert status == "offline"
        return True

    manager.bot_status_sync.sync.side_effect = sync_offline
    manager._monitor_main_process()

    manager.bot_status_sync.sync.assert_called_once_with("offline")
