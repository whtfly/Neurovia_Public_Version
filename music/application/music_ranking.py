"""Deterministic relevance and version scoring for music search results."""

from __future__ import annotations

import math
import re
from difflib import SequenceMatcher

from music.domain.text_normalization import normalize_match_text, transliterate_words
from music.domain.metadata_sanitizer import clean_artist_name, sanitize_track_metadata, split_collaborator_artists
from music.domain.identity_matching import evaluate_candidate_identity  # noqa: F401 - legacy ranking facade compatibility


_VERSION_MARKERS = (
    ("karaoke", ("karaoke", "караоке")),
    (
        "instrumental",
        ("instrumental", "инструментал", "минусовка", "минус версия", "минус"),
    ),
    (
        "cover",
        ("cover", "cover version", "cover by", "acoustic cover", "covered by", "кавер"),
    ),
    ("parody", ("parody version", "пародийная версия", "пародия версия")),
    ("remix", ("remix", "ремикс", "rework", "bootleg", "tiktok remix", "tiktok version", "phonk", "hardstyle")),
    ("nightcore", ("nightcore", "найткор")),
    (
        "slowed_reverb",
        (
            "slowed reverb",
            "slowed + reverb",
            "slowed and reverb",
            "слоуед реверб",
            "слоуед + реверб",
            "словед реверб",
        ),
    ),
    ("bass_boosted", ("bass boosted", "bass boost", "бас буст", "усиленный бас")),
    ("reverb", ("reverb", "реверб")),
    ("8d", ("8d",)),
    (
        "slowed",
        (
            "slowed",
            "slow version",
            "слоуед",
            "словед",
            "замедленная",
            "замедленный",
            "замедленное",
            "замедленные",
            "замедленную",
        ),
    ),
    (
        "speed_up",
        (
            "speed up",
            "sped up",
            "speedup",
            "спид ап",
            "спидап",
            "ускоренная",
            "ускоренный",
            "ускоренное",
            "ускоренные",
            "ускоренную",
            "ускоренной",
        ),
    ),
    (
        "live",
        (
            "live",
            "live version",
            "live performance",
            "live at",
            "live from",
            "лайв",
            "живой звук",
            "концертная версия",
        ),
    ),
    ("acoustic", ("acoustic version", "акустическая версия")),
    ("mashup", ("mashup", "мэшап")),
)

_OFFICIAL_MARKERS = ("official", "topic", "vevo", "records", "recordings")


def _normalize(value: object) -> str:
    return normalize_match_text(value)


def _tokens(value: object) -> set[str]:
    return {token for token in _normalize(value).split() if len(token) > 1}


def _similarity(expected: object, actual: object) -> float:
    expected_text = _normalize(expected)
    actual_text = _normalize(actual)
    if not expected_text or not actual_text:
        return 0.0
    expected_tokens = _tokens(expected_text)
    actual_tokens = _tokens(actual_text)
    shared_tokens = expected_tokens & actual_tokens
    token_precision = len(shared_tokens) / len(actual_tokens) if actual_tokens else 0.0
    token_recall = len(shared_tokens) / len(expected_tokens) if expected_tokens else 0.0
    token_f1 = (
        2 * token_precision * token_recall / (token_precision + token_recall)
        if token_precision + token_recall
        else 0.0
    )

    sequence = SequenceMatcher(None, expected_text, actual_text).ratio()
    expected_translit = transliterate_words(expected_text, min_token_length=3)
    actual_translit = transliterate_words(actual_text, min_token_length=3)
    translit_sequence = SequenceMatcher(
        None, expected_translit, actual_translit
    ).ratio()
    expected_translit_tokens = set(expected_translit.split())
    actual_translit_tokens = set(actual_translit.split())
    shared_translit_tokens = expected_translit_tokens & actual_translit_tokens
    translit_precision = (
        len(shared_translit_tokens) / len(actual_translit_tokens)
        if actual_translit_tokens
        else 0.0
    )
    translit_recall = (
        len(shared_translit_tokens) / len(expected_translit_tokens)
        if expected_translit_tokens
        else 0.0
    )
    translit_f1 = (
        2
        * translit_precision
        * translit_recall
        / (translit_precision + translit_recall)
        if translit_precision + translit_recall
        else 0.0
    )
    return max(token_f1, sequence, translit_sequence, translit_f1)


