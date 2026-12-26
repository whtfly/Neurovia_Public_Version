"""Consensus extraction and false-positive guards for lyric-based audio search.

This module contains pure application logic only: it does not perform network,
database, provider, or Telegram operations.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher

from music.domain.metadata_sanitizer import clean_artist_name, sanitize_track_metadata
from music.domain.text_normalization import normalize_match_text, transliterate_words


_VERSION_MARKERS = (
    "remix",
    "speed up",
    "sped up",
    "slowed",
    "slowed reverb",
    "nightcore",
    "cover",
    "karaoke",
    "instrumental",
    "live",
    "bass boosted",
    "reverb",
    "8d",
    "8d audio",
    "parody",
    "mashup",
    "acoustic",
)
_UPLOAD_SUFFIXES = (
    "official audio", "official video", "official music video", "audio",
    "video", "lyrics", "lyric video", "ремикс", "remix", "speed up",
    "sped up", "speed_up", "sped_up", "slowed reverb", "slowed_reverb",
    "slowed", "nightcore", "karaoke", "cover", "instrumental", "live",
    "bass boosted", "bass_boosted", "reverb", "8d audio", "8d_audio", "8d",
    "parody", "mashup", "acoustic", "акустика", "visualizer", "visualiser", "текст", "клип",
    "snippet", "сниппет", "preview", "превью", "full", "фулл",
)
_GARBAGE_TITLES = {
    "без названия", "unknown", "unknown track", "track", "music", "музыка",
    "песня", "untitled", "n a", "none", "null",
}


@dataclass(frozen=True)
class ConsensusTrackIdentity:
    """Dominant provider-independent identity inferred from unique uploads."""

    title: str
    artist: str | None
    votes: int
    uploaders: int
    providers: int
    clean_original_count: int
    provider_names: tuple[str, ...] = ()
    unique_candidates: int = 0


def classify_music_version(raw_title: object) -> bool:
    """Return whether a provider title explicitly identifies a non-original version."""
    raw = str(raw_title or "")
    normalized = normalize_match_text(raw).replace("_", " ")
    if not normalized or normalized in {"long live", "slowed"}:
        return False

    for marker in _VERSION_MARKERS:
        normalized_marker = normalize_match_text(marker).replace("_", " ")
        if (
            normalized.endswith(" " + normalized_marker)
            and len(normalized) > len(normalized_marker) + 1
        ):
            return True

    labels = re.findall(r"\(([^()]*)\)|\[([^\]]*)\]", raw)
    for first, second in labels:
        label = normalize_match_text(first or second).replace("_", " ")
        if any(
            label == normalize_match_text(marker).replace("_", " ")
            or label.endswith(" " + normalize_match_text(marker).replace("_", " "))
            for marker in _VERSION_MARKERS
        ):
            return True
    return False


def _canonical_url(value: object) -> str:
    """Canonicalize provider URLs without importing infrastructure URL adapters."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    match = re.match(
        r"^(?P<scheme>https?)://(?P<host>[^/?#]+)(?P<path>[^?#]*)"
        r"(?:\?(?P<query>[^#]*))?(?:#.*)?$",
        raw,
        flags=re.IGNORECASE,
    )
    if match is None:
        return raw.casefold().rstrip("/")

    scheme = match.group("scheme").casefold()
    host = match.group("host").casefold()
    path = match.group("path").rstrip("/")
    query_items = []
    for component in (match.group("query") or "").split("&"):
        if not component:
            continue
        key, separator, item = component.partition("=")
        normalized_key = key.casefold()
        if normalized_key.startswith("utm_") or normalized_key in {
            "si", "feature", "fbclid"
        }:
            continue
        query_items.append((key, item if separator else ""))

    youtube_hosts = {
        "www.youtube.com", "youtube.com", "m.youtube.com",
        "music.youtube.com", "www.youtube-nocookie.com", "youtube-nocookie.com",
    }
    video_id = ""
    if host in youtube_hosts:
        video_id = next(
            (item for key, item in query_items if key.casefold() == "v"),
            "",
        )
        if not video_id:
            video_match = re.match(r"^/(?:shorts|embed|live)/([^/]+)", path)
            if video_match:
                video_id = video_match.group(1)
    elif host == "youtu.be":
        video_id = path.strip("/").split("/", 1)[0]
    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"

    query = "&".join(
        f"{key}={item}" if item else key
        for key, item in query_items
    )
    suffix = f"?{query}" if query else ""
    return f"{scheme}://{host}{path}{suffix}"


