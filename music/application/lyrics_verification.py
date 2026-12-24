"""Lyrics candidate verification and AI-assisted lyric matching."""

import logging
import re
import threading
import time
from difflib import SequenceMatcher
from typing import Any
from music.domain.lyrics_matching import _normalise
from music.domain.verification import clean_genius_lyrics, verify_lyric_fragment

logger = logging.getLogger("music.lyrics")

LYRIC_CANDIDATE_VERIFY_LIMIT = 8
LYRIC_AI_VERIFY_TIMEOUT_SECONDS = 10.0


class LyricsVerificationMixin:
    """Owns phrase-level and AI-assisted verification of lyrics candidates."""

    def _local_batch_matches(
        self,
        clues: list[str],
        candidates: list[tuple[int, dict[str, str], str]],
    ) -> set[int]:
        """Keep only candidates with an ordered phrase match."""
        matched: set[int] = set()
        for number, _candidate, excerpt in candidates:
            if any(verify_lyric_fragment(clue, excerpt).matched for clue in clues[:3]):
                matched.add(number)
        return matched

    @staticmethod
    def _genius_result_matches_candidate(song, candidate: dict[str, str]) -> bool:
        """Reject a Genius lookup that resolved to different track metadata."""
        returned_title = str(getattr(song, "title", "") or "").strip()
        returned_artist = str(getattr(song, "artist", "") or "").strip()
        if not returned_title and not returned_artist:
            # Older test doubles may expose lyrics only. The lyric
            # phrase check remains mandatory for these responses.
            return True

        def similarity(left: str, right: str) -> float:
            left_normalized = _normalise(left)
            right_normalized = _normalise(right)
            if not left_normalized or not right_normalized:
                return 0.0
            if (
                left_normalized == right_normalized
                or left_normalized in right_normalized
                or right_normalized in left_normalized
            ):
                # Genius may include featured artists or version subtitles in
                # the fetched metadata while the search candidate has primary
                # artist/canonical title only.
                return 1.0
            return SequenceMatcher(None, left_normalized, right_normalized).ratio()

        expected_title = str(candidate.get("title", ""))
        expected_artist = str(candidate.get("artist", ""))
        if returned_title and similarity(expected_title, returned_title) < 0.78:
            return False
        if returned_artist and similarity(expected_artist, returned_artist) < 0.72:
            return False
        return True

    @staticmethod
    def _candidate_lyric_excerpt(
        clues: list[str], lyrics: str, limit: int = 1100
    ) -> str:
        """Возвращает короткий фрагмент текста вокруг наиболее сильного совпадения."""
        words = _normalise(lyrics).split()
        clue_words = {
            word for clue in clues for word in _normalise(clue).split() if len(word) > 2
        }
        positions = [index for index, word in enumerate(words) if word in clue_words]
        if positions:
            center = positions[0]
            start = max(0, center - 45)
            excerpt_words = words[start : start + 180]
            excerpt = " ".join(excerpt_words)
        else:
            excerpt = " ".join(words[:180])
        return excerpt[:limit]

    def _ai_verify_lyrics(
        self,
        clues: list[str],
        lyrics: str,
        *,
        deadline: float | None = None,
    ) -> bool:
        """Compatibility verifier for one lyric record with a bounded AI call."""
        if not self.client:
            return any(
                verify_lyric_fragment(clue, lyrics).matched
                for clue in clues[:3]
            )
        if not lyrics or deadline is not None and time.monotonic() >= deadline:
            return False
        timeout = LYRIC_AI_VERIFY_TIMEOUT_SECONDS
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return False
        try:
            response = self._chat_completion(
                self.client,
                model=self._groq_classifier_model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Ты проверяешь, действительно ли фраза пользователя встречается "
                            "в тексте песни. Сравнивай слова и порядок слов. Допускай небольшие "
                            "ошибки распознавания речи, опечатки и фонетически близкие варианты. "
                            "Не считай совпадением просто похожую тему, настроение или смысл. "
                            "Если в тексте нет достаточно близкой строки, отвечай НЕТ. "
                            "Верни строго одно слово: ДА или НЕТ."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            "Возможные фрагменты, которые вспомнил пользователь:\n"
                            + "\n".join(f"- {clue}" for clue in clues[:3])
                            + "\n\nПолный текст найденной песни:\n"
                            + lyrics[:14000]
                        ),
                    },
                ],
                temperature=0,
                max_completion_tokens=8,
                reasoning_effort="low",
                timeout=timeout,
            )
            answer = (response.choices[0].message.content or "").strip().upper()
            return answer.startswith("ДА") or answer.startswith("YES")
        except Exception:
            logger.warning(
                "Проверка текста через ИИ не удалась; использую локальную проверку.",
                exc_info=True,
            )
            return any(
                verify_lyric_fragment(clue, lyrics).matched
                for clue in clues[:3]
            )

    def _batch_ai_verify_lyrics(
        self,
        clues: list[str],
        candidates: list[tuple[int, dict[str, str], str]],
        *,
        deadline: float | None = None,
    ) -> set[int]:
        """Проверяет сомнительных кандидатов Genius одним компактным запросом к модели."""
        if not candidates:
            return set()
        if not self.client or (deadline is not None and time.monotonic() >= deadline):
            return self._local_batch_matches(clues, candidates)

        timeout = LYRIC_AI_VERIFY_TIMEOUT_SECONDS
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            return self._local_batch_matches(clues, candidates)

        candidate_blocks = []
        for number, candidate, excerpt in candidates:
            candidate_blocks.append(
                f"{number}. {candidate['artist']} — {candidate['title']}\n"
                f"Фрагмент текста: {excerpt}"
            )

        try:
            completion = self._chat_completion
            response = completion(
                self.client,
                model=self._groq_classifier_model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "Ты проверяешь, в какой из предложенных песен действительно "
                            "есть строка, которую приблизительно вспомнил пользователь. "
                            "Сравнивай слова и их порядок, допускай небольшие ошибки "
                            "распознавания речи и фонетически близкие формы. Не считай "
                            "совпадением только общую тему или похожий смысл. "
                            "Верни ТОЛЬКО номера подходящих песен через запятую. "
                            "Если ни одна не подходит, верни NONE."
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            "Фрагменты, которые вспомнил пользователь:\n"
                            + "\n".join(f"- {clue}" for clue in clues[:3])
                            + "\n\nКандидаты:\n"
                            + "\n\n".join(candidate_blocks)
                        ),
                    },
                ],
                temperature=0,
                max_completion_tokens=48,
                reasoning_effort="low",
                timeout=timeout,
            )
            answer = (response.choices[0].message.content or "").strip()
            if answer.upper() == "NONE":
                return set()
            allowed = {number for number, _, _ in candidates}
            selected = {
                int(value)
                for value in re.findall(r"\b\d+\b", answer)
                if int(value) in allowed
            }
            return selected
        except Exception:
            logger.warning(
                "Пакетная проверка текстов через ИИ не удалась; "
                "использую локальную проверку совпадений.",
                exc_info=True,
            )
            return self._local_batch_matches(clues, candidates)

    def _verify_lyric_candidates(
        self,
        genius: Any,
        candidates: list[dict[str, str]],
        clues: list[str],
        cancel_event: threading.Event | None = None,
        deadline: float | None = None,
        outcome_recorder=None,
    ) -> list[dict[str, str]]:
        """Verify every bounded Genius candidate using ordered lyric evidence."""
        dropped_candidates = max(0, len(candidates) - LYRIC_CANDIDATE_VERIFY_LIMIT)
        if dropped_candidates:
            logger.info(
                "Genius lyric candidates limited | received=%s verifying=%s dropped=%s",
                len(candidates),
                LYRIC_CANDIDATE_VERIFY_LIMIT,
                dropped_candidates,
            )

        verified_scores: dict[int, int] = {}
        verified_lyrics: dict[int, str] = {}
        verified_clues: dict[int, list[str]] = {}
        verification_status: dict[int, str] = {}
        ai_candidates: list[tuple[int, dict[str, str], str]] = []
        ai_full_lyrics: dict[int, str] = {}
        ai_clues: dict[int, list[str]] = {}
        dropped_by_reason: dict[str, int] = {}

        def record_drop(reason: str, count: int = 1) -> None:
            """Count candidates rejected for one verification reason."""
            dropped_by_reason[reason] = dropped_by_reason.get(reason, 0) + count

        for position, candidate in enumerate(
            candidates[:LYRIC_CANDIDATE_VERIFY_LIMIT],
            start=1,
        ):
            if (cancel_event is not None and cancel_event.is_set()) or (
                deadline is not None and time.monotonic() >= deadline
            ):
                remaining = (
                    min(len(candidates), LYRIC_CANDIDATE_VERIFY_LIMIT) - position + 1
                )
                record_drop("deadline_or_cancelled", remaining)
                break
            try:
                song = self._call_genius(
                    genius.search_song,
                    candidate["title"],
                    candidate["artist"],
                    cancel_event=cancel_event,
                    deadline=deadline,
                    outcome_recorder=outcome_recorder,
                )
                if song and not self._genius_result_matches_candidate(song, candidate):
                    record_drop("genius_metadata_mismatch")
                    logger.info(
                        "[MUSIC][LYRICS][GENIUS_METADATA_MISMATCH] "
                        "expected=%r — %r returned=%r — %r",
                        candidate.get("artist", ""),
                        candidate.get("title", ""),
                        getattr(song, "artist", ""),
                        getattr(song, "title", ""),
                    )
                    continue

                lyrics = clean_genius_lyrics(
                    getattr(song, "lyrics", "") if song else ""
                )
                if not lyrics:
                    record_drop("lyrics_unavailable")
                    continue

                candidate_label = (
                    f"{candidate.get('artist', '')} {candidate.get('title', '')}"
                )
                if len(lyrics) > 18000 or re.search(
                    r"(?:новинки|трек[\s-]?лист|track[\s-]?list|"
                    r"релизы\s+недели|weekly\s+releases|compilation)",
                    candidate_label,
                    flags=re.IGNORECASE,
                ):
                    record_drop("compilation_or_tracklist")
                    continue

                results = {clue: verify_lyric_fragment(clue, lyrics) for clue in clues}
                matched_clues = [
                    clue for clue, result in results.items() if result.matched
                ]
                best_score = max(
                    (result.score for result in results.values()),
                    default=0.0,
                )
                if matched_clues:
                    verified_scores[position] = len(matched_clues)
                    verified_lyrics[position] = lyrics
                    verified_clues[position] = matched_clues
                    verification_status[position] = "confirmed"
                    continue

                single_word_clues = [
                    clue
                    for clue, result in results.items()
                    if len(_normalise(clue).split()) == 1 and result.score >= 0.60
                ]
                if 0.55 <= best_score <= 0.80:
                    remaining = (
                        deadline - time.monotonic() if deadline is not None else 0.0
                    )
                    if remaining >= 2.5 and self.client:
                        ai_candidates.append(
                            (
                                position,
                                candidate,
                                self._candidate_lyric_excerpt(clues, lyrics),
                            )
                        )
                        ai_full_lyrics[position] = lyrics
                        ai_clues[position] = [
                            clue
                            for clue, result in results.items()
                            if result.score == best_score
                        ]
                        continue
                    # A one-word ASR clue remains selectable as medium confidence;
                    # it is never promoted to a deterministic phrase confirmation.
                    if single_word_clues:
                        verified_scores[position] = 1
                        verified_lyrics[position] = lyrics
                        verified_clues[position] = single_word_clues
                        verification_status[position] = "uncertain"
                        continue
                record_drop("lyric_mismatch")
            except Exception as exc:
                transient_errors = getattr(
                    self,
                    "_genius_transient_errors",
                    (TimeoutError, ConnectionError),
                )
                provider_retryable = (
                    getattr(exc, "status_code", None) in {403, 429, 503}
                    or getattr(exc, "retryable", False) is True
                )
                if isinstance(exc, transient_errors) or provider_retryable:
                    remaining = (
                        min(len(candidates), LYRIC_CANDIDATE_VERIFY_LIMIT)
                        - position
                        + 1
                    )
                    record_drop("provider_timeout", remaining)
                    logger.warning(
                        "Genius candidate verification stopped after a timeout "
                        "or connection failure (%s).",
                        type(exc).__name__,
                    )
                    break
                record_drop("provider_error")
                logger.warning(
                    "Could not fetch lyrics for Genius candidate (%s — %s).",
                    candidate.get("artist", ""),
                    candidate.get("title", ""),
                    exc_info=True,
                )

        if ai_candidates and cancel_event is not None and cancel_event.is_set():
            record_drop("deadline_or_cancelled", len(ai_candidates))
            ai_candidates = []

        if ai_candidates:
            if deadline is not None and deadline - time.monotonic() >= 2.5:
                ai_verified = self._batch_ai_verify_lyrics(
                    clues,
                    ai_candidates,
                    deadline=deadline,
                )
                for position, _candidate, _excerpt in ai_candidates:
                    if position in ai_verified:
                        verified_scores[position] = 1
                        verified_lyrics[position] = ai_full_lyrics[position]
                        verified_clues[position] = ai_clues[position]
                        verification_status[position] = "confirmed"
                    else:
                        record_drop("ai_verification_rejected")
            else:
                for position, _candidate, _excerpt in ai_candidates:
                    if any(
                        len(_normalise(clue).split()) == 1
                        for clue in ai_clues[position]
                    ):
                        verified_scores[position] = 1
                        verified_lyrics[position] = ai_full_lyrics[position]
                        verified_clues[position] = ai_clues[position]
                        verification_status[position] = "uncertain"
                    else:
                        record_drop("ai_deadline_expired")

        ranked_positions = sorted(
            verified_scores,
            key=lambda position: (-verified_scores[position], position),
        )
        verified_candidates = []
        for position in ranked_positions:
            if not 1 <= position <= min(len(candidates), LYRIC_CANDIDATE_VERIFY_LIMIT):
                continue
            if not _normalise(verified_lyrics[position]):
                continue
            candidate = dict(candidates[position - 1])
            candidate["_verified_lyrics"] = verified_lyrics[position]
            candidate["_verified_clues"] = verified_clues[position]
            candidate["_verification_status"] = verification_status.get(
                position, "confirmed"
            )
            candidate["_match_score"] = max(
                (
                    verify_lyric_fragment(clue, verified_lyrics[position]).score
                    for clue in verified_clues[position]
                ),
                default=0.0,
            )
            verified_candidates.append(candidate)

        if dropped_candidates:
            dropped_by_reason["candidate_limit"] = dropped_candidates
        logger.info(
            "[MUSIC][LYRICS][VERIFY] received=%s verified=%s dropped_by_reason=%s",
            len(candidates),
            len(verified_candidates),
            dropped_by_reason,
        )
        return verified_candidates
