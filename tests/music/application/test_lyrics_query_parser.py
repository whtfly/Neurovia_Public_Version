"""Regression tests for lyrics query planning."""

from types import SimpleNamespace

from music.application.lyrics_query_parser import extract_lyric_queries
from music.domain.models.search_deadline import SearchDeadline


def _completion_response(content: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


def test_extract_lyric_queries_keeps_concise_clue_without_model_call():
    calls = []

    def completion(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("concise clue must not invoke the classifier")

    result = extract_lyric_queries(
        "люблю тебя одну",
        client=object(),
        deadline=None,
        classifier_model="classifier",
        completion=completion,
        logger=SimpleNamespace(debug=lambda *_args, **_kwargs: None),
    )

    assert result == ["люблю тебя одну"]
    assert calls == []


def test_extract_lyric_queries_cleans_conversation_and_deduplicates_lines():
    calls = []

    def completion(*args, **kwargs):
        calls.append(kwargs)
        return _completion_response(
            "- я помню этот вечер!\n"
            "2. и снова дождь над городом\n"
            "я помню этот вечер"
        )

    result = extract_lyric_queries(
        "найди мне пожалуйста песню там я помню этот вечер и снова дождь над городом",
        client=object(),
        deadline=None,
        classifier_model="classifier",
        completion=completion,
        logger=SimpleNamespace(warning=lambda *_args, **_kwargs: None),
    )

    assert result == ["я помню этот вечер", "и снова дождь над городом"]
    assert len(calls) == 1
    assert calls[0]["model"] == "classifier"
    assert calls[0]["timeout"] == 10.0


def test_extract_lyric_queries_uses_raw_fallback_when_deadline_expired():
    calls = []

    def completion(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("expired deadline must not invoke the classifier")

    result = extract_lyric_queries(
        "найди пожалуйста песню где поется про летний дождь",
        client=object(),
        deadline=SearchDeadline(0.0),
        classifier_model="classifier",
        completion=completion,
        logger=SimpleNamespace(debug=lambda *_args, **_kwargs: None),
    )

    assert result == ["найди пожалуйста песню где поется про летний дождь"]
    assert calls == []

def test_extract_lyric_queries_preserves_raw_fallback_when_classifier_fails():
    warnings = []

    def completion(*_args, **_kwargs):
        raise TimeoutError("classifier deadline exceeded")

    result = extract_lyric_queries(
        "найди, пожалуйста, песню про ночной город и дождь",
        client=object(),
        deadline=None,
        classifier_model="classifier",
        completion=completion,
        logger=SimpleNamespace(
            debug=lambda *_args, **_kwargs: None,
            warning=lambda *args, **kwargs: warnings.append((args, kwargs)),
        ),
    )

    assert result == ["найди пожалуйста песню про ночной город и дождь"]
    assert len(warnings) == 1