def classify_music_version(title: object) -> str:
    """Return a descriptive version label, or 'original_or_unspecified'."""
    raw_title = str(title or "")
    normalized = _normalize(re.sub(r"[_-]+", " ", raw_title))
    if re.search(
        r"[\(\[]\s*минус\s*[\)\]]",
        raw_title,
        flags=re.IGNORECASE,
    ):
        return "instrumental"
    if normalized.endswith(" минус") and not normalized.endswith(" на минус"):
        return "instrumental"
    if normalized in {"slowed", "long live"}:
        return "original_or_unspecified"
    if normalized.endswith(" parody") and normalized != "parody":
        return "parody"
    if normalized.endswith(" пародия") and normalized != "пародия":
        return "parody"
    trailing_upload_label = r"(?:official )?(?:audio|video|lyrics?)"
    if re.search(rf"(?<!\w)cover(?:\s+{trailing_upload_label})?$", normalized):
        return "cover"
    if re.search(rf"(?<!\w)live(?:\s+{trailing_upload_label})?$", normalized):
        return "live"
    for version, markers in _VERSION_MARKERS:
        for marker in markers:
            normalized_marker = _normalize(marker)
            if normalized_marker and re.search(
                rf"(?<!\w){re.escape(normalized_marker)}(?!\w)",
                normalized,
            ):
                return version
    # A trailing standalone "live" is a common upload label. Avoid treating
    # song titles such as "Live and Let Die" or "Alive" as concert recordings.
    if normalized.endswith(" live"):
        return "live"
    if normalized.endswith((" cover", " кавер")):
        return "cover"
    return "original_or_unspecified"


def _requested_version(query: object) -> str | None:
    return (
        classify_music_version(query)
        if classify_music_version(query) != "original_or_unspecified"
        else None
    )


