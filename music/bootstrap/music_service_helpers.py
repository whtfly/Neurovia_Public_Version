"""Stateless compatibility helpers used by the modular MusicService runtime."""

from __future__ import annotations

import logging
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from music.domain.identity import parse_provider_track_title
from music.application.music_ranking import classify_music_version

logger = logging.getLogger("music.provider")


def normalise_provider_track_identity(candidate: dict) -> dict:
    """Recover explicit artist/title pairs embedded in provider titles."""
    item = dict(candidate)
    provider_artist = str(item.get("artist") or "").strip()
    if provider_artist and provider_artist.casefold() not in {
        "youtube",
        "soundcloud",
        "vk",
    }:
        return item
    provider_title = str(item.get("title") or "").strip()
    parsed_artist, parsed_title = parse_provider_track_title(provider_title)
    if parsed_artist and parsed_title:
        if provider_artist:
            item["provider_artist"] = item.get("artist")
        item["provider_title"] = provider_title
        item["artist"] = parsed_artist
        item["title"] = parsed_title
    return item


def clean_provider_query_part(value: str) -> str:
    """Remove Genius annotations while preserving meaningful title metadata."""
    cleaned = str(value or "")
    cleaned = re.sub(r"\[[^\]]*\]", " ", cleaned)
    cleaned = re.sub(
        r"\(\s*(?:prod\.?\s*[^)]*|official(?:\s+[^)]*)?|"
        r"lyrics?|lyric\s+video|remastered)\s*\)",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    return " ".join(cleaned.split())


def filter_unwanted_variants(results: list[dict], query: str) -> list[dict]:
    """Exclude unrequested alternate recordings while preserving originals."""
    requested_variant = classify_music_version(query)
    blocked_versions = {
        "cover",
        "remix",
        "live",
        "slowed",
        "slowed_reverb",
        "speed_up",
        "nightcore",
        "karaoke",
        "instrumental",
        "bass_boosted",
        "reverb",
        "8d",
    }
    filtered = []
    for item in results:
        version = classify_music_version(item.get("title"))
        if version in blocked_versions and version != requested_variant:
            logger.debug(
                "[MUSIC][FILTER][REJECTED] version=%s requested=%s title=%r",
                version,
                requested_variant or "original",
                item.get("title", "Без названия"),
            )
            continue
        filtered.append(item)
    return filtered


def acquire_provider_slot(
    semaphore: threading.BoundedSemaphore,
    cancel_event: threading.Event | None,
    timeout: float,
) -> bool:
    """Acquire a provider semaphore within a deadline and observe cancellation."""
    deadline = time.monotonic() + timeout
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if semaphore.acquire(timeout=min(0.25, remaining)):
            if cancel_event is not None and cancel_event.is_set():
                semaphore.release()
                return False
            return True


def canonical_music_fallback_url(item: dict) -> str:
    """Canonicalize provider URLs before deduplicating merged fallback results."""
    url = str(item.get("url") or "").strip()
    if not url:
        return ""

    track_id = str(item.get("track_id") or "").strip()
    if track_id and str(item.get("source") or "").casefold() == "youtube":
        return f"youtube:{track_id}"

    parsed = urlsplit(url)
    host = (parsed.hostname or "").casefold()
    path = parsed.path.rstrip("/")
    if host == "youtu.be":
        video_id = path.lstrip("/").split("/", maxsplit=1)[0]
        return f"youtube:{video_id}" if video_id else url
    if host in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
    }:
        video_id = parse_qs(parsed.query).get("v", [""])[0]
        if video_id:
            return f"youtube:{video_id}"
        for marker in ("shorts/", "embed/", "live/"):
            if marker in path:
                video_id = path.split(marker, maxsplit=1)[1].split("/", maxsplit=1)[0]
                return f"youtube:{video_id}" if video_id else url

    if host in {
        "soundcloud.com",
        "www.soundcloud.com",
        "m.soundcloud.com",
        "on.soundcloud.com",
    }:
        return f"soundcloud:{host}{path}".casefold()
    return f"{host}{path}".casefold() if host else url.casefold()
