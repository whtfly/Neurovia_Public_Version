"""Composition root for Genius and LRCLIB lyrics workflows.

Тексты LRCLIB кэшируются по ID трека в общем кэше музыкального поиска.
"""

import logging
import math
import threading
import time
from email.utils import parsedate_to_datetime
from typing import Any

import requests

import config

from music.application.lyrics_candidate_lookup import LyricsCandidateLookupMixin
from music.application.lyrics_genius_search import LyricsGeniusSearchMixin
from music.application.lyrics_llm_resolver import LyricsLLMResolverMixin
from music.application.lyrics_lrclib_search import LyricsLRCLIBSearchMixin
from music.application.lyrics_query_parser import (
    extract_lyric_queries,
    parse_song_query,
    resolve_artist_for_track_title,
    resolve_tracks_from_lyrics_with_status,
)
from music.application.lyrics_record_lookup import LyricsRecordLookupMixin
from music.application.lyrics_verification import (
    LyricsVerificationMixin,
)
from music.domain.models.search_deadline import SearchDeadline
from music.domain.results.provider_outcome import ProviderOutcome, ProviderStatus
from music.infrastructure.providers import genius_lyrics as genius_provider
from music.infrastructure.providers.genius_lyrics import call_genius
from music.infrastructure.cache.single_flight import SingleFlightGroup
from music.infrastructure.providers.genius_record_store import LyricsRecordStoreMixin
from music.infrastructure.providers.lrclib import (
    request_lrclib_outcome,
    search_lrclib_outcome,
)
from services.groq_usage import chat_completion

logger = logging.getLogger("music.lyrics")

# Process-wide concurrency gates: separate LyricsService instances must share
# the same provider limits. Instance aliases below preserve test integrations.
_GENIUS_SEMAPHORE = threading.BoundedSemaphore(3)
_LRCLIB_SEMAPHORE = threading.BoundedSemaphore(1)
_LRCLIB_RATE_LOCK = threading.Lock()
_LRCLIB_NEXT_REQUEST_AT = 0.0
_LRCLIB_RETRY_AT = 0.0
_GEMINI_MODELS_LOCK = threading.Lock()
_GEMINI_MODELS_CACHE_KEY: str | None = None
_GEMINI_MODELS_CACHE: tuple[str, ...] = ()


