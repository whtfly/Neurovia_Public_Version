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
    "title_match",
    "match_confidence",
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
