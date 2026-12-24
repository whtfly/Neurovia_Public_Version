import sys
from types import SimpleNamespace

import music.infrastructure.providers.artist_popular_catalog as module
from music.infrastructure.providers.artist_popular_catalog import ArtistPopularTracksService


def test_default_ytmusic_client_uses_bounded_request_timeout(monkeypatch):
    class FakeSession:
        def request(self, *args, **kwargs):
            self.request_kwargs = kwargs

    session = FakeSession()
    monkeypatch.setattr(module.requests, "Session", lambda: session)

    class FakeYTMusic:
        def __init__(self, *, requests_session):
            self.session = requests_session

    monkeypatch.setitem(
        sys.modules,
        "ytmusicapi",
        SimpleNamespace(YTMusic=FakeYTMusic),
    )

    client, owned_session = ArtistPopularTracksService()._create_client()
    client.session.request("GET", "https://example.test")

    assert owned_session is session
    assert session.request_kwargs["timeout"] == (3.05, 10.0)


def test_default_ytmusic_session_is_closed_when_lookup_fails(monkeypatch):
    class FakeSession:
        closed = False

        def request(self, *args, **kwargs):
            return None

        def close(self):
            self.closed = True

    session = FakeSession()
    monkeypatch.setattr(module.requests, "Session", lambda: session)

    class FakeYTMusic:
        def __init__(self, *, requests_session):
            self.session = requests_session

        def search(self, *_args, **_kwargs):
            raise RuntimeError("temporary failure")

    monkeypatch.setitem(
        sys.modules,
        "ytmusicapi",
        SimpleNamespace(YTMusic=FakeYTMusic),
    )

    import pytest

    service = ArtistPopularTracksService()
    monkeypatch.setattr(
        service,
        "_fetch_itunes_tracks",
        lambda *_args, **_kwargs: (),
    )

    with pytest.raises(RuntimeError, match="temporary failure"):
        service.get_popular_tracks("Radiohead")

    assert session.closed
