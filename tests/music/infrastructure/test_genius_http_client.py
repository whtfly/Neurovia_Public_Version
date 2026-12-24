from __future__ import annotations

import json
import threading

import pytest
import requests

from music.infrastructure.providers.genius_http_client import (
    GeniusHttpClient,
    GeniusProviderError,
    MAX_RESPONSE_BYTES,
)


class FakeResponse:
    def __init__(
        self,
        body: bytes,
        *,
        status_code: int = 200,
        content_type: str = "application/json",
        headers: dict | None = None,
    ):
        self.body = body
        self.status_code = status_code
        self.headers = {"Content-Type": content_type, **(headers or {})}
        self.encoding = "utf-8"
        self.closed = False

    def iter_content(self, chunk_size=16384):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset : offset + chunk_size]

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.headers = {}
        self.max_redirects = None
        self.calls = []
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    def close(self):
        self.closed = True


def test_genius_client_uses_api_token_only_for_api_requests():
    api = FakeResponse(
        json.dumps({"response": {"hits": []}}).encode(),
        content_type="application/json",
    )
    page = FakeResponse(
        b'<div data-lyrics-container="true"><p>Hello world</p></div>',
        content_type="text/html",
    )
    session = FakeSession(api, page)
    client = GeniusHttpClient("secret-token", session=session)

    assert client.search_songs("artist song") == {"hits": []}
    song = client.fetch_song_lyrics(
        "Song",
        "Artist",
        url="https://genius.com/artist-song-lyrics",
    )

    assert song is not None
    assert song.lyrics == "Hello world"
    assert session.calls[0][1]["headers"]["Authorization"] == "Bearer secret-token"
    assert "Authorization" not in session.calls[1][1]["headers"]
    assert session.max_redirects == 3
    client.close()
    assert session.closed


def test_genius_client_extracts_multi_search_sections():
    payload = {
        "response": {
            "sections": [
                {"type": "song", "hits": [{"result": {"title": "Track"}}]},
                {"type": "artist", "hits": []},
            ]
        }
    }
    session = FakeSession(
        FakeResponse(json.dumps(payload).encode(), content_type="application/json")
    )
    client = GeniusHttpClient("token", session=session)

    assert client.search_lyrics("Track") == {"sections": payload["response"]["sections"]}
    assert session.calls[0][0].endswith("/api/search/multi")


@pytest.mark.parametrize("method", ["search_lyrics", "search_all"])
@pytest.mark.parametrize(
    "status_code,blocked_body",
    [
        (403, b"<html>Access denied</html>"),
        (503, b"<html>Service unavailable</html>"),
        (200, b"<html>Just a moment... cloudflare ray id</html>"),
    ],
)
def test_genius_multi_search_falls_back_to_official_song_api_on_waf_rejection(
    method,
    status_code,
    blocked_body,
):
    hits = [
        {
            "result": {
                "title": "Track",
                "primary_artist": {"name": "Artist"},
                "url": "https://genius.com/artist-track-lyrics",
            }
        }
    ]
    session = FakeSession(
        FakeResponse(
            blocked_body,
            status_code=status_code,
            content_type="text/html",
        ),
        FakeResponse(
            json.dumps({"response": {"hits": hits}}).encode(),
            content_type="application/json",
        ),
    )
    client = GeniusHttpClient("token", session=session)

    result = getattr(client, method)("Artist Track", per_page=7)

    assert result == {"sections": [{"type": "song", "hits": hits}]}
    assert len(session.calls) == 2
    assert session.calls[0][0].endswith("/api/search/multi")
    assert session.calls[1][0].endswith("/search")
    assert session.calls[1][1]["params"] == {"q": "Artist Track", "per_page": 7}
    assert session.calls[1][1]["headers"]["Authorization"] == "Bearer token"


def test_genius_multi_search_does_not_fallback_for_non_waf_provider_errors():
    session = FakeSession(
        FakeResponse(
            b'{"error":"rate limit"}',
            status_code=429,
            headers={"Retry-After": "5"},
        )
    )
    client = GeniusHttpClient("token", session=session)

    with pytest.raises(GeniusProviderError) as caught:
        client.search_lyrics("Artist Track")

    assert caught.value.status_code == 429
    assert len(session.calls) == 1


def test_genius_rate_limit_exposes_retry_after():
    session = FakeSession(
        FakeResponse(
            b'{"error":"rate limit"}',
            status_code=429,
            headers={"Retry-After": "7"},
        )
    )
    client = GeniusHttpClient("token", session=session)

    with pytest.raises(GeniusProviderError) as caught:
        client.search_songs("query")

    assert caught.value.status_code == 429
    assert caught.value.error_type == "RateLimited"
    assert caught.value.retryable is True
    assert caught.value.retry_after == 7.0


def test_genius_cloudflare_challenge_is_classified_as_retryable():
    session = FakeSession(
        FakeResponse(
            b"<html>Just a moment... cloudflare ray id</html>",
            status_code=403,
            content_type="text/html",
        )
    )
    client = GeniusHttpClient("token", session=session)

    with pytest.raises(GeniusProviderError) as caught:
        client.search_songs("query")

    assert caught.value.error_type == "CloudflareChallenge"
    assert caught.value.retryable is True


def test_genius_response_size_is_bounded():
    session = FakeSession(
        FakeResponse(b"x" * 2048, content_type="application/json")
    )
    client = GeniusHttpClient("token", session=session, max_response_bytes=1024)

    with pytest.raises(GeniusProviderError) as caught:
        client.search_songs("query")

    assert caught.value.error_type == "ResponseTooLarge"


