"""iTunes Search API adapter for structured music metadata lookup."""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from typing import Any

import requests

from music.domain.models.search_deadline import SearchDeadline
from music.domain.models.track_identity import TrackCandidate
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus

logger = logging.getLogger("music.catalog.itunes")

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
DEFAULT_TIMEOUT = (2.5, 6.0)
MAX_LIMIT = 50
MAX_RESPONSE_BYTES = 1_000_000


class ITunesCatalog:
    """Read-only adapter for Apple's public iTunes Search API."""

    provider_name = "itunes"

    def __init__(
        self,
        *,
        get: Callable[..., Any] | None = None,
        timeout: tuple[float, float] = DEFAULT_TIMEOUT,
    ) -> None:
        self._get = get or requests.get
        self._timeout = timeout

    def search(
        self,
        query: str,
        *,
        limit: int,
        deadline: SearchDeadline,
    ) -> ProviderOutcome[TrackCandidate]:
        """Search song metadata while preserving empty and failure distinctions."""
        started = time.monotonic()
        normalized_query = str(query or "").strip()
        if not normalized_query:
            return ProviderOutcome.empty(self.provider_name)
        if deadline.expired():
            return ProviderOutcome.failure(
                self.provider_name,
                ProviderStatus.TIMEOUT,
                error_type="DeadlineExpiredBeforeStart",
            )

        bounded_limit = max(1, min(int(limit), MAX_LIMIT))
        remaining = deadline.remaining_seconds()
        stage_budget = min(self._timeout[0], remaining)
        connect_timeout = min(
            self._timeout[0],
            max(0.45, stage_budget * 0.45)
            if stage_budget > 0.6
            else stage_budget * 0.4,
        )
        read_timeout = min(
            self._timeout[1],
            max(0.001, stage_budget - connect_timeout),
        )
        timeout = (connect_timeout, read_timeout)
        try:
            response = self._get(
                ITUNES_SEARCH_URL,
                params={
                    "term": normalized_query,
                    "entity": "song",
                    "media": "music",
                    "limit": bounded_limit,
                },
                timeout=timeout,
            )
            status_code = getattr(response, "status_code", 200)
            if status_code == 429:
                return ProviderOutcome.failure(
                    self.provider_name,
                    ProviderStatus.RATE_LIMITED,
                    error_type="HTTP429",
                    retryable=True,
                    duration_ms=(time.monotonic() - started) * 1000,
                )
            response.raise_for_status()
            headers = getattr(response, "headers", {}) or {}
            content_length = headers.get("Content-Length")
            if content_length and int(content_length) > MAX_RESPONSE_BYTES:
                logger.warning("[MUSIC][ITUNES][REJECTED] reason=response_too_large")
                return ProviderOutcome.failure(
                    self.provider_name,
                    ProviderStatus.ERROR,
                    error_type="ResponseTooLarge",
                    duration_ms=(time.monotonic() - started) * 1000,
                )
            raw_content = getattr(response, "content", None)
            if isinstance(raw_content, (bytes, bytearray)):
                if len(raw_content) > MAX_RESPONSE_BYTES:
                    logger.warning(
                        "[MUSIC][ITUNES][REJECTED] reason=response_too_large"
                    )
                    return ProviderOutcome.failure(
                        self.provider_name,
                        ProviderStatus.ERROR,
                        error_type="ResponseTooLarge",
                        duration_ms=(time.monotonic() - started) * 1000,
                    )
                payload = json.loads(raw_content)
            else:
                payload = response.json()
        except requests.Timeout as exc:
            return ProviderOutcome.failure(
                self.provider_name,
                ProviderStatus.TIMEOUT,
                error_type=type(exc).__name__,
                retryable=True,
                duration_ms=(time.monotonic() - started) * 1000,
            )
        except requests.HTTPError as exc:
            status_code = getattr(getattr(exc, "response", None), "status_code", None)
            status = (
                ProviderStatus.RATE_LIMITED
                if status_code == 429
                else ProviderStatus.ERROR
            )
            return ProviderOutcome.failure(
                self.provider_name,
                status,
                error_type=f"HTTP{status_code}" if status_code else type(exc).__name__,
                retryable=status_code is None or status_code >= 500,
                duration_ms=(time.monotonic() - started) * 1000,
            )
        except (requests.RequestException, ValueError, TypeError, OverflowError) as exc:
            logger.warning(
                "[MUSIC][ITUNES][FAILED] error=%s duration_ms=%.1f",
                type(exc).__name__,
                (time.monotonic() - started) * 1000,
            )
            return ProviderOutcome.failure(
                self.provider_name,
                ProviderStatus.ERROR,
                error_type=type(exc).__name__,
                retryable=isinstance(exc, requests.RequestException),
                duration_ms=(time.monotonic() - started) * 1000,
            )

        duration_ms = (time.monotonic() - started) * 1000
        if deadline.expired():
            return ProviderOutcome.failure(
                self.provider_name,
                ProviderStatus.TIMEOUT,
                error_type="DeadlineExpired",
                duration_ms=duration_ms,
            )
        if not isinstance(payload, dict) or not isinstance(
            payload.get("results"), list
        ):
            return ProviderOutcome.failure(
                self.provider_name,
                ProviderStatus.ERROR,
                error_type="InvalidProviderPayload",
                duration_ms=duration_ms,
            )

        results = payload["results"]
        candidates: list[TrackCandidate] = []
        seen: set[tuple[str, str, str]] = set()
        invalid_items = 0
        for item in results:
            if not isinstance(item, dict):
                invalid_items += 1
                continue
            artist = str(item.get("artistName") or "").strip()
            title = str(item.get("trackName") or "").strip()
            if not artist or not title:
                invalid_items += 1
                continue
            duration_ms_value = item.get("trackTimeMillis")
            try:
                track_duration = (
                    float(duration_ms_value) / 1000
                    if duration_ms_value is not None
                    and not isinstance(duration_ms_value, bool)
                    else None
                )
            except (TypeError, ValueError, OverflowError):
                track_duration = None
            if track_duration is not None and (
                not math.isfinite(track_duration) or track_duration <= 0
            ):
                track_duration = None
            track_id = item.get("trackId")
            provider_track_id = str(track_id) if track_id is not None else None
            key = (artist.casefold(), title.casefold(), provider_track_id or "")
            if key in seen:
                continue
            seen.add(key)
            explicit_value = str(item.get("trackExplicitness") or "").casefold()
            candidates.append(
                TrackCandidate(
                    artist=artist,
                    title=title,
                    provider=self.provider_name,
                    provider_track_id=provider_track_id,
                    album=str(item.get("collectionName") or "").strip() or None,
                    duration_seconds=track_duration,
                    explicit=(
                        True
                        if explicit_value == "explicit"
                        else False
                        if explicit_value in {"cleaned", "notexplicit"}
                        else None
                    ),
                    url=str(item.get("trackViewUrl") or "").strip() or None,
                )
            )
            if len(candidates) >= bounded_limit:
                break
        if candidates:
            status = ProviderStatus.PARTIAL if invalid_items else ProviderStatus.OK
            if status is ProviderStatus.PARTIAL:
                return ProviderOutcome.partial(
                    self.provider_name,
                    candidates,
                    error_type="InvalidItemsSkipped",
                    duration_ms=duration_ms,
                )
            return ProviderOutcome.ok(
                self.provider_name,
                candidates,
                duration_ms=duration_ms,
            )
        if results and invalid_items:
            return ProviderOutcome.failure(
                self.provider_name,
                ProviderStatus.ERROR,
                error_type="NoUsableProviderItems",
                duration_ms=duration_ms,
            )
        return ProviderOutcome.empty(self.provider_name, duration_ms=duration_ms)
