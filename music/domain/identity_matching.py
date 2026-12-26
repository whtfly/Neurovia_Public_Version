"""Pure parsing and comparison helpers for provider track identity."""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from music.domain.metadata_sanitizer import (
    clean_artist_name,
    sanitize_track_metadata,
    split_collaborator_artists,
)
from music.domain.text_normalization import (
    normalize_match_text,
    transliterate_phonetic_ru_en,
    transliterate_words,
)


def _artist_identity_keys(value: object) -> set[str]:
    """Return exact normalized and transliterated keys for each collaborator."""
    keys: set[str] = set()
    for artist in split_collaborator_artists(value):
        normalized = normalize_match_text(artist)
        if not normalized:
            continue
        keys.add(normalized)
        compact = re.sub(r"[\W_]+", "", normalized)
        if compact:
            keys.add(compact)
        phonetic = transliterate_phonetic_ru_en(artist)
        latin = transliterate_words(artist)
        keys.add(normalize_match_text(phonetic))
        keys.add(normalize_match_text(latin))
        keys.add(normalize_match_text(transliterate_words(phonetic)))
        keys.add(normalize_match_text(transliterate_phonetic_ru_en(latin)))
    return {key for key in keys if key}


def _collaborators_share_identity(expected: object, actual: object) -> bool:
    """Match a shared collaborator across punctuation and common transliterations."""
    return bool(
        _artist_identity_keys(expected).intersection(_artist_identity_keys(actual))
    )


