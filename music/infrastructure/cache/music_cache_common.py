"""Shared constants and normalization for the SQLite music cache."""

import logging


logger = logging.getLogger("music.cache")

_TRACK_FIELDS = (
    "track_id",
    "uploader",
    "is_flat",
    "raw_metadata",
    "matched_song",
    "title",
    "artist",
    "url",
    "duration",
    "source",
    "channel",
    "channel_id",
    "view_count",
    "like_count",
    "upload_date",
    "published_timestamp",
    "live_status",
    "version_type",
    "version_label",
    "provider_title",
    "raw_artist",
    "canonical_title",
    "canonical_artist",
    "display_title",
    "display_artist",
    "artist_verified",
    "artist_enriched_from",
    "_catalog_confirmed",
    "title_match",
    "match_confidence",
    "identity_status",
    "identity_reason",
    "demotion_reason",
    "_query_terms",
    "_match_score",
    "_lrclib_verified",
    "title_match_score",
    "artist_match_score",
    "originality_score",
    "ranking_score",
    "popularity_score",
    "official_channel_signal",
    "id",
    "provider",
    "source_url",
    "trackName",
    "artistName",
    "albumName",
    "instrumental",
    "plainLyrics",
    "syncedLyrics",
)


def _normalize_query(value: str) -> str:
    return " ".join((value or "").casefold().replace("ё", "е").split())