def test_genius_client_honours_cancellation_before_network_request():
    cancelled = threading.Event()
    cancelled.set()
    session = FakeSession()
    client = GeniusHttpClient("token", session=session, cancel_event=cancelled)

    with pytest.raises(GeniusProviderError) as caught:
        client.search_songs("query")

    assert caught.value.error_type == "SearchCancelled"
    assert session.calls == []


def test_genius_client_rejects_non_genius_song_urls():
    session = FakeSession()
    client = GeniusHttpClient("token", session=session)

    assert client.fetch_song_lyrics(
        "Song", "Artist", url="https://example.com/song-lyrics"
    ) is None
    assert session.calls == []



def test_genius_client_enforces_one_total_deadline_across_response_chunks(monkeypatch):
    import music.infrastructure.providers.genius_http_client as genius_module

    now = [100.0]

    class SlowResponse(FakeResponse):
        def iter_content(self, chunk_size=16384):
            yield b'{"response":'
            now[0] += 7.0
            yield b'{"hits":[]}}'

    session = FakeSession(SlowResponse(b"", content_type="application/json"))
    monkeypatch.setattr(genius_module, "monotonic", lambda: now[0])
    client = GeniusHttpClient(
        "token",
        timeout=6.0,
        connect_timeout=1.0,
        read_timeout=6.0,
        session=session,
    )

    with pytest.raises(requests.Timeout):
        client.search_songs("query")

    assert session.responses == []


def test_genius_client_caps_socket_timeouts_to_remaining_deadline(monkeypatch):
    import music.infrastructure.providers.genius_http_client as genius_module

    monkeypatch.setattr(genius_module, "monotonic", lambda: 100.0)
    session = FakeSession(
        FakeResponse(b'{"response":{"hits":[]}}', content_type="application/json")
    )
    client = GeniusHttpClient(
        "token",
        deadline=100.2,
        connect_timeout=1.0,
        read_timeout=6.0,
        session=session,
    )

    client.search_songs("query")

    connect_timeout, read_timeout = session.calls[0][1]["timeout"]
    assert connect_timeout == pytest.approx(0.07)
    assert read_timeout == pytest.approx(0.13)
    assert connect_timeout + read_timeout <= 0.2


def test_genius_client_skips_network_when_deadline_is_too_short(monkeypatch):
    import music.infrastructure.providers.genius_http_client as genius_module

    monkeypatch.setattr(genius_module, "monotonic", lambda: 100.0)
    session = FakeSession()
    client = GeniusHttpClient("token", deadline=100.001, session=session)

    with pytest.raises(requests.Timeout):
        client.search_songs("query")

    assert session.calls == []


def test_genius_html_parser_ignores_closing_void_tags_inside_excluded_content():
    from music.infrastructure.providers.genius_http_client import _LyricsHTMLParser

    parser = _LyricsHTMLParser()
    parser.feed(
        '<script><img></img><div data-lyrics-container="true">hidden</div></script>'
        '<div class="lyrics">visible<img></img><div> nested </div>tail</div>'
    )

    assert parser.text() == "visible\nnested\ntail"


@pytest.mark.parametrize(
    "value",
    [True, 0, -1, float("nan"), float("inf"), "1", 10**1000, 1e100],
)
def test_genius_client_rejects_invalid_timeouts(value):
    with pytest.raises(ValueError, match="finite and positive"):
        GeniusHttpClient("test-token", timeout=value)


def test_genius_client_rejects_response_limit_above_hard_cap():
    with pytest.raises(ValueError, match="max_response_bytes"):
        GeniusHttpClient(
            "test-token",
            max_response_bytes=MAX_RESPONSE_BYTES + 1,
        )


def test_genius_per_call_deadline_overrides_client_default(monkeypatch):
    import music.infrastructure.providers.genius_http_client as genius_module

    monkeypatch.setattr(genius_module, "monotonic", lambda: 100.0)
    session = FakeSession(
        FakeResponse(b'{"response":{"hits":[]}}', content_type="application/json")
    )
    client = GeniusHttpClient("token", deadline=200.0, session=session)

    assert client.search_songs("query", deadline=100.01) == {"hits": []}

    connect_timeout, read_timeout = session.calls[0][1]["timeout"]
    assert connect_timeout + read_timeout <= 0.01


def test_genius_per_call_cancellation_is_forwarded_to_transport():
    cancelled = threading.Event()
    session = FakeSession()
    client = GeniusHttpClient("token", session=session)
    cancelled.set()

    with pytest.raises(GeniusProviderError) as caught:
        client.search_all("query", cancel_event=cancelled)

    assert caught.value.error_type == "SearchCancelled"
    assert session.calls == []


@pytest.mark.parametrize("method", ["search_lyrics", "search_all", "search_songs"])
def test_genius_malformed_success_payload_is_retryable(method):
    session = FakeSession(
        FakeResponse(
            b"<html>temporary gateway page</html>",
            content_type="application/json",
        )
    )
    client = GeniusHttpClient("token", session=session)

    with pytest.raises(GeniusProviderError) as caught:
        getattr(client, method)("query")

    assert caught.value.error_type == "InvalidJSON"
    assert caught.value.retryable is True


def test_genius_empty_song_url_falls_back_to_normalized_identity_search():
    search_payload = {
        "response": {
            "hits": [
                {
                    "result": {
                        "title": "Song!",
                        "primary_artist": {"name": "Artist."},
                        "url": "https://genius.com/artist-song-lyrics",
                    }
                }
            ]
        }
    }
    session = FakeSession(
        FakeResponse(json.dumps(search_payload).encode()),
        FakeResponse(
            b'<div data-lyrics-container="true">Verified lyrics</div>',
            content_type="text/html",
        ),
    )
    client = GeniusHttpClient("token", session=session)

    result = client.search_song("Song (feat. Guest)", "Artist", url="")

    assert result is not None
    assert result.lyrics == "Verified lyrics"
    assert len(session.calls) == 2