def title_identity_variants(value: object) -> tuple[str, ...]:
    """Return title forms without treating version labels as song titles.

    Feature credits and editorial labels may be omitted by providers. A
    parenthetical alternate title in another script is also a valid comparison
    form; recording-version labels remain attached to the title identity.
    """
    title = str(value or "").strip()
    if not title:
        return ()

    # yt-dlp commonly appends these labels without brackets. They describe
    # the upload, not the recording title, and must not poison identity overlap.
    title = re.sub(
        r"\s+(?:official\s+(?:audio|video|music\s+video)|"
        r"lyric(?:s)?(?:\s+video)?|music\s+video)$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()
    # Providers vary between "feat.", "ft." and "featuring" for the same
    # collaborator credit. It is metadata, not part of the recording title.
    title = re.sub(
        r"\s+(?:feat(?:uring)?|ft)\.?\s+.+$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()
    if not title:
        return ()
    variants = [title]

    def strip_non_version_annotation(match: re.Match[str]) -> str:
        label = match.group(1) or match.group(2) or ""
        normalized_label = normalize_match_text(label)
        is_recording_version = any(
            re.search(rf"(?<!\w)(?:{pattern})(?!\w)", normalized_label)
            for pattern in _VERSION_MARKER_PATTERNS
        )
        return match.group(0) if is_recording_version else " "

    # Providers append editorial labels (Lyrics, Official Audio) and album
    # context (e.g. Castles 2) to titles. They are not recording versions.
    base_title = re.sub(
        r"\s*[\(\[]([^\)\]]*)[\)\]]",
        strip_non_version_annotation,
        title,
    )
    base_title = " ".join(base_title.split()).strip(" -–—:")
    if base_title and base_title not in variants:
        variants.append(base_title)

    # Some lyric/catalog providers store a translated title in parentheses.
    # Treat it as an alternate title only when it is clearly in another script;
    # same-script parentheticals are often album/edition metadata.
    if base_title:
        labels = re.findall(r"[\(\[]([^\)\]]*)[\)\]]", title)
        base_has_cyrillic = bool(re.search(r"[А-Яа-яЁё]", base_title))
        for label in labels:
            label = label.strip()
            label_has_cyrillic = bool(re.search(r"[А-Яа-яЁё]", label))
            normalized_label = normalize_match_text(label)
            is_editorial = bool(
                re.search(
                    r"\b(?:feat|ft|featuring|prod|official|audio|video|lyrics?|album|"
                    r"edition|deluxe|volume|vol|version|ep|single)\b",
                    normalized_label,
                )
            )
            is_version = any(
                re.search(rf"(?<!\w)(?:{pattern})(?!\w)", normalized_label)
                for pattern in _VERSION_MARKER_PATTERNS
            )
            if (
                label
                and base_has_cyrillic != label_has_cyrillic
                and not is_editorial
                and not is_version
                and not re.search(r"\d", label)
                and len(normalized_label.split()) >= 2
                and label not in variants
            ):
                variants.append(label)
    if _title_version_markers(title):

        def remove_version_label(match: re.Match[str]) -> str:
            label = normalize_match_text(match.group(1) or match.group(2))
            if any(
                re.search(rf"(?<!\w)(?:{pattern})(?!\w)", label)
                for pattern in _VERSION_MARKER_PATTERNS
            ):
                return " "
            return match.group(0)

        base_title = re.sub(
            r"\s*[\(\[]([^\)\]]*)[\)\]]",
            remove_version_label,
            title,
        )
        for pattern in _VERSION_MARKER_PATTERNS:
            base_title = re.sub(
                rf"(?:\s[-–—:]\s|\s)(?:{pattern})$",
                "",
                base_title,
                flags=re.IGNORECASE,
            )
        base_title = " ".join(base_title.split()).strip(" -–—:")
        if base_title and base_title not in variants:
            variants.append(base_title)
    return tuple(variants)


_VERSION_MARKER_PATTERNS = (
    r"acoustic",
    r"a\s+cappella",
    r"cover",
    r"demo",
    r"edit",
    r"extended",
    r"instrumental",
    r"karaoke",
    r"live",
    r"nightcore",
    r"piano",
    r"remix",
    r"remaster(?:ed)?",
    r"slowed(?:\s*(?:\+|and)?\s*reverb)?",
    r"speed\s*up",
    r"sped(?:\s+up)?",
    r"mashup",
    r"bass\s*boosted",
    r"reverb",
    r"8d(?:\s+audio)?",
    r"parody",
    r"stripped",
    r"unplugged",
    r"акустическ\w*",
    r"кавер",
    r"демо",
    r"инструментал\w*",
    r"минусовк\w*",
    r"караоке",
    r"ремикс",
    r"ремастер\w*",
    r"замедлен\w*",
    r"ускорен\w*",
    r"пароди\w*",
)


def _title_version_markers(value: object) -> frozenset[str]:
    """Extract version labels from parentheticals and explicit title suffixes."""
    raw_text = str(value or "")
    text = normalize_match_text(raw_text)
    if not text:
        return frozenset()

    labels = re.findall(r"\(([^()]*)\)|\[([^\]]*)\]", raw_text)
    markers: set[str] = set()
    for first, second in labels:
        label = normalize_match_text(first or second)
        for pattern in _VERSION_MARKER_PATTERNS:
            match = re.search(rf"(?<!\w)(?:{pattern})(?!\w)", label)
            if match:
                markers.add(match.group(0))

    # Recognize unbracketed version suffixes, not ordinary title words.
    for pattern in _VERSION_MARKER_PATTERNS:
        match = re.search(rf"(?:\s[-–—:]\s|\s)(?:{pattern})$", text)
        if match:
            marker = re.sub(r"^[\s\-–—:]+", "", match.group(0)).strip()
            markers.add(marker)
    return frozenset(markers)


def title_versions_compatible(expected: object, actual: object) -> bool:
    """Reject comparisons that silently cross an explicit recording version."""
    return _title_version_markers(expected) == _title_version_markers(actual)


def _identity_normalize(value: object) -> str:
    """Normalize harmless spelling variants used by English-speaking providers."""
    normalized = normalize_match_text(value)
    return re.sub(r"\bfavourite\b", "favorite", normalized)


def _identity_tokens(value: object) -> set[str]:
    """Keep one-character title tokens: short titles are valid identities."""
    return set(_identity_normalize(value).split())


def _identity_similarity(expected: object, actual: object) -> float:
    expected_text = _identity_normalize(expected)
    actual_text = _identity_normalize(actual)
    if not expected_text or not actual_text:
        return 0.0
    # Providers inconsistently insert spaces or punctuation inside artist names.
    # A compact Unicode-aware form makes harmless formatting differences exact.
    compact_expected = re.sub(r"[\W_]+", "", expected_text)
    compact_actual = re.sub(r"[\W_]+", "", actual_text)
    if compact_expected and compact_expected == compact_actual:
        return 1.0
    expected_tokens = _identity_tokens(expected_text)
    actual_tokens = _identity_tokens(actual_text)
    shared = expected_tokens & actual_tokens
    precision = len(shared) / len(actual_tokens) if actual_tokens else 0.0
    recall = len(shared) / len(expected_tokens) if expected_tokens else 0.0
    token_f1 = (
        2 * precision * recall / (precision + recall) if precision + recall else 0.0
    )
    sequence = SequenceMatcher(None, expected_text, actual_text).ratio()
    expected_translit = transliterate_words(expected_text, min_token_length=3)
    actual_translit = transliterate_words(actual_text, min_token_length=3)
    translit_sequence = SequenceMatcher(
        None, expected_translit, actual_translit
    ).ratio()
    phonetic_sequence = SequenceMatcher(
        None,
        transliterate_phonetic_ru_en(expected_text),
        transliterate_phonetic_ru_en(actual_text),
    ).ratio()
    expected_translit_tokens = set(expected_translit.split())
    actual_translit_tokens = set(actual_translit.split())
    shared_translit = expected_translit_tokens & actual_translit_tokens
    translit_precision = (
        len(shared_translit) / len(actual_translit_tokens)
        if actual_translit_tokens
        else 0.0
    )
    translit_recall = (
        len(shared_translit) / len(expected_translit_tokens)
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
    return max(token_f1, sequence, translit_sequence, translit_f1, phonetic_sequence)


def evaluate_candidate_identity(
    track: dict,
    expected: dict | None,
    *,
    query: str = "",
) -> dict:
    """Classify track identity using symmetric title and artist evidence."""
    expected = expected or {}
    raw_expected_title = str(expected.get("title") or query or "").strip()
    raw_actual_title = str(
        track.get("provider_title") or track.get("title") or ""
    ).strip()
    canonical_actual_title = str(
        track.get("canonical_title")
        or sanitize_track_metadata(
            raw_actual_title,
            track.get("canonical_artist") or track.get("artist"),
        ).canonical_title
    )
    canonical_expected_title = sanitize_track_metadata(
        raw_expected_title, preserve_parsed_artist=False
    ).canonical_title
    expected_artist = str(
        clean_artist_name(
            expected.get("canonical_artist") or expected.get("artist")
        )
        or expected.get("artist")
        or ""
    ).strip()
    # Canonical metadata may intentionally strip upload/version annotations.
    # Use the provider's original title for version compatibility so a live,
    # remix, cover, or acoustic recording cannot pass merely because its
    # canonical title was normalized back to the studio title.
    if not title_versions_compatible(raw_expected_title, raw_actual_title):
        # Lyrics/catalog resolution can intentionally point to the canonical
        # base song while the only audio upload carries a verified version label.
        # Accept that mapping only when the provider's canonical title is an
        # exact match and its artist metadata has already been verified.
        canonical_title_match = (
            normalize_match_text(canonical_actual_title)
            == normalize_match_text(canonical_expected_title)
        )
        if not (
            canonical_title_match
            and track.get("artist_verified") is True
        ):
            return {"status": "rejected", "reason": "title_mismatch"}

    normalized_artist = normalize_match_text(expected_artist)
    raw_actual_variants = title_identity_variants(raw_actual_title)
    actual_variants = []
    for actual_variant in raw_actual_variants:
        normalized_actual = normalize_match_text(actual_variant)
        if normalized_artist:
            stripped = re.sub(
                rf"^{re.escape(normalized_artist)}\s+",
                "",
                normalized_actual,
                count=1,
            )
            if stripped != normalized_actual:
                normalized_actual = stripped
            else:
                # A provider may transliterate or deobfuscate the artist prefix.
                # Compare the prefix independently before removing it from the
                # title; otherwise a valid mixed-script artist looks unrelated.
                prefix_match = re.match(
                    r"^\s*(.+?)\s+[-–—:]\s+(.+)$",
                    actual_variant,
                )
                if (
                    prefix_match
                    and _identity_similarity(expected_artist, prefix_match.group(1))
                    >= 0.84
                ):
                    normalized_actual = normalize_match_text(prefix_match.group(2))
        actual_variants.append(normalized_actual)

    title_match = False
    for expected_variant in title_identity_variants(canonical_expected_title):
        expected_tokens = _identity_tokens(expected_variant)
        if not expected_tokens:
            continue
        translit_expected = _identity_tokens(
            transliterate_words(
                _identity_normalize(expected_variant), min_token_length=3
            )
        )
        phonetic_expected = _identity_tokens(
            transliterate_phonetic_ru_en(_identity_normalize(expected_variant))
        )
        minimum_overlap = 1.0 if len(expected_tokens) == 1 else 0.8
        translit_minimum = 1.0 if len(translit_expected) == 1 else 0.8

        for actual_title in actual_variants:
            actual_tokens = _identity_tokens(actual_title)
            if not actual_tokens:
                continue
            shared = expected_tokens & actual_tokens
            precision = len(shared) / len(actual_tokens)
            recall = len(shared) / len(expected_tokens)
            translit_actual = _identity_tokens(
                transliterate_words(
                    _identity_normalize(actual_title), min_token_length=3
                )
            )
            translit_shared = translit_expected & translit_actual
            translit_precision = (
                len(translit_shared) / len(translit_actual) if translit_actual else 0.0
            )
            translit_recall = (
                len(translit_shared) / len(translit_expected)
                if translit_expected
                else 0.0
            )
            phonetic_actual = _identity_tokens(
                transliterate_phonetic_ru_en(_identity_normalize(actual_title))
            )
            phonetic_shared = phonetic_expected & phonetic_actual
            phonetic_precision = (
                len(phonetic_shared) / len(phonetic_actual) if phonetic_actual else 0.0
            )
            phonetic_recall = (
                len(phonetic_shared) / len(phonetic_expected)
                if phonetic_expected
                else 0.0
            )
            if (
                min(precision, recall) >= minimum_overlap
                or min(translit_precision, translit_recall) >= translit_minimum
                or (
                    phonetic_expected
                    and min(phonetic_precision, phonetic_recall)
                    >= (1.0 if len(phonetic_expected) == 1 else 0.8)
                )
            ):
                title_match = True
                break
        if title_match:
            break

    if not title_match:
        return {"status": "rejected", "reason": "title_mismatch"}

    if not expected_artist:
        return {"status": "confirmed", "reason": "title_match"}

    # Keep the original provider title; title variants may have had the artist
    # prefix stripped solely for title comparison.
    provider_title = str(track.get("provider_title") or "").strip()
    actual_title_for_artist = (
        provider_title
        if provider_title
        else raw_actual_variants[0]
        if raw_actual_variants
        else ""
    )
    provider_labels = {"youtube", "soundcloud", "vk"}
    artist = str(
        clean_artist_name(track.get("canonical_artist") or track.get("artist")) or ""
    ).strip()
    channel = str(clean_artist_name(track.get("channel")) or "").strip()
    artist_verified_flag = track.get("artist_verified")
    if artist_verified_flag is None:
        artist_verified_flag = bool(artist)
    channel_verified = (
        bool(channel and not track.get("is_flat"))
        if track.get("artist_verified") is None
        else bool(channel and artist_verified_flag and not track.get("is_flat"))
    )
    has_artist_metadata = bool(
        artist
        and artist_verified_flag
        and _identity_normalize(artist) not in provider_labels
    ) or bool(channel_verified and _identity_normalize(channel) not in provider_labels)
    channel_artist = re.sub(
        r"(?:[\s_-]+)?(?:official|topic|vevo|records|recordings)$",
        "",
        _identity_normalize(channel or artist),
    ).strip()
    artist_evidence = [artist] if artist and artist_verified_flag else []
    if channel_verified and channel_artist:
        artist_evidence.append(channel_artist)
    artist_evidence = [
        value
        for value in artist_evidence
        if value and _identity_normalize(value) not in provider_labels
    ]
    artist_score = (
        max(_identity_similarity(expected_artist, value) for value in artist_evidence)
        if artist_evidence
        else 0.4
    )
    expected_collaborators = clean_artist_name(expected_artist) or expected_artist
    actual_collaborators = clean_artist_name(artist) or artist
    if _collaborators_share_identity(expected_collaborators, actual_collaborators):
        artist_score = max(artist_score, 0.86)
        has_artist_metadata = True
    if has_artist_metadata:
        if artist_score < 0.84:
            return {"status": "rejected", "reason": "artist_mismatch"}
        return {"status": "confirmed", "reason": "artist_match"}

    expected_artist_tokens = _identity_tokens(expected_artist)
    title_artist_tokens = _identity_tokens(actual_title_for_artist)
    translit_artist_tokens = _identity_tokens(
        transliterate_words(_identity_normalize(expected_artist), min_token_length=3)
    )
    translit_title_tokens = _identity_tokens(
        transliterate_words(
            _identity_normalize(actual_title_for_artist), min_token_length=3
        )
    )
    phonetic_artist_tokens = _identity_tokens(
        transliterate_phonetic_ru_en(_identity_normalize(expected_artist))
    )
    phonetic_title_tokens = _identity_tokens(
        transliterate_phonetic_ru_en(_identity_normalize(actual_title_for_artist))
    )
    if (
        (expected_artist_tokens and expected_artist_tokens <= title_artist_tokens)
        or (translit_artist_tokens and translit_artist_tokens <= translit_title_tokens)
        or (phonetic_artist_tokens and phonetic_artist_tokens <= phonetic_title_tokens)
    ):
        return {"status": "confirmed", "reason": "artist_in_title"}
    return {"status": "uncertain", "reason": "artist_metadata_missing"}