def canonicalize_track_url(value: object) -> str:
    """Expose canonical URL identity to the search orchestrator for safe merging."""
    return _canonical_url(value)


def _provider(candidate: dict) -> str:
    source = str(candidate.get("source") or "").casefold()
    url = str(candidate.get("url") or "").casefold()
    if "soundcloud" in source or "soundcloud.com" in url:
        return "SoundCloud"
    if "youtube" in source or "youtu.be" in url or "youtube.com" in url:
        return "YouTube"
    return "Unknown"


def _clean_title(raw_title: object) -> tuple[str | None, str]:
    metadata = sanitize_track_metadata(raw_title)
    title = metadata.canonical_title.strip()
    if len(title) < 2 or normalize_match_text(title) in _GARBAGE_TITLES:
        return metadata.canonical_artist, ""
    return metadata.canonical_artist, title


def _group_key(title: str) -> str:
    normalized = normalize_match_text(title)
    if len(normalized) >= 4:
        return transliterate_words(normalized, min_token_length=4)
    return normalized


def _topic_artist(candidate: dict) -> str | None:
    channel = str(candidate.get("channel") or candidate.get("uploader") or "").strip()
    raw_artist = re.sub(
        r"\s*[-—|]\s*Topic\s*$", "", channel, flags=re.IGNORECASE
    )
    return clean_artist_name(raw_artist) if raw_artist != channel else None


def _artist_key(artist: str) -> str:
    normalized = normalize_match_text(artist)
    return transliterate_words(normalized, min_token_length=4) if len(normalized) >= 4 else normalized


def _clean_candidate_title(candidate: dict) -> tuple[str | None, str]:
    raw_title = candidate.get("provider_title") or candidate.get("title") or ""
    trusted_artist = (
        candidate.get("canonical_artist")
        or candidate.get("artist")
        if candidate.get("artist_verified") is True or candidate.get("_catalog_confirmed")
        else None
    )
    metadata = sanitize_track_metadata(raw_title, trusted_artist)
    artist = metadata.canonical_artist or _topic_artist(candidate)
    return artist, metadata.canonical_title


def is_literal_lyric_query_title(candidate: dict | object, query: str) -> bool:
    """Detect provider uploads whose displayed title is just the user's lyric line."""
    if not isinstance(candidate, dict):
        candidate = {"title": str(candidate or "")}
    raw_title = candidate.get("provider_title") or candidate.get("title") or ""
    artist, title = _clean_title(raw_title)
    if artist:
        title = re.sub(
            rf"^{re.escape(artist)}\s+[-—–|]\s+",
            "",
            str(raw_title),
            flags=re.IGNORECASE,
        )
        _, title = _clean_title(title)
    normalized_title = normalize_match_text(title)
    normalized_query = normalize_match_text(query)
    query_tokens = set(normalized_query.split())
    title_tokens = set(normalized_title.split())
    if not normalized_title or not normalized_query:
        return False
    if normalized_title == normalized_query:
        return True
    shared = len(query_tokens & title_tokens)
    if shared >= 4 and query_tokens and title_tokens:
        overlap = min(shared / len(query_tokens), shared / len(title_tokens))
        if overlap >= 0.80:
            return True
    if SequenceMatcher(None, normalized_title, normalized_query).ratio() >= 0.85:
        return True
    return (
        len(normalized_title) >= 18
        and shared >= 4
        and (
            normalized_title in normalized_query
            or normalized_query in normalized_title
        )
    )


def is_literal_lyric_singleton(results: list[dict], query: str) -> bool:
    """Reject one unconfirmed upload that merely repeats a long lyric query."""
    if len(results) != 1 or len(normalize_match_text(query).split()) < 4:
        return False
    candidate = results[0]
    if not isinstance(candidate, dict) or candidate.get("_catalog_confirmed"):
        return False
    return is_literal_lyric_query_title(candidate, query)


