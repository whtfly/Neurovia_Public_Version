"""Canonical and display metadata policies for provider music candidates.

This module is deliberately deterministic and has no I/O dependencies.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from music.domain.identity import parse_provider_track_title
from music.domain.text_normalization import normalize_match_text


_MIX_QUERY_PATTERN = re.compile(
    r"(?<!\w)(?:mix(?:es)?|set|playlist|compilation|"
    r"микс(?:ы|а|ов)?|сет(?:ы|а|ов)?|сборник(?:и|а|ов)?)(?!\w)",
    re.IGNORECASE,
)


def allows_extended_duration(query: object) -> bool:
    """Return whether a query explicitly requests a long-form mix, set, or compilation."""
    return bool(_MIX_QUERY_PATTERN.search(str(query or "")))


def parse_duration_seconds(value: object) -> float | None:
    """Parse finite positive provider duration seconds across numeric and MM:SS forms."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            duration = float(value)
        except OverflowError:
            return None
        return duration if math.isfinite(duration) and duration > 0 else None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if ":" in raw:
        parts = raw.split(":")
        if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
            return None
        try:
            numbers = [int(part) for part in parts]
        except (TypeError, ValueError, OverflowError):
            return None
        if len(numbers) == 2:
            minutes, seconds = numbers
            if seconds >= 60:
                return None
            total = float(minutes * 60 + seconds)
            return total if total > 0 else None
        hours, minutes, seconds = numbers
        if minutes >= 60 or seconds >= 60:
            return None
        total = float(hours * 3600 + minutes * 60 + seconds)
        return total if total > 0 else None
    try:
        duration = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


_AGGREGATOR_ARTISTS = {
    "bass boosted", "bassboosted", "lyrics", "lyrics video", "music",
    "phonk music", "russian lyrics", "trap nation", "unknown",
    "unknown artist", "various artists", "topic", "vevo",
    "неизвестный исполнитель", "неизвестный артист", "youtube", "soundcloud", "vk",
    "n a", "none", "null",
}
_NOISE_LABELS = {
    "без мата", "без цензуры", "текст песни", "текст", "lyrics",
    "lyric video", "official audio", "official video", "official music video",
    "audio", "video", "hq", "hd", "лучшее качество", "премьера",
    "visualizer", "visualiser", "music video", "full hd",
    "snippet", "сниппет", "preview", "превью", "full", "фулл",
    "клип", "clip", "shorts", "tiktok", "reupload",
    "bonus", "bonus track", "explicit", "clean", "clean version",
    "deluxe", "deluxe edition", "radio edit", "album version",
    "single version", "remaster", "remastered", "prod by",
}
_NOISE_WORDS = {
    "official", "audio", "video", "music", "lyrics", "lyric", "hd", "hq", "4k",
    "текст", "песни", "клип", "без", "мата", "цензуры", "премьера",
    "лучшее", "качество", "сниппет", "only", "version",
    "visualizer", "visualiser", "reupload", "snippet", "preview",
    "shorts", "tiktok", "clip",
}
_VERSION_LABELS = {
    "speed_up": "Speed Up",
    "slowed": "Slowed",
    "slowed_reverb": "Slowed & Reverb",
    "nightcore": "Nightcore",
    "remix": "Remix",
    "cover": "Cover",
    "live": "Live",
    "instrumental": "Instrumental",
    "acoustic": "Acoustic",
    "mashup": "Mashup",
    "karaoke": "Karaoke",
    "bass_boosted": "Bass Boosted",
    "reverb": "Reverb",
    "8d": "8D",
}
_VERSION_PATTERNS = (
    ("slowed_reverb", r"(?:slowed|слоуед|словед)[ _-]*(?:\+|and|&)\s*(?:reverb|реверб)|(?:slowed|слоуед)[ _-]+(?:reverb|реверб)"),
    ("speed_up", r"speed[ _-]*up|speedup|sped[ _-]*up|спид[ _-]*ап|спидап|ускоренн\w*"),
    ("slowed", r"slowed|slow\s+version|слоуед|словед|замедленн\w*"),
    ("nightcore", r"nightcore"),
    ("remix", r"remix|ремикс"),
    ("cover", r"cover|кавер"),
    ("live", r"live(?:\s+version|\s+performance)?|лайв|концертн\w*"),
    ("instrumental", r"instrumental|инструментал|минусовк\w*|минус\w*"),
    ("acoustic", r"acoustic|акустическ\w*"),
    ("mashup", r"mashup|мэшап"),
    ("karaoke", r"karaoke|караоке"),
    ("bass_boosted", r"bass\s*boost(?:ed)?|бас\s*буст|усиленн\w*\s+бас"),
    ("reverb", r"reverb|реверб"),
    ("8d", r"8d(?:\s+audio)?"),
)
_COLLABORATOR_SPLIT = re.compile(
    r"\s*(?:&|,|;|/|\+|×|\bfeat(?:uring)?\.?\s+|\bft\.?\s+|\bx\b)\s*",
    re.IGNORECASE,
)
_AUTHORITATIVE_ARTIST_SOURCES = frozenset(
    {
        "official_channel",
        "consensus",
        "candidate_pool",
        "lyrics_catalog",
        "lyrics_resolution",
        "title_llm",
        "catalog",
    }
)


