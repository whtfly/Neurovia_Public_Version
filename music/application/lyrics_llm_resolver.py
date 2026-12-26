"""Conservative LRCLIB verification for LLM-resolved lyric candidates."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Iterable
from typing import Any

from music.domain.identity_matching import evaluate_candidate_identity
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderStatus
from music.domain.verification import verify_lyric_fragment


class LyricsLLMResolverMixin:
    """Resolve lyric fragments to audio-search hypotheses with LRCLIB evidence."""

    def resolve_lyric_candidates(
        self,
        lyric_fragment: str,
        *,
        rejected_tracks: Iterable[tuple[str, str]] | None = None,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
        return_status: bool = False,
    ) -> list[dict[str, Any]] | tuple[list[dict[str, Any]], bool]:
        """Return verified LRCLIB tracks or explicitly weak audio-search hypotheses."""
        if not lyric_fragment or (cancel_event is not None and cancel_event.is_set()):
            return ([], False) if return_status else []
        operation_deadline = SearchDeadline.after(10.0)
        if deadline is not None:
            operation_deadline = SearchDeadline(
                min(operation_deadline.expires_at, deadline.expires_at)
            )
        if operation_deadline.expired():
            return ([], False) if return_status else []

        resolver = getattr(self, "_resolve_tracks_from_lyrics", None)
        if not callable(resolver):
            return ([], False) if return_status else []
        llm_deadline = operation_deadline.child(6.0)
        try:
            parameters = inspect.signature(resolver).parameters
        except (TypeError, ValueError):
            parameters = {}
        resolver_kwargs: dict[str, Any] = {
            "rejected_tracks": rejected_tracks,
            "cancel_event": cancel_event,
            "deadline": llm_deadline,
        }
        accepts_return_status = "return_status" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        if accepts_return_status:
            resolver_kwargs["return_status"] = True
        try:
            raw_resolved = resolver(lyric_fragment, **resolver_kwargs)
        except Exception:
            return ([], False) if return_status else []

        is_nonsense = False
        if isinstance(raw_resolved, tuple) and len(raw_resolved) == 2:
            proposed, raw_flag = raw_resolved
            is_nonsense = bool(raw_flag)
        else:
            proposed = raw_resolved

        if is_nonsense or not isinstance(proposed, list):
            return ([], is_nonsense) if return_status else []

        accepted: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        # Share the remaining stage budget across all LRCLIB verifications.
        lrclib_deadline = operation_deadline.child(4.0)
        for candidate in proposed[:3]:
            if (
                operation_deadline.expired()
                or (cancel_event is not None and cancel_event.is_set())
            ):
                break
            if not isinstance(candidate, dict):
                continue
            artist = str(candidate.get("artist") or "").strip()
            title = str(candidate.get("title") or "").strip()
            if not artist or not title:
                continue
            identity = (
                " ".join(artist.casefold().split()),
                " ".join(title.casefold().split()),
            )
            if identity in seen:
                continue
            seen.add(identity)

            if lrclib_deadline.expired():
                # Budget exhausted: preserve the hypothesis only as unverified
                # so downstream audio search can still check it if needed.
                fallback = dict(candidate)
                fallback.update(
                    {
                        "_llm_resolved": True,
                        "_match_score": 0.75,
                        "_lrclib_verified": False,
                    }
                )
                accepted.append(fallback)
                continue

            try:
                outcome = self._lrclib_search_outcome(
                    {"artist_name": artist, "track_name": title},
                    cancel_event=cancel_event,
                    deadline=lrclib_deadline,
                )
            except Exception:
                outcome = None

            records = (
                list(getattr(outcome, "items", ()) or ())
                if outcome is not None
                and getattr(outcome, "status", None)
                in {ProviderStatus.OK, ProviderStatus.PARTIAL}
                else []
            )
            best_record = None
            best_score = 0.0
            best_matched = False
            has_lyric_text = False
            for record in records:
                if not isinstance(record, dict):
                    continue
                actual_artist = str(record.get("artistName") or "").strip()
                actual_title = str(record.get("trackName") or "").strip()
                if not actual_artist or not actual_title:
                    continue
                verdict = evaluate_candidate_identity(
                    {"artist": actual_artist, "title": actual_title},
                    {"artist": artist, "title": title},
                )
                if verdict.get("status") != "confirmed":
                    continue
                lyrics = str(record.get("plainLyrics") or "").strip()
                if not lyrics:
                    synced = str(record.get("syncedLyrics") or "").strip()
                    lyrics = "\n".join(
                        line.split("]", 1)[-1].strip()
                        for line in synced.splitlines()
                        if "]" in line and line.split("]", 1)[-1].strip()
                    )
                if not lyrics:
                    continue
                has_lyric_text = True
                verification = verify_lyric_fragment(lyric_fragment, lyrics)
                if verification.score > best_score:
                    best_score = verification.score
                    best_record = record
                    best_matched = verification.matched

            if best_record is not None and best_matched and best_score >= 0.80:
                resolved = dict(candidate)
                resolved.update(
                    {
                        "id": str(best_record.get("id") or ""),
                        "artist": str(best_record.get("artistName") or artist),
                        "title": str(best_record.get("trackName") or title),
                        "source": "lrclib",
                        "url": str(best_record.get("source_url") or ""),
                        "_lrclib_verified": True,
                        "_llm_resolved": True,
                        "_match_score": max(0.85, best_score),
                        "_verified_lyrics": str(
                            best_record.get("plainLyrics")
                            or best_record.get("syncedLyrics")
                            or ""
                        ),
                        "_lrclib_record": dict(best_record),
                    }
                )
                accepted.append(resolved)
                continue

            # A real LRCLIB lyric payload that strongly contradicts the clue is
            # affirmative evidence against the model hypothesis, not a fallback.
            if has_lyric_text and best_score < 0.45:
                continue

            # Keep unverified hypotheses below the confirmation threshold so
            # downstream CandidateSearch validates them sequentially after direct search.
            fallback = dict(candidate)
            fallback.update(
                {
                    "_llm_resolved": True,
                    "_match_score": 0.75,
                    "_lrclib_verified": False,
                }
            )
            accepted.append(fallback)

        result = accepted[:3]
        return (result, False) if return_status else result
