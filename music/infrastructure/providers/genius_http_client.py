"""Small bounded HTTP client for Genius API and public song pages."""

from __future__ import annotations

import html
import json
import math
import threading
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from time import monotonic, time
from urllib.parse import urlparse

import requests

from music.domain.text_normalization import normalize_text
from music.domain.verification import clean_genius_lyrics

API_BASE = "https://api.genius.com"
WEB_BASE = "https://genius.com"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3


class GeniusProviderError(requests.RequestException):
    """Typed HTTP/WAF error from Genius with retry metadata."""

    def __init__(
        self,
        message,
        *,
        status_code=None,
        error_type="GeniusHTTPError",
        retryable=False,
        retry_after=None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.retryable = retryable
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class GeniusSongResult:
    """Compact validated Genius song and lyric result."""

    title: str
    artist: str
    url: str
    lyrics: str


class _LyricsHTMLParser(HTMLParser):
    """Extract Genius lyrics containers while ignoring embedded UI and scripts."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._depth = 0
        self._capture_depth = None
        self._skip_depth = 0
        self._skip_tags = {"script", "style", "noscript"}
        self._void_tags = {"br", "img", "hr", "meta", "input", "link", "source", "area", "wbr"}
        self._parts = []
        self._fallback = []
        self._fallback_depth = 0

    @staticmethod
    def _has_class(attrs, name):
        classes = dict(attrs).get("class", "")
        return name in str(classes).split()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if self._skip_depth:
            if tag not in self._void_tags:
                self._skip_depth += 1
                self._depth += 1
            return
        if tag in self._skip_tags or attributes.get("data-exclude-from-selection") == "true":
            self._skip_depth = 1
            self._depth += 1
            return
        if attributes.get("data-lyrics-container") == "true" and self._capture_depth is None:
            self._capture_depth = self._depth + 1
        if self._has_class(attrs, "lyrics") and self._fallback_depth == 0:
            self._fallback_depth = 1
        elif self._fallback_depth and tag not in self._void_tags:
            self._fallback_depth += 1
        if tag in {"p", "div"}:
            if (
                self._capture_depth is not None
                and self._parts
                and not self._parts[-1].endswith("\n")
            ):
                self._parts.append("\n")
            elif (
                self._fallback_depth
                and self._fallback
                and not self._fallback[-1].endswith("\n")
            ):
                self._fallback.append("\n")
        if tag == "br":
            if self._capture_depth is not None:
                self._parts.append("\n")
            elif self._fallback_depth:
                self._fallback.append("\n")
        if tag not in self._void_tags:
            self._depth += 1

    def handle_endtag(self, tag):
        if tag in self._void_tags:
            return
        if self._skip_depth:
            self._skip_depth -= 1
            self._depth = max(0, self._depth - 1)
            return
        if self._capture_depth is not None and tag in {"p", "div"}:
            if self._parts and not self._parts[-1].endswith("\n"):
                self._parts.append("\n")
        if self._fallback_depth:
            if (
                tag in {"p", "div"}
                and self._fallback
                and not self._fallback[-1].endswith("\n")
            ):
                self._fallback.append("\n")
            self._fallback_depth -= 1
        self._depth = max(0, self._depth - 1)
        if self._capture_depth is not None and self._depth < self._capture_depth:
            self._capture_depth = None

    def handle_data(self, data):
        if self._skip_depth or not data:
            return
        if self._capture_depth is not None:
            self._parts.append(data)
        elif self._fallback_depth:
            self._fallback.append(data)

    def text(self):
        raw = "".join(self._parts).strip() or "".join(self._fallback).strip()
        return clean_genius_lyrics(html.unescape(raw))


class GeniusHttpClient:
    """Per-operation requests session with strict deadline and response bounds."""

    def __init__(
        self,
        token: str,
        *,
        timeout: float = 6.0,
        connect_timeout: float = 3.0,
        read_timeout: float = 6.0,
        deadline=None,
        cancel_event: threading.Event | None = None,
        session=None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Genius token is required")
        normalized_timeouts = {}
        for name, value in (
            ("timeout", timeout),
            ("connect_timeout", connect_timeout),
            ("read_timeout", read_timeout),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be finite and positive")
            try:
                normalized = float(value)
            except (OverflowError, ValueError) as exc:
                raise ValueError(f"{name} must be finite and positive") from exc
            if (
                not math.isfinite(normalized)
                or normalized <= 0
                or normalized > threading.TIMEOUT_MAX
            ):
                raise ValueError(f"{name} must be finite and positive")
            normalized_timeouts[name] = normalized
        if (
            not isinstance(max_response_bytes, int)
            or isinstance(max_response_bytes, bool)
            or not 1024 <= max_response_bytes <= MAX_RESPONSE_BYTES
        ):
            raise ValueError(
                f"max_response_bytes must be between 1024 and {MAX_RESPONSE_BYTES}"
            )
        self._token = token.strip()
        self._timeout = normalized_timeouts["timeout"]
        self._connect_timeout = normalized_timeouts["connect_timeout"]
        self._read_timeout = normalized_timeouts["read_timeout"]
        self._deadline = deadline if deadline is not None else monotonic() + self._timeout
        self._cancel_event = cancel_event
        self._max_response_bytes = int(max_response_bytes)
        self._session = session if session is not None else requests.Session()
        self._session.max_redirects = MAX_REDIRECTS
        self._session.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; Neurovia/1.0; +https://genius.com)",
            "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8",
        })
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        """Close the underlying HTTP session and release its connections."""
        if not self._closed:
            self._closed = True
            self._session.close()

    def _remaining(self, deadline=None):
        active = self._deadline if deadline is None else deadline
        if active is None:
            return self._timeout
        if hasattr(active, "remaining_seconds"):
            return active.remaining_seconds(now=monotonic())
        if isinstance(active, (int, float)) and not isinstance(active, bool):
            return float(active) - monotonic()
        raise TypeError("Unsupported Genius deadline")

    def _check_active(self, deadline=None, cancel_event=None):
        event = self._cancel_event if cancel_event is None else cancel_event
        if event is not None and event.is_set():
            raise GeniusProviderError("Genius request cancelled", error_type="SearchCancelled")
        remaining = self._remaining(deadline)
        if remaining <= 0:
            raise requests.Timeout("Genius deadline expired")
        return remaining

    @staticmethod
    def _retry_after(response):
        value = response.headers.get("Retry-After")
        if not value:
            return None
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                return max(0.0, (parsedate_to_datetime(value).timestamp() - time()))
            except Exception:
                return None

    @staticmethod
    def _cloudflare_body(body):
        lowered = body[:12000].casefold()
        return any(marker in lowered for marker in (
            "cf-chl", "just a moment", "attention required! | cloudflare",
            "cloudflare ray id", "checking your browser",
        ))

    def _request(self, url, *, params=None, api=False, deadline=None, cancel_event=None):
        remaining = self._check_active(deadline, cancel_event)
        if remaining <= 0.002:
            raise requests.Timeout("Genius deadline leaves no network budget")
        connect = min(self._connect_timeout, remaining * 0.35)
        read = min(self._read_timeout, remaining - connect - 1e-9)
        if connect <= 0 or read <= 0:
            raise requests.Timeout("Genius deadline leaves no network budget")
        headers = {"Authorization": f"Bearer {self._token}"} if api else {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8",
        }
        response = self._session.get(
            url,
            params=params,
            headers=headers,
            timeout=(connect, read),
            stream=True,
            allow_redirects=True,
        )
        try:
            status = response.status_code
            content_type = str(response.headers.get("Content-Type", "")).casefold()
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=4096):
                self._check_active(deadline, cancel_event)
                if not chunk:
                    continue
                total += len(chunk)
                if total > self._max_response_bytes:
                    raise GeniusProviderError("Genius response exceeded size limit", status_code=status, error_type="ResponseTooLarge")
                chunks.append(chunk)
            body = b"".join(chunks)
            decoded = body.decode(response.encoding or "utf-8", errors="replace")
            if status == 429:
                raise GeniusProviderError("Genius rate limit", status_code=429, error_type="RateLimited", retryable=True, retry_after=self._retry_after(response))
            if status in {403, 503} or self._cloudflare_body(decoded):
                raise GeniusProviderError(
                    "Genius access blocked by WAF",
                    status_code=status,
                    error_type="CloudflareChallenge" if self._cloudflare_body(decoded) else f"HTTP{status}",
                    retryable=True,
                    retry_after=self._retry_after(response),
                )
            if status >= 500:
                raise GeniusProviderError("Genius server error", status_code=status, error_type=f"HTTP{status}", retryable=True)
            if status >= 400:
                raise GeniusProviderError("Genius request rejected", status_code=status, error_type=f"HTTP{status}")
            if api and "json" not in content_type:
                raise GeniusProviderError("Genius API returned non-JSON content", status_code=status, error_type="InvalidContentType", retryable=True)
            if not api and not any(kind in content_type for kind in ("html", "json", "text/")):
                raise GeniusProviderError("Genius page returned unsupported content", status_code=status, error_type="InvalidContentType", retryable=True)
            self._check_active(deadline, cancel_event)
            if api:
                payload = self._decode_json(decoded, operation="API request")
                return payload.get("response", payload) if isinstance(payload, dict) else {}
            return decoded
        finally:
            response.close()

    @staticmethod
    def _decode_json(payload: str, *, operation: str):
        """Decode provider JSON and classify malformed successful responses as retryable."""
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise GeniusProviderError(
                f"Genius returned invalid JSON during {operation}",
                error_type="InvalidJSON",
                retryable=True,
            ) from exc

    def search_songs(
        self, query, per_page=5, *, deadline=None, cancel_event=None, **_kwargs
    ):
        """Search the authenticated Genius API within the caller's operation budget."""
        return self._request(
            f"{API_BASE}/search",
            params={"q": query, "per_page": per_page},
            api=True,
            deadline=deadline,
            cancel_event=cancel_event,
        )

    def _search_multi_response(
        self,
        query,
        per_page,
        *,
        deadline=None,
        cancel_event=None,
        operation,
    ):
        """Use public multi-search, falling back to authenticated song search on WAF rejection."""
        try:
            payload = self._request(
                f"{WEB_BASE}/api/search/multi",
                params={"q": query, "per_page": per_page},
                api=False,
                deadline=deadline,
                cancel_event=cancel_event,
            )
        except GeniusProviderError as exc:
            if (
                exc.status_code not in {403, 503}
                and str(exc.error_type).casefold()
                not in {"cloudflarechallenge", "wafblocked", "waf"}
            ):
                raise
            songs_response = self.search_songs(
                query,
                per_page=per_page,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            hits = (
                songs_response.get("hits", [])
                if isinstance(songs_response, dict)
                else []
            )
            return {"sections": [{"type": "song", "hits": hits}]}

        data = self._decode_json(payload, operation=operation)
        if not isinstance(data, dict):
            return {}
        response = data.get("response", data)
        return response if isinstance(response, dict) else {}

    def search_lyrics(
        self, query, per_page=10, *, deadline=None, cancel_event=None, **_kwargs
    ):
        """Search Genius lyrics sections within the caller's operation budget."""
        response = self._search_multi_response(
            query,
            per_page,
            deadline=deadline,
            cancel_event=cancel_event,
            operation="lyrics search",
        )
        sections = response.get("sections", [])
        return {"sections": sections} if isinstance(sections, list) else {}

    def search_all(
        self, query, per_page=5, *, deadline=None, cancel_event=None, **_kwargs
    ):
        """Return the public Genius multi-search response within the caller budget."""
        return self._search_multi_response(
            query,
            per_page,
            deadline=deadline,
            cancel_event=cancel_event,
            operation="multi search",
        )

    def artist_songs(
        self,
        artist_id,
        sort="popularity",
        per_page=10,
        page=1,
        *,
        deadline=None,
        cancel_event=None,
        **_kwargs,
    ):
        """Fetch one bounded page of songs within the caller's operation budget."""
        return self._request(
            f"{API_BASE}/artists/{int(artist_id)}/songs",
            params={"sort": sort, "per_page": per_page, "page": page},
            api=True,
            deadline=deadline,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _valid_song_url(url):
        parsed = urlparse(str(url or ""))
        return parsed.scheme == "https" and parsed.hostname in {"genius.com", "www.genius.com"} and parsed.path.endswith("-lyrics")

    def search_song(
        self,
        title,
        artist,
        *,
        url=None,
        deadline=None,
        cancel_event=None,
        **_kwargs,
    ):
        """Fetch lyrics only for a validated Genius song URL and identity."""
        if url and not self._valid_song_url(url):
            return None
        target_url = url if self._valid_song_url(url) else None
        if target_url is None:
            response = self.search_songs(
                f"{title} {artist}",
                per_page=5,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            hits = response.get("hits", []) if isinstance(response, dict) else []
            for hit in hits:
                song = hit.get("result") if isinstance(hit, dict) else None
                if not isinstance(song, dict):
                    continue
                primary = song.get("primary_artist") or {}
                if (
                    self._normalized_identity(song.get("title"))
                    == self._normalized_identity(title)
                    and self._normalized_identity(primary.get("name"))
                    == self._normalized_identity(artist)
                ):
                    target_url = song.get("url")
                    break
            if not self._valid_song_url(target_url):
                return None
        page = self._request(
            target_url,
            api=False,
            deadline=deadline,
            cancel_event=cancel_event,
        )
        parser = _LyricsHTMLParser()
        parser.feed(page)
        lyrics = parser.text()
        if not lyrics:
            return None
        return GeniusSongResult(
            title=str(title),
            artist=str(artist),
            url=str(target_url),
            lyrics=lyrics,
        )

    @staticmethod
    def _normalized_identity(value) -> str:
        tokens = normalize_text(value).split()
        for index, token in enumerate(tokens):
            if token in {"feat", "ft", "featuring"}:
                tokens = tokens[:index]
                break
        return " ".join(tokens)

    def fetch_song_lyrics(self, title, artist, *, url=None, **kwargs):
        """Compatibility method delegating to the validated song lookup."""
        return self.search_song(title, artist, url=url, **kwargs)