@dataclass(frozen=True)
class SanitizedTrackMetadata:
    """Canonical identity and stable display fields for one provider track."""

    canonical_title: str
    canonical_artist: str | None
    display_title: str
    display_artist: str | None
    version_type: str
    version_label: str | None


def clean_artist_name(value: object) -> str | None:
    """Remove provider channel suffixes and reject known non-artist uploaders."""
    artist = " ".join(str(value or "").split()).strip(" -—|,")
    if not artist:
        return None
    raw_normalized = normalize_match_text(artist)
    if raw_normalized in _AGGREGATOR_ARTISTS:
        return None
    # Uploaders often append several channel labels (for example,
    # "Artist - Official Music"). Remove them iteratively, not as identity.
    suffix_pattern = re.compile(
        r"\s*[-—|]?\s*(?:topic|official|vevo|music|archive|records|recordings)\s*$",
        re.IGNORECASE,
    )
    while suffix_pattern.search(artist):
        artist = suffix_pattern.sub("", artist).strip(" -—|,")
    artist = re.sub(r"\s+(?:official|vevo)$", "", artist, flags=re.IGNORECASE)
    artist = re.sub(r"(?<=[A-Za-zА-Яа-яЁё0-9])vevo$", "", artist, flags=re.IGNORECASE)
    artist = artist.strip(" -—|,")
    normalized = normalize_match_text(artist)
    if not normalized or normalized in _AGGREGATOR_ARTISTS:
        return None
    if normalized.startswith(("lyrics ", "russian lyrics ", "bass boosted ")):
        return None
    return artist or None


def split_collaborator_artists(value: object) -> tuple[str, ...]:
    """Split common collaboration separators without returning empty names."""
    raw = str(value or "").strip()
    if not raw:
        return ()
    parts = _COLLABORATOR_SPLIT.split(raw)
    seen: set[str] = set()
    artists: list[str] = []
    for part in parts:
        cleaned = clean_artist_name(part)
        if not cleaned:
            continue
        key = normalize_match_text(cleaned)
        if key and key not in seen:
            seen.add(key)
            artists.append(cleaned)
    return tuple(artists)


def _version_from_label(label: str) -> str | None:
    normalized = normalize_match_text(label).replace("_", " ")
    for version_type, pattern in _VERSION_PATTERNS:
        if re.search(rf"(?<!\w)(?:{pattern})(?!\w)", normalized, re.IGNORECASE):
            return version_type
    return None


def _strip_long_quoted_suffix(title: str) -> str:
    """Remove long or truncated lyric/description snippets appended to upload titles."""
    trailing_labels = re.search(
        r"(?P<suffix>(?:\s*[([][^()\[\]]*[)\]])+)\s*$",
        title,
    )
    suffix = trailing_labels.group("suffix") if trailing_labels else ""
    title_without_labels = title[:trailing_labels.start()].rstrip() if suffix else title
    match = re.search(
        r"""(?P<prefix>.+?)\s+[«„“"'](?P<quote>.+?)[»“”"']\s*$""",
        title_without_labels,
    )
    if not match:
        return title
    quote = match.group("quote").strip()
    quoted_words = quote.split()
    is_truncated_snippet = quote.endswith(("...", "…")) and len(quoted_words) >= 2
    if not is_truncated_snippet and len(quoted_words) < 5 and len(quote) < 40:
        return title
    return f"{match.group('prefix').rstrip(' -—|:')}{suffix}"