class LyricsService(
    LyricsGeniusSearchMixin,
    LyricsRecordLookupMixin,
    LyricsLLMResolverMixin,
    LyricsLRCLIBSearchMixin,
    LyricsCandidateLookupMixin,
    LyricsRecordStoreMixin,
    LyricsVerificationMixin,
):
    """Compose lyrics application workflows with infrastructure adapters."""

    def __init__(self, client=None, cache=None):
        self.client = client
        # Share identical in-flight lookups within this service instance.
        self._single_flight = SingleFlightGroup()
        # SQLiteMusicCache stores complete lyric records by track ID across restarts.
        self.cache = cache
        # Keep instance aliases for existing patch.object/monkeypatch integrations.
        self._genius_semaphore = _GENIUS_SEMAPHORE
        self._lrclib_semaphore = _LRCLIB_SEMAPHORE
        self._lrclib_rate_lock = _LRCLIB_RATE_LOCK

    @property
    def _lrclib_next_request_at(self) -> float:
        return _LRCLIB_NEXT_REQUEST_AT

    @_lrclib_next_request_at.setter
    def _lrclib_next_request_at(self, value: float) -> None:
        global _LRCLIB_NEXT_REQUEST_AT
        _LRCLIB_NEXT_REQUEST_AT = value

    @property
    def _lrclib_retry_at(self) -> float:
        return _LRCLIB_RETRY_AT

    @_lrclib_retry_at.setter
    def _lrclib_retry_at(self, value: float) -> None:
        global _LRCLIB_RETRY_AT
        _LRCLIB_RETRY_AT = value

    @property
    def _genius_token_available(self) -> bool:
        """Expose configured Genius availability to application mixins."""
        return bool(config.GENIUS_TOKEN)

    @property
    def _gemini_api_key(self) -> str | None:
        """Expose optional Gemini API key to bootstrap LLM orchestration."""
        key = getattr(config, "GEMINI_API_KEY", None)
        return key.strip() if isinstance(key, str) and key.strip() else None

    def _discover_gemini_models(self) -> tuple[str, ...]:
        """Discover API-valid Gemini/Gemma models once per process and API key."""
        api_key = self._gemini_api_key
        if not api_key:
            return ()

        global _GEMINI_MODELS_CACHE_KEY, _GEMINI_MODELS_CACHE
        with _GEMINI_MODELS_LOCK:
            if _GEMINI_MODELS_CACHE_KEY == api_key:
                return _GEMINI_MODELS_CACHE

            discovered: list[tuple[str, str]] = []
            try:
                response = requests.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": api_key},
                    params={"pageSize": 1000},
                    timeout=4.0,
                )
                response.raise_for_status()
                payload = response.json()
                models = payload.get("models") if isinstance(payload, dict) else None
                if isinstance(models, list):
                    for item in models:
                        if not isinstance(item, dict):
                            continue
                        name = str(item.get("name") or "").strip()
                        methods = item.get("supportedGenerationMethods")
                        if (
                            not name
                            or not isinstance(methods, list)
                            or "generateContent" not in methods
                        ):
                            continue
                        model_id = name.removeprefix("models/").strip()
                        if model_id:
                            discovered.append((model_id.casefold(), model_id))
            except Exception:
                logger.warning(
                    "[MUSIC][LLM][GEMINI_MODEL_DISCOVERY_FAILED] fallback=groq",
                    exc_info=True,
                )
                discovered = []

            preferred_names = (
                "gemini-3.5-flash-lite",
                "gemini-3.1-flash-lite",
                "gemma-4-31b-it",
                "gemma-4-26b-it",
            )
            ordered: list[str] = []
            for preferred in preferred_names:
                ordered.extend(
                    model_id
                    for folded, model_id in discovered
                    if preferred in folded and model_id not in ordered
                )
            for marker in ("flash-lite", "flash", "gemma"):
                ordered.extend(
                    model_id
                    for folded, model_id in discovered
                    if marker in folded and model_id not in ordered
                )

            _GEMINI_MODELS_CACHE_KEY = api_key
            _GEMINI_MODELS_CACHE = tuple(ordered)
            logger.info(
                "[MUSIC][LLM][GEMINI_MODELS_DISCOVERED] model_count=%s",
                len(_GEMINI_MODELS_CACHE),
            )
            return _GEMINI_MODELS_CACHE

    @property
    def _gemini_fast_models(self) -> tuple[str, ...]:
        """Return the process-cached list of API-valid Gemini/Gemma models."""
        return self._discover_gemini_models()

    @property
    def _groq_lyrics_resolver_models(self) -> tuple[str, ...]:
        """Return the ordered, deduplicated model cascade for lyric identification."""
        primary = getattr(
            config, "GROQ_LYRICS_RESOLVER_MODEL", config.GROQ_CHAT_MODEL
        )
        return tuple(
            dict.fromkeys(
                model.strip()
                for model in (primary, config.GROQ_CLASSIFIER_MODEL)
                if isinstance(model, str) and model.strip()
            )
        )

    @property
    def _groq_classifier_model(self) -> str:
        """Expose the configured classifier model to lyrics application flows."""
        return config.GROQ_CLASSIFIER_MODEL

    @property
    def _genius_transient_errors(self) -> tuple[type[BaseException], ...]:
        """Provider transport exceptions that should stop a Genius batch."""
        return (requests.Timeout, requests.ConnectionError, TimeoutError)

    def _create_genius_client(
        self,
        *,
        deadline: SearchDeadline | float | None = None,
        cancel_event: threading.Event | None = None,
    ):
        """Create a short-lived Genius client bounded by the caller's deadline."""
        timeout = 6.0
        if isinstance(deadline, SearchDeadline):
            remaining = deadline.remaining_seconds()
        elif isinstance(deadline, (int, float)) and not isinstance(deadline, bool):
            remaining = float(deadline) - time.monotonic()
        else:
            remaining = None
        if remaining is not None:
            if remaining <= 0:
                raise TimeoutError("Genius deadline expired before client creation")
            timeout = max(0.1, min(timeout, remaining * 0.5))
        return genius_provider.create_genius_client(
            config.GENIUS_TOKEN,
            timeout=timeout,
            deadline=deadline,
            cancel_event=cancel_event,
        )

    @staticmethod
    def _close_genius_session(genius) -> None:
        """Закрывает HTTP-сессию краткоживущего клиента Genius."""
        close = getattr(genius, "close", None)
        if not callable(close):
            session = getattr(genius, "_session", None)
            close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.warning("Could not close Genius HTTP session.", exc_info=True)

    @staticmethod
    def _plain_lyrics(record: dict[str, Any]) -> str:
        """Извлекает текст песни из записи LRCLIB."""
        plain = record.get("plainLyrics")
        if isinstance(plain, str) and plain.strip():
            return plain.strip()

        synced = record.get("syncedLyrics")
        if not isinstance(synced, str) or not synced.strip():
            return ""

        lines = []
        for line in synced.splitlines():
            cleaned = line.strip()
            if cleaned.startswith("[") and "]" in cleaned:
                cleaned = cleaned.split("]", 1)[1].strip()
            if cleaned:
                lines.append(cleaned)
        return "\n".join(lines)

    def _chat_completion(self, *args, **kwargs):
        """Resolve the module-level completion adapter at call time for compatibility."""
        return chat_completion(*args, **kwargs)

    def _gemini_completion(
        self,
        *,
        model: str,
        system_prompt: str,
        user_prompt: str,
        timeout: float,
        max_output_tokens: int = 360,
    ) -> str:
        """Invoke Gemini via google.genai with graceful ImportError/HTTP REST fallback."""
        api_key = self._gemini_api_key
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is not configured")

        bounded_timeout = float(timeout)
        if not math.isfinite(bounded_timeout) or bounded_timeout <= 0:
            raise TimeoutError("Gemini request deadline expired")
        bounded_timeout = 4.0
        is_gemma = model.casefold().startswith("gemma")

        try:
            from google import genai
            from google.genai import types as genai_types
        except ImportError:
            genai = None
            genai_types = None

        if genai is not None and genai_types is not None:
            client = None
            try:
                http_options = genai_types.HttpOptions(
                    timeout=max(1, int(bounded_timeout * 1000))
                )
                client = genai.Client(api_key=api_key, http_options=http_options)
            except Exception:
                # Never create an SDK client without a bounded HTTP timeout.
                # The requests fallback below preserves the caller's deadline.
                logger.warning(
                    "[MUSIC][LLM][GEMINI_SDK_TIMEOUT_UNAVAILABLE] fallback=rest",
                    exc_info=True,
                )

            if client is not None:
                try:
                    if is_gemma:
                        contents = f"{system_prompt}\n\nЗапрос пользователя: {user_prompt}"
                        gen_config = genai_types.GenerateContentConfig(
                            temperature=0,
                            max_output_tokens=max_output_tokens,
                        )
                    else:
                        contents = user_prompt
                        gen_config = genai_types.GenerateContentConfig(
                            system_instruction=system_prompt,
                            temperature=0,
                            max_output_tokens=max_output_tokens,
                            response_mime_type="application/json",
                        )
                    response = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=gen_config,
                    )
                    return str(getattr(response, "text", "") or "").strip()
                except Exception as exc:
                    status_code = getattr(exc, "status_code", None)
                    if status_code is None:
                        status_code = getattr(
                            getattr(exc, "response", None),
                            "status_code",
                            None,
                        )
                    if status_code is not None:
                        logger.warning(
                            "[MUSIC][LLM][GEMINI_HTTP_ERROR] model=%s status_code=%s",
                            model,
                            status_code,
                        )
                    raise
                finally:
                    close = getattr(client, "close", None)
                    if callable(close):
                        try:
                            close()
                        except Exception:
                            logger.debug(
                                "Could not close Gemini client.",
                                exc_info=True,
                            )

        # Graceful HTTP REST fallback when the SDK is unavailable or cannot enforce a timeout.
        endpoint = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        )
        if is_gemma:
            payload: dict[str, Any] = {
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"text": f"{system_prompt}\n\nЗапрос пользователя: {user_prompt}"}
                        ],
                    }
                ],
                "generationConfig": {
                    "temperature": 0,
                    "maxOutputTokens": max_output_tokens,
                },
            }
        else:
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                "generationConfig": {
                    "temperature": 0,
                    "maxOutputTokens": max_output_tokens,
                    "responseMimeType": "application/json",
                },
            }
        response = requests.post(
            endpoint,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=bounded_timeout,
        )
        try:
            response.raise_for_status()
        except requests.HTTPError:
            logger.warning(
                "[MUSIC][LLM][GEMINI_HTTP_ERROR] model=%s status_code=%s",
                model,
                getattr(response, "status_code", None),
            )
            raise
        data = response.json()
        candidates = data.get("candidates") if isinstance(data, dict) else None
        if not isinstance(candidates, list) or not candidates:
            return ""
        content = candidates[0].get("content") if isinstance(candidates[0], dict) else None
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            return ""
        return "".join(
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict)
        ).strip()

    def _parse_song_query(
        self,
        query: str,
        *,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> dict[str, str | None]:
        """Разделяет название, исполнителя и фрагмент текста, указанные пользователем."""
        return parse_song_query(
            self.client,
            query,
            cancel_event=cancel_event,
            deadline=deadline,
            classifier_model=config.GROQ_CLASSIFIER_MODEL,
            completion=chat_completion,
            logger=logger,
            gemini_completion=self._gemini_completion if self._gemini_api_key else None,
            gemini_models=self._gemini_fast_models,
        )

    def _search_lrclib_provider_outcome(
        self,
        params: dict[str, str],
        *,
        request,
        cancel_event: threading.Event | None,
        deadline: SearchDeadline | None,
    ) -> ProviderOutcome:
        """Compose the LRCLIB provider adapter for the application search flow."""
        return search_lrclib_outcome(
            params,
            request=request,
            cancel_event=cancel_event,
            deadline=deadline,
            logger=logger,
        )

    def _lrclib_request_outcome(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> ProviderOutcome:
        """Выполняет LRCLIB HTTP-запрос, сохраняя тип причины отказа."""
        return request_lrclib_outcome(
            url,
            params=params,
            cancel_event=cancel_event,
            deadline=deadline,
            semaphore=self._lrclib_semaphore,
            rate_lock=self._lrclib_rate_lock,
            get_next_request_at=lambda: self._lrclib_next_request_at,
            set_next_request_at=lambda value: setattr(
                self, "_lrclib_next_request_at", value
            ),
            get_retry_at=lambda: self._lrclib_retry_at,
            set_retry_at=lambda value: setattr(self, "_lrclib_retry_at", value),
            http_get=requests.get,
            request_exception=requests.RequestException,
            parse_http_date=parsedate_to_datetime,
            monotonic=time.monotonic,
            sleep=time.sleep,
            wall_time=time.time,
            logger=logger,
        )

    def _lrclib_request(
        self,
        url: str,
        *,
        params: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ):
        """Совместимый response-or-None контракт для получения трека по ID."""
        outcome = self._lrclib_request_outcome(
            url,
            params=params,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        return outcome.items[0] if outcome.status is ProviderStatus.OK else None

    def _call_genius(
        self,
        method,
        *args,
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        outcome_recorder=None,
        **kwargs,
    ):
        return call_genius(
            method,
            *args,
            semaphore=self._genius_semaphore,
            outcome_recorder=outcome_recorder,
            request_exception=requests.RequestException,
            monotonic=time.monotonic,
            cancel_event=cancel_event,
            deadline=deadline,
            **kwargs,
        )

    def _extract_lyric_queries(
        self,
        raw_query: str,
        *,
        deadline: SearchDeadline | None = None,
    ) -> list[str]:
        """Delegate lyric-clue extraction to the application query planner."""
        return extract_lyric_queries(
            raw_query,
            client=self.client,
            deadline=deadline,
            classifier_model=config.GROQ_CLASSIFIER_MODEL,
            completion=chat_completion,
            logger=logger,
        )

    def resolve_artist_for_track_title(
        self,
        title: str,
        *,
        query_hint: str = "",
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
    ) -> dict[str, str] | None:
        """Resolve a missing provider artist from a track title with bounded LLM I/O."""
        models = self._groq_lyrics_resolver_models
        gemini_models = self._gemini_fast_models if self._gemini_api_key else ()
        if (not self.client or not models) and not gemini_models:
            logger.warning(
                "[MUSIC][LYRICS][TITLE_ARTIST_RESOLVER_SKIPPED] "
                "client_configured=%s groq_model_count=%s gemini_model_count=%s",
                self.client is not None,
                len(models),
                len(gemini_models),
            )
            return None
        logger.info(
            "[MUSIC][LYRICS][TITLE_ARTIST_RESOLVER_STARTED] model_count=%s",
            len(models) + len(gemini_models),
        )
        resolver_deadline = deadline or SearchDeadline.after(3.5)
        result = resolve_artist_for_track_title(
            self.client,
            title,
            query_hint=query_hint,
            classifier_model=models[0] if models else "",
            fallback_models=models[1:],
            completion=chat_completion,
            logger=logger,
            cancel_event=cancel_event,
            deadline=resolver_deadline,
            gemini_completion=self._gemini_completion if self._gemini_api_key else None,
            gemini_models=gemini_models,
        )
        if result is None:
            logger.warning(
                "[MUSIC][LYRICS][TITLE_ARTIST_RESOLVER_UNRESOLVED] "
                "title_length=%s model_count=%s",
                len(str(title or "")),
                len(models),
            )
        return result

    def _resolve_tracks_from_lyrics(
        self,
        lyric_fragment: str,
        *,
        rejected_tracks=None,
        cancel_event: threading.Event | None = None,
        deadline: SearchDeadline | None = None,
        return_status: bool = False,
    ) -> list[dict[str, str]] | tuple[list[dict[str, str]], bool]:
        """Resolve a lyric clue through Gemini fast models first, then Groq."""
        groq_models = self._groq_lyrics_resolver_models
        gemini_models = self._gemini_fast_models if self._gemini_api_key else ()
        if not groq_models and not gemini_models:
            return ([], False) if return_status else []
        candidates, is_nonsense = resolve_tracks_from_lyrics_with_status(
            self.client,
            lyric_fragment,
            classifier_model=groq_models[0] if groq_models else "",
            fallback_models=groq_models[1:] if groq_models else (),
            completion=chat_completion,
            logger=logger,
            rejected_tracks=rejected_tracks,
            cancel_event=cancel_event,
            deadline=deadline,
            gemini_completion=self._gemini_completion if gemini_models else None,
            gemini_models=gemini_models,
        )
        return (candidates, is_nonsense) if return_status else candidates
