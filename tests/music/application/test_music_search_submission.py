"""Tests for resilient primary provider submission."""

from types import SimpleNamespace

import pytest

from music.application.music_search import _submit_primary_provider


class _Status:
    ERROR = "error"


def _dependencies(submit):
    return SimpleNamespace(
        submit_with_context=submit,
        search_executor=object(),
        invoke_provider_outcome=object(),
        provider_outcome=lambda **kwargs: SimpleNamespace(**kwargs),
        provider_status=_Status,
    )


@pytest.mark.parametrize(
    ("submit", "error_type"),
    [
        (lambda *_args, **_kwargs: None, "ExecutorRejected"),
        (
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("closed")),
            "RuntimeError",
        ),
    ],
)
def test_primary_provider_submission_failure_becomes_error(
    submit,
    error_type,
):
    future = _submit_primary_provider(
        _dependencies(submit),
        "SoundCloud",
        lambda *_args: [],
        "artist title",
        5,
        None,
    )

    outcome = future.result()

    assert outcome.provider == "SoundCloud"
    assert outcome.status == _Status.ERROR
    assert outcome.error_type == error_type
    assert outcome.retryable is True


def test_primary_provider_submission_returns_accepted_future():
    from concurrent.futures import Future

    accepted = Future()
    future = _submit_primary_provider(
        _dependencies(lambda *_args, **_kwargs: accepted),
        "YouTube",
        lambda *_args: [],
        "artist title",
        5,
        None,
    )

    assert future is accepted