def extract_consensus_track_identity(
    raw_results: list[dict],
    query: str,
) -> ConsensusTrackIdentity | None:
    """Extract a dominant title from independent provider uploads.

    URLs are canonicalized and deduplicated before voting. Versioned uploads
    contribute evidence for the base identity but only clean recordings count
    toward the clean-original threshold.
    """
    if not isinstance(raw_results, list) or not raw_results:
        return None

    unique: list[dict] = []
    seen_urls: set[str] = set()
    unique_raw_count = 0
    for candidate in raw_results:
        if not isinstance(candidate, dict):
            continue
        url = _canonical_url(candidate.get("url"))
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        unique_raw_count += 1
        if is_literal_lyric_query_title(candidate, query):
            continue
        artist, title = _clean_candidate_title(candidate)
        if not title:
            continue
        item = dict(candidate)
        item["_consensus_artist"] = artist
        item["_consensus_title"] = title
        item["_consensus_key"] = _group_key(title)
        item["_consensus_provider"] = _provider(candidate)
        item["_consensus_clean"] = not classify_music_version(
            candidate.get("provider_title") or candidate.get("title") or ""
        )
        item["_consensus_url"] = url
        unique.append(item)

    if not unique:
        return None

    groups: dict[str, list[dict]] = defaultdict(list)
    for item in unique:
        groups[item["_consensus_key"]].append(item)
    ranked = sorted(
        groups.values(),
        key=lambda group: (
            len({
                item["_consensus_provider"] for item in group
                if item["_consensus_provider"] in {"YouTube", "SoundCloud"}
            }),
            len(group),
            sum(bool(item["_consensus_clean"]) for item in group),
        ),
        reverse=True,
    )
    leader = ranked[0]
    score = (
        len({
            item["_consensus_provider"] for item in leader
            if item["_consensus_provider"] in {"YouTube", "SoundCloud"}
        }),
        len(leader),
        sum(bool(item["_consensus_clean"]) for item in leader),
    )
    if len(ranked) > 1:
        runner_up = ranked[1]
        runner_score = (
            len({
                item["_consensus_provider"] for item in runner_up
                if item["_consensus_provider"] in {"YouTube", "SoundCloud"}
            }),
            len(runner_up),
            sum(bool(item["_consensus_clean"]) for item in runner_up),
        )
        if score == runner_score:
            return None

    votes = len(leader)
    uploaders = len({
        (
            item["_consensus_provider"],
            normalize_match_text(item.get("uploader") or item.get("channel") or "unknown"),
        )
        for item in leader
    })
    provider_names = tuple(sorted({
        item["_consensus_provider"]
        for item in leader
        if item["_consensus_provider"] in {"YouTube", "SoundCloud"}
    }))
    providers = len(provider_names)
    if not (
        (votes >= 3 and uploaders >= 2)
        or (votes >= 2 and providers >= 2)
        or (votes >= 2 and uploaders >= 2 and unique_raw_count <= 4)
    ):
        return None

    title_counts = Counter(
        normalize_match_text(item["_consensus_title"])
        for item in leader
    )
    title = max(
        leader,
        key=lambda item: (
            title_counts[normalize_match_text(item["_consensus_title"])],
            bool(item["_consensus_clean"]),
            len(str(item["_consensus_title"])),
        ),
    )["_consensus_title"]

    artist_votes: dict[str, list[str]] = defaultdict(list)
    topic_artists: list[str] = []
    for item in leader:
        artist = clean_artist_name(item.get("_consensus_artist"))
        if not artist:
            continue
        key = _artist_key(artist)
        artist_votes[key].append(artist)
        if _topic_artist(item):
            topic_artists.append(artist)
    artist = None
    if artist_votes:
        ranked_artists = sorted(
            artist_votes.values(), key=lambda values: len(values), reverse=True
        )
        if len(ranked_artists[0]) >= 2:
            artist = Counter(ranked_artists[0]).most_common(1)[0][0]
        elif len(ranked_artists) == 1 and (
            topic_artists
            or any(
                item.get("_catalog_confirmed")
                or item.get("artist_verified") is True
                or str(item.get("identity_status") or "").casefold() == "confirmed"
                for item in leader
            )
        ):
            artist = ranked_artists[0][0]

    clean_count = sum(bool(item["_consensus_clean"]) for item in leader)
    return ConsensusTrackIdentity(
        title=str(title),
        artist=artist,
        votes=votes,
        uploaders=uploaders,
        providers=providers,
        clean_original_count=clean_count,
        provider_names=provider_names,
        unique_candidates=unique_raw_count,
    )