def _positive_duration(value: object) -> float | None:
    """Return finite positive duration seconds, excluding booleans and invalid numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    duration = float(value)
    return duration if math.isfinite(duration) and duration > 0 else None


def assess_music_candidate(
    track: dict,
    expected: dict | None = None,
    *,
    query: str = "",
) -> dict:
    """Attach relevance, version and non-authoritative originality signals."""
    expected = expected or {}
    expected_artist = str(expected.get("artist") or "")
    artist_only = bool(expected_artist and not expected.get("title"))
    expected_title = str(expected.get("title") or ("" if artist_only else query) or "")

    raw_actual_title = str(
        track.get("provider_title") or track.get("display_title") or track.get("title") or ""
    )
    metadata = sanitize_track_metadata(
        raw_actual_title,
        track.get("canonical_artist") or track.get("artist"),
    )
    actual_title = str(track.get("canonical_title") or metadata.canonical_title)
    actual_artist = clean_artist_name(
        track.get("canonical_artist") or track.get("artist")
    ) or ""
    channel = str(track.get("channel") or track.get("uploader") or actual_artist)
    uploader_artist = next(
        (
            cleaned
            for value in (
                track.get("uploader"),
                track.get("creator"),
                track.get("channel"),
            )
            if (cleaned := clean_artist_name(value))
        ),
        "",
    )
    channel_artist = _normalize(clean_artist_name(channel) or "")

    title_query = expected_title
    requested_version = _requested_version(query or expected_title)
    if requested_version:
        title_query = sanitize_track_metadata(
            title_query, preserve_parsed_artist=False
        ).canonical_title
    if not expected.get("title") and not expected_artist and actual_artist:
        artist_tokens = _tokens(actual_artist)
        remaining_query_tokens = [
            token
            for token in _normalize(expected_title).split()
            if token not in artist_tokens
        ]
        if remaining_query_tokens:
            title_query = " ".join(remaining_query_tokens)

    title_score = _similarity(title_query, actual_title)
    if expected_artist:
        # Provider artist metadata and channel names are independent evidence.
        # Comparing their concatenation duplicates tokens and penalizes valid
        # channels such as "Artist - Topic".
        artist_evidence = [actual_artist] if actual_artist else []
        expected_artist_normalized = _normalize(expected_artist)
        if not track.get("is_flat"):
            if uploader_artist:
                artist_evidence.append(uploader_artist)
            if channel_artist:
                artist_evidence.append(channel_artist)
        else:
            # A flat uploader is not general artist evidence, but an exact
            # cleaned match is strong enough to preserve an artist-only result.
            if (
                uploader_artist
                and _normalize(uploader_artist) == expected_artist_normalized
            ):
                artist_evidence.append(uploader_artist)
            if channel_artist and channel_artist == expected_artist_normalized:
                artist_evidence.append(channel_artist)
        artist_evidence = [
            value
            for value in artist_evidence
            if value and _normalize(value) not in {"youtube", "soundcloud", "vk"}
        ]
        artist_score = (
            max(_similarity(expected_artist, value) for value in artist_evidence)
            if artist_evidence
            else 0.4
        )
        expected_collaborators = {
            normalize_match_text(value)
            for value in split_collaborator_artists(expected_artist)
        }
        actual_collaborators = {
            normalize_match_text(value)
            for value in split_collaborator_artists(actual_artist)
        }
        if expected_collaborators & actual_collaborators:
            artist_score = max(artist_score, 0.86)
    else:
        artist_score = 0.5

    expected_title_tokens = _tokens(title_query)
    actual_tokens = _tokens(actual_title)
    overlap = (
        len(expected_title_tokens & actual_tokens) / len(expected_title_tokens)
        if expected_title_tokens
        else 0.0
    )
    minimum_overlap = 1.0 if len(expected_title_tokens) == 1 else 0.6
    title_match = bool(expected_title_tokens) and (
        overlap >= minimum_overlap or title_score >= 0.72
    )

    version = (
        str(track.get("version_type"))
        if track.get("version_type") not in (None, "", "original_or_unspecified")
        else metadata.version_type
        if metadata.version_type != "original_or_unspecified"
        else classify_music_version(raw_actual_title)
    )
    version_penalties = {
        "karaoke": 0.42,
        "instrumental": 0.38,
        "cover": 0.32,
        "parody": 0.42,
        "remix": 0.24,
        "nightcore": 0.22,
        "slowed_reverb": 0.20,
        "bass_boosted": 0.18,
        "reverb": 0.16,
        "8d": 0.20,
        "slowed": 0.16,
        "speed_up": 0.16,
        "live": 0.12,
        "acoustic": 0.08,
        "mashup": 0.30,
        "original_or_unspecified": 0.0,
    }
    version_penalty = version_penalties[version]
    if requested_version == version:
        version_penalty = 0.0
    elif requested_version and version != "original_or_unspecified":
        version_penalty = min(0.5, version_penalty + 0.12)

    channel_normalized = _normalize(channel)
    artist_normalized = _normalize(expected_artist or actual_artist)
    official_signal = any(
        marker in channel_normalized.split() for marker in _OFFICIAL_MARKERS
    ) or channel_normalized.endswith("vevo")
    artist_channel_match = bool(
        not track.get("is_flat")
        and artist_normalized
        and _similarity(artist_normalized, channel_artist) >= 0.84
    )
    official_bonus = (
        0.10
        if official_signal and artist_channel_match
        else 0.04
        if official_signal
        else 0.0
    )

    try:
        views = max(0, int(track.get("view_count") or 0))
    except (TypeError, ValueError):
        views = 0
    try:
        likes = max(0, int(track.get("like_count") or 0))
    except (TypeError, ValueError):
        likes = 0

    # Normalize public engagement to a bounded signal. It must never rescue
    # an artist/title contradiction, but should separate otherwise comparable
    # recordings instead of being mathematically negligible.
    views_score = min(1.0, math.log1p(views) / math.log1p(50_000_000))
    likes_score = min(1.0, math.log1p(likes) / math.log1p(1_000_000))
    popularity_score = min(1.0, views_score * 0.85 + likes_score * 0.15)

    expected_duration = _positive_duration(expected.get("duration"))
    candidate_duration = _positive_duration(track.get("duration"))
    duration_delta = None
    duration_adjustment = 0.0
    if expected_duration is not None and candidate_duration is not None:
        duration_delta = abs(candidate_duration - expected_duration)
        relative_delta = duration_delta / expected_duration
        if duration_delta <= 5:
            duration_adjustment = 0.025
        elif duration_delta <= 10:
            duration_adjustment = 0.015
        elif duration_delta > 60 or relative_delta > 0.5:
            duration_adjustment = -0.04
        elif duration_delta > 30 or relative_delta > 0.25:
            duration_adjustment = -0.025

    # Absence of a remix/cover marker is not proof of originality. Start from
    # a neutral prior and raise it only for explicit source signals.
    originality_score = max(
        0.0,
        min(1.0, 0.65 - version_penalty + official_bonus),
    )
    if artist_only:
        # An artist-only request has no expected song title. Rank only within
        # the artist-matched pool, where popularity is the primary selector.
        # Popularity is a tie-breaker only after artist identity is credible.
        # Otherwise a viral track by a different artist can dominate this list.
        popularity_weight = 0.18 if artist_score >= 0.84 else 0.02
        ranking_score = (
            artist_score * 0.72
            + originality_score * 0.10
            + popularity_score * popularity_weight
            - version_penalty * 0.08
            + duration_adjustment
        )
        confidence = "medium" if artist_score >= 0.84 else "low"
    else:
        # Keep popularity as a tie-breaker. Explicit alternate versions receive
        # a separate penalty so high view counts cannot push a remix over the
        # matching original recording.
        ranking_score = (
            title_score * 0.54
            + artist_score * 0.28
            + originality_score * 0.14
            + popularity_score * 0.04
            - version_penalty * 0.10
            + duration_adjustment
            + (0.08 if requested_version == version else 0.0)
        )
        artist_confident = artist_score >= 0.68 if expected_artist else True
        version_matches_request = (
            version == "original_or_unspecified" or requested_version == version
        )
        raw_lyric_fragment = bool(
            not expected_artist
            and not expected.get("title")
            and not actual_artist
            and len(_tokens(query)) >= 4
        )
        if (
            title_score >= 0.84
            and artist_confident
            and version_matches_request
            and not raw_lyric_fragment
        ):
            confidence = "high"
        elif title_score >= 0.62:
            confidence = "medium"
        else:
            confidence = "low"

    assessed = dict(track)
    assessed.update(
        {
            "title_match": title_match,
            "match_confidence": confidence,
            "title_match_score": round(title_score, 4),
            "artist_match_score": round(artist_score, 4),
            "originality_score": round(originality_score, 4),
            "ranking_score": round(ranking_score, 4),
            "popularity_score": round(popularity_score, 4),
            "duration_delta_seconds": round(duration_delta, 2)
            if duration_delta is not None
            else None,
            "duration_adjustment": duration_adjustment,
            "version_type": version,
            "official_channel_signal": bool(official_signal),
        }
    )
    return assessed


def _allows_extended_duration(query: str) -> bool:
    """Retained for internal/test compatibility; live ranking caps all tracks at 900s."""
    return bool(
        re.search(
            r"(?<!\w)(?:mix|set|playlist|compilation|микс|сет|сборник)(?!\w)",
            str(query or "").casefold(),
        )
    )


def _candidate_duration_seconds(candidate: dict) -> float | None:
    """Read a finite positive duration supplied by an audio provider."""
    value = candidate.get("duration")
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and ":" in value:
        parts = value.strip().split(":")
        if len(parts) not in {2, 3} or not all(part.isdigit() for part in parts):
            return None
        try:
            numbers = [int(part) for part in parts]
            duration = (
                numbers[0] * 60 + numbers[1]
                if len(numbers) == 2
                else numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
            )
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        try:
            duration = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return duration if math.isfinite(duration) and duration > 0 else None


def rank_music_results(
    results: list[dict],
    query: str,
    *,
    expected: dict | None = None,
) -> list[dict]:
    """Enforce the strict 900s duration limit and rank credible song recordings first."""
    eligible = [
        item
        for item in results
        if isinstance(item, dict)
        and (
            (_candidate_duration_seconds(item) is None)
            or _candidate_duration_seconds(item) <= 900
        )
    ]
    ranked = [assess_music_candidate(item, expected, query=query) for item in eligible]
    return sorted(
        ranked,
        key=lambda item: (
            bool(str(item.get("canonical_artist") or item.get("artist") or "").strip()),
            90 <= (_candidate_duration_seconds(item) or 0) <= 360,
            item.get("ranking_score", 0.0),
        ),
        reverse=True,
    )
