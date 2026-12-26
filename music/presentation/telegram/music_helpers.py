"""Pure helpers for Telegram music search presentation and session refinement."""

from __future__ import annotations

from music.application.music_search_policy import (
    _build_music_variant_query,  # noqa: F401 - legacy re-export
    _is_explicit_music_rejection,  # noqa: F401 - legacy re-export
    _is_noisy_lyric_candidate,  # noqa: F401 - legacy re-export
    _looks_like_non_music_request,  # noqa: F401 - legacy re-export
    _query_matches_candidate_identity,  # noqa: F401 - legacy re-export
)
from music.application.search_intent import (
    detect_music_variant,
)
from music.presentation.telegram.session import MusicSearchSession


def _detect_session_music_variant(session, user_text: str) -> str | None:
    """Accept version refinements only for active audio results, never lyrics mode."""
    if session.mode == "lyrics" or session.phase not in {
        "audio_candidates",
        "completed",
    }:
        return None
    return detect_music_variant(user_text)


def _should_ignore_long_audio_refinement(session, user_text: str) -> bool:
    """Ignore conversational prose that is not a clue or version request."""
    if session.phase not in {"audio_candidates", "completed"}:
        return True
    if _detect_session_music_variant(session, user_text):
        return False
    words = user_text.split()
    normalized = " ".join(user_text.casefold().split())
    conversational_verbs = (
        "расскажи",
        "объясни",
        "переведи",
        "пошути",
        "напиши",
        "подскажи",
        "посоветуй",
    )
    return (
        not words
        or len(words) > 8
        or _looks_like_non_music_request(user_text)
        or any(verb in normalized.split() for verb in conversational_verbs)
    )


def _music_match_marker(track: dict) -> str:
    """Return an explicit quality marker for every selectable audio result."""
    identity_status = str(track.get("identity_status") or "").casefold()
    if identity_status == "alternative":
        return "?"
    if identity_status == "uncertain":
        return "~"
    if identity_status == "confirmed":
        return "✓"

    confidence = track.get("match_confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        return "✓" if confidence >= 0.8 else "~" if confidence >= 0.5 else "?"

    normalized = str(confidence or "").casefold()
    if normalized == "high":
        return "✓"
    if normalized == "medium":
        return "~"
    return "?"


def _is_youtube_audio_result(track: dict) -> bool:
    """Identify YouTube candidates by provider label or canonical URL."""
    source = str(track.get("source") or "").casefold()
    url = str(track.get("url") or "").casefold()
    return "youtube" in source or "youtube.com" in url or "youtu.be/" in url


def _is_soundcloud_audio_result(track: dict) -> bool:
    """Identify SoundCloud candidates by provider label or canonical URL."""
    source = str(track.get("source") or "").casefold()
    url = str(track.get("url") or "").casefold()
    return "soundcloud" in source or "soundcloud.com" in url


def _filter_unavailable_audio_results(
    session: MusicSearchSession,
    results: list[dict],
) -> list[dict]:
    """Keep disabled providers out of every later result page in this session."""
    available = list(results)
    if "youtube" in session.unavailable_sources:
        available = [
            track for track in available if not _is_youtube_audio_result(track)
        ]
    if "soundcloud" in session.unavailable_sources:
        available = [
            track for track in available if not _is_soundcloud_audio_result(track)
        ]
    return available


def _build_music_reject_markup(
    session: MusicSearchSession,
    types_module=None,
):
    """Build post-download lyrics and rejection actions for the delivered track."""
    if types_module is None:
        from telebot import types as types_module

    owner_id = session.owner_id
    if not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0:
        return None
    keyboard = types_module.InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        types_module.InlineKeyboardButton(
            "Не та песня?",
            callback_data=f"music:reject:{session.session_id}:{owner_id}",
        ),
        types_module.InlineKeyboardButton(
            "Текст песни",
            callback_data=f"music:audio:lyrics:{session.session_id}:{owner_id}",
        ),
    )
    return keyboard