def _strip_noise_labels(title: str) -> str:
    """Remove known upload annotations and credits while preserving versions."""
    cleaned = title
    trailing_version = re.search(r"\s*([([][^()\[\]]*[)\]])\s*$", cleaned)
    version_suffix = ""
    if trailing_version and _version_from_label(trailing_version.group(1)):
        version_suffix = trailing_version.group(1)
        cleaned = cleaned[:trailing_version.start()]
    cleaned = re.sub(
        r"\s*[([]\s*(?:feat(?:uring)?\.?|ft\.?|prod\.?)\s+[^)\]]*[)\]]",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    bracket_pattern = re.compile(r"\s*[([]([^()\[\]]*)[)\]]")
    trailing_noise = re.compile(
        r"\s+(?:[-—|:]\s*)?(?:official\s+(?:audio|video|music\s+video)|"
        r"lyrics?(?:\s+video)?|lyric\s+video|visuali[sz]er|лучшее\s+качество|"
        r"текст\s+песни|без\s+мата|премьера|snippet|сниппет|preview|превью|"
        r"клип|clip|full|фулл|shorts|tiktok(?:\s+[^()\[\]]*)?|reupload|only|version|"
        r"bonus(?:\s+track)?|explicit|clean(?:\s+version)?|deluxe(?:\s+edition)?|"
        r"radio\s+edit|album\s+version|single\s+version|remaster(?:ed)?|prod\s+by(?:\s+.*)?|"
        r"\bHQ\b|\bHD\b|\b4K\b)\s*$",
        flags=re.IGNORECASE,
    )
    changed = True
    while changed:
        previous = cleaned
        for match in list(bracket_pattern.finditer(cleaned)):
            label_text = match.group(1)
            if _version_from_label(label_text):
                continue
            normalized_label = normalize_match_text(label_text)
            label_words = set(normalized_label.split())
            has_year = bool(re.search(r"\b(?:19|20)\d{2}\b", normalized_label))
            label_without_year = normalize_match_text(
                re.sub(r"\b(?:19|20)\d{2}\b", " ", label_text)
            )
            words_without_year = set(label_without_year.split())
            if (
                normalized_label in _NOISE_LABELS
                or normalized_label.startswith(
                    (
                        "tiktok ",
                        "official audio ",
                        "official video ",
                        "official music video ",
                        "lyrics ",
                        "lyric video ",
                        "visualizer ",
                        "visualiser ",
                        "full hd ",
                        "prod by ",
                    )
                )
                or (label_words and label_words <= _NOISE_WORDS)
                or (
                    has_year
                    and (
                        label_without_year in _NOISE_LABELS
                        or (words_without_year and words_without_year <= _NOISE_WORDS)
                    )
                )
            ):
                cleaned = cleaned.replace(match.group(0), " ", 1)
        cleaned = trailing_noise.sub("", cleaned)
        cleaned = re.sub(
            r"\s+(?:feat\.?|ft\.?|featuring|prod\.?)\s+.*$",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        changed = cleaned != previous

    cleaned = f"{cleaned}{version_suffix}"
    return " ".join(cleaned.split()).strip(" -—|:,")


def _extract_version(title: str) -> tuple[str, str]:
    """Return base title and one normalized explicit recording-version label."""
    version_type: str | None = None
    base = title
    if normalize_match_text(title) in {"long live", "slowed"}:
        return title, "original_or_unspecified"
    for match in list(re.finditer(r"\s*[([]([^()\[\]]*)[)\]]", title)):
        detected = _version_from_label(match.group(1))
        if detected:
            version_type = detected
            base = base.replace(match.group(0), " ", 1)
    if version_type is None:
        for version, pattern in _VERSION_PATTERNS:
            match = re.search(
                rf"(?:\s*[-—:/]\s*|\s+)(?:{pattern})\s*$",
                base, flags=re.IGNORECASE,
            )
            if match and match.start() > 0:
                version_type = version
                base = base[:match.start()]
                break
    base = " ".join(base.split()).strip(" -—|:,")
    if not base:
        return title, "original_or_unspecified"
    return base, version_type or "original_or_unspecified"


def sanitize_track_metadata(
    title: object,
    artist: object = None,
    *,
    preserve_parsed_artist: bool = True,
) -> SanitizedTrackMetadata:
    """Build canonical identity and display metadata from provider fields."""
    raw_title = " ".join(str(title or "").split()).strip()
    raw_artist = clean_artist_name(artist)
    # Parse explicit artist/title wrappers before removing quoted suffixes:
    # on SoundCloud, the quoted part can itself be the real track title.
    parsed_artist, parsed_title = parse_provider_track_title(raw_title)
    if not (parsed_artist and parsed_title):
        raw_title = _strip_long_quoted_suffix(_strip_noise_labels(raw_title))
        parsed_artist, parsed_title = parse_provider_track_title(raw_title)
    parsed_artist_clean = clean_artist_name(parsed_artist)
    known_artist_keys = {
        normalize_match_text(value)
        for value in split_collaborator_artists(raw_artist)
    }
    parsed_artist_matches = bool(
        parsed_artist
        and (
            not parsed_artist_clean
            or not raw_artist
            or normalize_match_text(parsed_artist_clean).replace(" ", "")
            == normalize_match_text(raw_artist).replace(" ", "")
            or bool(
                known_artist_keys.intersection(
                    normalize_match_text(value)
                    for value in split_collaborator_artists(parsed_artist_clean)
                )
            )
        )
    )
    normalized_parsed_title = normalize_match_text(parsed_title)
    parsed_title_words = set(normalized_parsed_title.split())
    parsed_title_is_noise = bool(
        parsed_title
        and (
            normalized_parsed_title in _NOISE_LABELS
            or (parsed_title_words and parsed_title_words <= _NOISE_WORDS)
        )
    )
    if (
        parsed_artist
        and parsed_title
        and not parsed_title_is_noise
        and preserve_parsed_artist
        and parsed_artist_matches
    ):
        raw_title = parsed_title
        raw_artist = raw_artist or parsed_artist_clean
    title_without_noise = _strip_noise_labels(raw_title)
    stripped_quotes = _strip_long_quoted_suffix(title_without_noise)
    if stripped_quotes != title_without_noise:
        title_without_noise = _strip_noise_labels(stripped_quotes)
    canonical_title, version_type = _extract_version(title_without_noise)
    canonical_title = " ".join(canonical_title.split()).strip()
    if not canonical_title:
        canonical_title = title_without_noise or raw_title
    version_label = _VERSION_LABELS.get(version_type)
    display_title = (
        f"{canonical_title} ({version_label})"
        if version_label else canonical_title
    )
    return SanitizedTrackMetadata(
        canonical_title=canonical_title,
        canonical_artist=raw_artist,
        display_title=display_title,
        display_artist=raw_artist,
        version_type=version_type,
        version_label=version_label,
    )


def apply_sanitized_metadata(candidate: dict) -> dict:
    """Return a copy with backward-compatible title/artist and canonical fields."""
    if not isinstance(candidate, dict):
        return candidate
    item = dict(candidate)
    raw_title = item.get("provider_title") or item.get("title") or ""
    canonical_identity = item.get("_canonical_identity")
    authoritative_artist = None
    authoritative_title = None
    if isinstance(canonical_identity, dict):
        authoritative_title = str(canonical_identity.get("title") or "").strip() or None
        authoritative_artist = clean_artist_name(canonical_identity.get("artist"))
    if not authoritative_title and (
        item.get("_catalog_confirmed") is True or item.get("_lrclib_verified") is True
    ):
        existing_canonical_title = str(item.get("canonical_title") or "").strip()
        if existing_canonical_title:
            authoritative_title = existing_canonical_title
    if not authoritative_artist and (
        item.get("_catalog_confirmed") is True
        or item.get("_lrclib_verified") is True
        or item.get("artist_enriched_from") in _AUTHORITATIVE_ARTIST_SOURCES
    ):
        authoritative_artist = clean_artist_name(
            item.get("canonical_artist") or item.get("artist")
        )

    raw_artist = authoritative_artist or item.get("raw_artist") or item.get("artist")
    provider_metadata = sanitize_track_metadata(raw_title, raw_artist)
    if authoritative_title:
        canonical_title = sanitize_track_metadata(
            authoritative_title,
            authoritative_artist or raw_artist,
            preserve_parsed_artist=False,
        ).canonical_title
    else:
        canonical_title = provider_metadata.canonical_title
    canonical_artist = authoritative_artist or provider_metadata.canonical_artist

    item.setdefault("provider_title", str(raw_title or ""))
    if raw_artist and not item.get("raw_artist"):
        item["raw_artist"] = raw_artist
    else:
        item.setdefault("raw_artist", raw_artist)
    item["canonical_title"] = canonical_title
    item["canonical_artist"] = canonical_artist
    item["display_artist"] = canonical_artist
    existing_version = item.get("version_type")
    item["version_type"] = (
        existing_version
        if existing_version not in (None, "", "original_or_unspecified")
        else provider_metadata.version_type
    )
    item["version_label"] = _VERSION_LABELS.get(item["version_type"])
    if item["version_label"]:
        item["display_title"] = (
            canonical_title
            if item["version_label"].casefold() in canonical_title.casefold()
            else f"{canonical_title} ({item['version_label']})"
        )
    else:
        item["display_title"] = canonical_title
    item["title"] = item["display_title"]
    item["artist"] = item["display_artist"]
    return item


def is_garbage_or_aggregator_artist(value: object) -> bool:
    """Return whether an artist value is an uploader/aggregator rather than identity."""
    return clean_artist_name(value) is None


def normalize_soundcloud_search_query(
    artist: object,
    title: object,
) -> tuple[str, ...]:
    """Build SoundCloud-friendly queries with collaboration separators removed."""
    artists = split_collaborator_artists(artist)
    metadata = sanitize_track_metadata(title, preserve_parsed_artist=False)
    if not metadata.canonical_title:
        return ()
    queries: list[str] = []
    if artists:
        queries.append(" ".join((artists[0], metadata.canonical_title)))
        if len(artists) > 1:
            queries.append(" ".join((*artists, metadata.canonical_title)))
    queries.append(metadata.canonical_title)
    return tuple(dict.fromkeys(" ".join(query.split()) for query in queries if query))
