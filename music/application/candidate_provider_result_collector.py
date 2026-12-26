"""Collect and validate results returned by candidate audio providers."""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import CancelledError
from dataclasses import dataclass

from music.application.candidate_provider_aggregator import (
    combine_provider_candidate_groups,
)
from music.application.candidate_provider_track_processor import (
    process_provider_tracks,
)
from music.application.candidate_search_dependencies import (
    CandidateProviderSearchDependencies,
)

logger = logging.getLogger("music.provider")


@dataclass
class CandidateProviderCollectionState:
    """Mutable state shared by provider-result collection and final aggregation."""

    cleaned_queries: list[tuple[str, str]]
    grouped: list[list[dict]]
    processed: set
    resolved_metadata_by_url: dict[str, dict | None]
    dropped_by_reason: dict[str, int]
    received_audio_candidates: int = 0


class CandidateProviderResultCollector:
    """Normalize and provisionally group provider results without network enrichment."""

    def __init__(
        self,
        dependencies: CandidateProviderSearchDependencies,
        state: CandidateProviderCollectionState,
        cancel_event: threading.Event,
    ) -> None:
        self._dependencies = dependencies
        self.state = state
        self._cancel_event = cancel_event
        self._logged_provider_errors: set[str] = set()
        self.healthy_sources: set[str] = set()
        self.failed_sources: set[str] = set()
        self.cooldown_exempt_sources: set[str] = set()

    def _record_drop(self, reason: str) -> None:
        dropped = self.state.dropped_by_reason
        dropped[reason] = dropped.get(reason, 0) + 1

    def collect(self, completed, futures: dict) -> None:
        """Consume completed provider futures and append identity-checked candidates."""
        for future in futures:
            if future not in completed or future in self.state.processed:
                continue
            self.state.processed.add(future)
            index, song, source, submitted_at = futures[future]
            try:
                outcome = future.result()
                tracks = (
                    outcome.items
                    if isinstance(outcome, self._dependencies.provider_outcome)
                    else (outcome or [])
                )
                if not isinstance(tracks, (list, tuple)):
                    self._record_drop("provider_malformed_payload")
                    self.failed_sources.add(source)
                    continue
                self.state.received_audio_candidates += len(tracks)
                provider_status = getattr(
                    getattr(outcome, "status", None), "value", "ok"
                )
                logger.debug(
                    "[MUSIC][CANDIDATE][PROVIDER] provider=%s outcome=%s "
                    "duration_ms=%.1f candidates_count=%s",
                    source,
                    provider_status,
                    (time.monotonic() - submitted_at) * 1000,
                    len(tracks),
                )
                if provider_status in {"ok", "empty"}:
                    self.healthy_sources.add(source)
                elif provider_status == "partial":
                    # PARTIAL carries usable items as well as degradation metadata:
                    # keep the source available for provider diversity while recording
                    # that its response was incomplete.
                    self.healthy_sources.add(source)
                    self.failed_sources.add(source)
                    self._record_drop("provider_partial")
                elif provider_status == "cancelled":
                    self._record_drop("provider_cancelled")
                else:
                    self.failed_sources.add(source)
                    if getattr(outcome, "error_type", None) in {
                        "CircuitBreakerOpen",
                        "ProviderCooldown",
                    }:
                        self.cooldown_exempt_sources.add(source)
                    self._record_drop(f"provider_{provider_status}")
            except CancelledError:
                self._record_drop("provider_cancelled")
                logger.debug(
                    "[MUSIC][CANDIDATE][CANCELLED] source=%s",
                    source,
                )
                continue
            except Exception as exc:
                self.failed_sources.add(source)
                self._record_drop("provider_error")
                if source not in self._logged_provider_errors:
                    self._logged_provider_errors.add(source)
                    logger.warning(
                        "[MUSIC][CANDIDATE][ERROR] source=%s error_type=%s",
                        source,
                        type(exc).__name__,
                        exc_info=True,
                    )
                continue

            if not tracks:
                continue

            process_provider_tracks(
                self._dependencies,
                cleaned_queries=self.state.cleaned_queries,
                grouped=self.state.grouped,
                resolved_metadata_by_url=self.state.resolved_metadata_by_url,
                dropped_by_reason=self.state.dropped_by_reason,
                cancel_event=self._cancel_event,
                index=index,
                song=song,
                source=source,
                tracks=tracks,
            )

    def combine(self, max_results: int) -> list[dict]:
        """Merge candidate groups fairly while deduplicating provider results."""
        return combine_provider_candidate_groups(
            self._dependencies,
            self.state.grouped,
            max_results,
        )
