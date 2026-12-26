"""Pure URL policy for supported direct music-provider links."""

from __future__ import annotations

import re


_ALLOWED_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "soundcloud.com",
        "m.soundcloud.com",
        "on.soundcloud.com",
    }
)
_URL_PATTERN = re.compile(
    r"(?P<scheme>https?)://(?P<authority>[^/?#]+)"
    r"(?P<path>/[^?#]*)?(?:\?(?P<query>[^#]*))?(?:#.*)?$",
    re.IGNORECASE,
)
_URL_IN_TEXT_PATTERN = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)


def parse_direct_music_url(value: str) -> tuple[str, str] | None:
    """Extract exactly one URL when its scheme and hostname are allow-listed."""
    if not isinstance(value, str):
        return None
    matches = list(_URL_IN_TEXT_PATTERN.finditer(value))
    if not matches:
        return None
    if len(matches) != 1:
        return None
    url = matches[0].group(0).rstrip(".,!?;:)]}")
    match = _URL_PATTERN.fullmatch(url)
    if match is None:
        return None
    authority = match.group("authority")
    if "@" in authority:
        return None
    hostname = authority.casefold()
    if hostname not in _ALLOWED_HOSTS:
        return None
    provider = "SoundCloud" if "soundcloud.com" in hostname else "YouTube"
    return url, provider


def is_allowed_direct_music_url(url: str, source: str | None = None) -> bool:
    """Validate one complete URL without accepting suffix or credential tricks."""
    parsed = parse_direct_music_url(url)
    if parsed is None or not parsed[0] or parsed[0] != url:
        return False
    return source is None or parsed[1] == source


def is_direct_music_playlist_url(url: str, provider: str) -> bool:
    """Recognize playlist-only URLs without rejecting a video in a playlist."""
    match = _URL_PATTERN.fullmatch(url)
    if match is None:
        return False
    path = (match.group("path") or "").casefold()
    query_values: dict[str, list[str]] = {}
    for pair in (match.group("query") or "").split("&"):
        if not pair:
            continue
        key, separator, value = pair.partition("=")
        query_values.setdefault(key.casefold(), []).append(value if separator else "")
    if provider == "YouTube":
        hostname = match.group("authority").casefold()
        is_short_video = hostname == "youtu.be" and bool(path.strip("/"))
        return path.rstrip("/").endswith("/playlist") or (
            "list" in query_values
            and not any(query_values.get("v", ()))
            and not is_short_video
        )
    return provider == "SoundCloud" and "/sets/" in path
