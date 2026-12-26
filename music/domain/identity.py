"""Provider-independent music identity helpers.

These helpers are kept free of Telegram and service dependencies so both
presentation and application code can share stable track identities.
"""

import hashlib
import re

_NON_TITLE_SUFFIX_LABELS = frozenset(
    {
        "official",
        "audio",
        "video",
        "official audio",
        "official video",
        "official music video",
        "music video",
        "lyrics",
        "lyric video",
        "visualizer",
        "visualiser",
        "клип",
        "аудио",
        "текст",
        "текст песни",
        "hq",
        "hd",
        "4k",
        "full",
        "preview",
        "snippet",
        "remix",
        "ремикс",
        "slowed",
        "slowed reverb",
        "slowed + reverb",
        "slowed & reverb",
        "slowed and reverb",
        "speed up",
        "sped up",
        "speedup",
        "спид ап",
        "спидап",
        "слоуед",
        "словед",
        "nightcore",
        "cover",
        "кавер",
        "live",
        "лайв",
        "acoustic",
        "акустика",
        "instrumental",
        "инструментал",
        "минусовка",
        "минус",
        "karaoke",
        "караоке",
        "bass boosted",
        "bass boost",
        "reverb",
        "реверб",
        "8d",
        "8d audio",
        "parody",
        "пародия",
        "mashup",
        "мэшап",
        "demo",
        "демо",
        "remaster",
        "remastered",
        "edit",
        "extended",
        "unplugged",
        "stripped",
    }
)


def _is_non_title_suffix(value: str) -> bool:
    """Return whether a trailing token is an editorial or version marker, not a title."""
    normalized = " ".join(re.sub(r"[^\w\s+&-]", " ", value.casefold()).split())
    return normalized in _NON_TITLE_SUFFIX_LABELS or value.isdigit()


def _normalise_track_identity(artist: object, title: object) -> tuple[str, str]:
    """Build a provider-independent identity for a rejected song."""

    def normalize(value: object) -> str:
        """Normalize one identity field for stable artist/title comparison."""
        text = str(value or "").casefold().replace("ё", "е")
        return " ".join(re.sub(r"[^\w\s]", " ", text).split())

    return normalize(artist), normalize(title)


def _genius_lyrics_record_id(artist: object, title: object, url: object) -> str:
    """Build a compact stable ID suitable for Telegram callback data."""
    normalized_artist, normalized_title = _normalise_track_identity(artist, title)
    identity_source = f"{normalized_artist}\0{normalized_title}\0{str(url or '')}"
    return "g" + hashlib.sha256(identity_source.encode("utf-8")).hexdigest()[:20]


def parse_provider_track_title(title: object) -> tuple[str | None, str]:
    """Split explicit provider artist/title wrappers without losing versions."""
    raw = re.sub(r"\s+", " ", str(title or "").strip())
    if not raw:
        return None, ""

    quoted = re.match(
        r"""^(?P<artist>.+?)\s+[«„“"'](?P<title>.+?)[»“”"']$""",
        raw,
    )
    if quoted:
        artist = quoted.group("artist").strip(" -—|")
        track_title = quoted.group("title").strip()
        if artist and track_title:
            return artist, track_title

    separated = re.match(r"^(?P<artist>.+?)\s+[-—–|]\s+(?P<title>.+)$", raw)
    if separated:
        artist = separated.group("artist").strip()
        track_title = separated.group("title").strip()
        if _is_non_title_suffix(track_title):
            if track_title.casefold() in {
                "official",
                "audio",
                "video",
                "official audio",
                "official video",
                "official music video",
                "lyrics",
                "lyric video",
                "visualizer",
                "visualiser",
                "клип",
                "аудио",
            }:
                return None, artist
            # Keep versioned hyphenated titles such as "Self-Control - Remix" intact.
            return None, raw
        if artist and track_title:
            return artist, track_title

    # Some provider titles omit spaces around a hyphen inside the artist name,
    # then separate the final one-word track title with whitespace.
    # Never treat a trailing bracketed or version token (e.g. "Self-Control Remix")
    # as a standalone track title.
    joined_artist = re.match(
        r"^(?P<artist>.+[-—–][^\s]+)\s+(?P<title>[^\s]+)$",
        raw,
    )
    if joined_artist:
        artist = joined_artist.group("artist").strip()
        track_title = joined_artist.group("title").strip()
        if (
            artist
            and track_title
            and not track_title.startswith(("(", "["))
            and not _is_non_title_suffix(track_title)
            and re.search(r"\w", track_title)
        ):
            return artist, track_title

    # Strip upload wrappers only; Remix/Live/Slowed are meaningful identity data.
    cleaned = re.sub(
        r"\s*[\[(](?:official\s+(?:audio|video)|lyrics?|visuali[sz]er)[\])]\s*$",
        "",
        raw,
        flags=re.IGNORECASE,
    ).strip()
    return None, cleaned or raw


def parse_explicit_artist_title(query: object) -> tuple[str, str] | None:
    """Parse a short, explicitly delimited artist/title query."""
    normalized = re.sub(r"\s+", " ", str(query or "").strip())
    if not normalized or len(normalized.split()) > 8:
        return None
    match = re.fullmatch(r"(.+?)\s+[-—–]\s+(.+)", normalized)
    if match is None:
        return None
    artist, title = (part.strip() for part in match.groups())
    if not artist or not title or _is_non_title_suffix(title):
        return None
    return artist, title
