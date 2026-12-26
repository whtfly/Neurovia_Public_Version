"""Helpers for keeping short music-search follow-ups in context."""

from __future__ import annotations

import re


_MUSIC_CORRECTION_MARKERS = (
    "не та",
    "не тот",
    "не то",
    "не она",
    "не подходит",
    "мимо",
    "нет не та",
    "это не то",
    "не та песня",
    "не тот трек",
    "это другая",
    "это не та",
    "нет моей песни",
    "нет моей песенки",
    "другая песня",
    "другой трек",
    "там еще",
    "там ещё",
    "там поется",
    "там поётся",
    "еще поется",
    "ещё поётся",
    "еще поет",
    "ещё поёт",
    "ищи по этим словам",
    "по этим словам",
    "в ней еще",
    "в ней ещё",
)

_MUSIC_FEEDBACK_ONLY = {
    "не та",
    "не тот",
    "не то",
    "не она",
    "не подходит",
    "мимо",
    "нет не та",
    "это не то",
    "не та песня",
    "не тот трек",
    "это другая",
    "это не та",
    "нет моей песни",
    "нет моей песенки",
    "другая",
    "другой",
    "неа",
    "нет",
    "неправильно",
}

_KEYBOARD_ROWS = (
    "qwertyuiop",
    "asdfghjkl",
    "zxcvbnm",
    "йцукенгшщзхъ",
    "фывапролджэ",
    "ячсмитьбю",
)
_KEYBOARD_SEQUENCES = tuple(
    seq[index : index + 5]
    for row in _KEYBOARD_ROWS
    for seq in (row, row[::-1])
    for index in range(len(row) - 4)
)


def normalize_music_text(text: str) -> str:
    """Normalize punctuation and spacing while preserving words."""
    text = (text or "").lower().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def is_gibberish_or_spam_input(text: str) -> bool:
    """Reject only inputs that cannot represent a searchable music query."""
    raw = (text or "").strip()
    if not raw or raw.startswith("/"):
        return True
    if any("\u2800" <= character <= "\u28ff" for character in raw):
        return True
    return not any(character.isalnum() for character in raw)


def is_keyboard_spam_input(text: str) -> bool:
    """Identify keyboard mashes that should use direct audio search, not AI."""
    raw = (text or "").strip()
    if is_gibberish_or_spam_input(raw):
        return False

    normalized = normalize_music_text(raw)
    compact = "".join(character for character in raw.casefold() if character.isalpha())
    if len(compact) < 5:
        return False

    if any(
        marker in normalized
        for marker in ("ghbdtn", "руддщ", "qwerty", "фывапролдж")
    ):
        return True

    if re.search(r"(.)\1{2,}", compact):
        return True

    keyboard_coordinates = {
        character: (row_index, column_index)
        for row_index, row in enumerate(_KEYBOARD_ROWS)
        for column_index, character in enumerate(row)
    }
    for token in normalized.split():
        if any(sequence in token for sequence in _KEYBOARD_SEQUENCES):
            return True
        adjacent_pairs = list(zip(token, token[1:]))
        if adjacent_pairs:
            keyboard_adjacent = sum(
                left in keyboard_coordinates
                and right in keyboard_coordinates
                and keyboard_coordinates[left][0] == keyboard_coordinates[right][0]
                and abs(
                    keyboard_coordinates[left][1] - keyboard_coordinates[right][1]
                ) == 1
                for left, right in adjacent_pairs
            )
            if keyboard_adjacent / len(adjacent_pairs) > 0.6:
                return True

    letters = [character for character in compact if character.isalpha()]
    vowels = set("aeiouyаеёиоуыэюя")
    if (
        len(letters) >= 6
        and sum(character in vowels for character in letters) / len(letters) < 0.15
    ):
        return True

    return False


def clean_music_clue(text: str) -> str:
    """Remove chat commands and correction wording, keeping the lyric clue."""
    clue = (text or "").strip()
    # Remove a bot-generated Shazam/search label when users copy its result.
    clue = re.sub(
        r"^\s*(?:🎵\s*)?наш[её]л\s*:\s*",
        "",
        clue,
        flags=re.IGNORECASE,
    )

    # Remove conversational correction wording before the actual clue.
    clue = re.sub(
        r"^\s*(?:не\s+(?:та|тот|то|она)|нет|это\s+другая)\s*[,—-]?\s*"
        # Strip a correction only when it explicitly introduces a clue.
        # This preserves legitimate titles such as "Не та песня".
        r"(?=(?:там|еще|ещё|поется|поётся|поет|поёт|про)\b)"
        r"(?:там\s+)?(?:(?:еще|ещё)\s+)?"
        r"(?:(?:поется|поётся|поет|поёт)\s+)?(?:про\s+)?",
        "",
        clue,
        flags=re.IGNORECASE,
    )

    # Keep only the words after an explicit lyric-introduction phrase.
    clue = re.sub(
        r"^.*?\b(?:еще|ещё)\s+(?:поется|поётся|поет|поёт)\b\s*",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^.*?\bпо\s+этим\s+словам\b\s*",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^\s*(?:(?:ну|а|да|привет|здравствуй|здравствуйте|слушай|пожалуйста)\s+)*"
        r"(?:спой|кинь|скинь|найди|найти|ищи|искать|ищу|скачай|отправь)\s+"
        r"(?:(?:мне|эту|этот|эти|это|этого|новую)\s+)*"
        r"(?:пес\w*|трек\w*|музык\w*)\s+",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^\s*(?:искать|найти|найди|ищи|скачай)\s+(?=\S)",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    # Some users omit the noun: "скинь, она доступна ...".
    clue = re.sub(
        r"^\s*(?:скинь|кинь|скачай|найди|ищи|отправь)\s+"
        r"(?=(?:она|ее|её|его|эту|этот|это|доступна|доступен)\b)",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"^\s*(?:она|он|это)\s+доступн[аоы]?\s+",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"\s+(?:скинь|кинь|найди|ищи|скачай|отправь|точнее)(?:\s+мне)?[.!?]*$",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    # Remove explicit correction prefixes only when they introduce additional
    # identifying text; a standalone title such as "Не та песня" is preserved.
    clue = re.sub(
        r"^\s*(?:не\s+то|не\s+та|нет|другая\s+песня|другой\s+трек)"
        r"\s*[,—-]?\s*(?!(?:песня|трек)\b)(?=\S)",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    # Author/performer wording is metadata, not part of the artist query.
    clue = re.sub(
        r"^\s*(?:исполняет|по[её]т|автор)\s+",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    clue = re.sub(
        r"\s+(?:исполняет|по[её]т|автор)\s*$",
        "",
        clue,
        flags=re.IGNORECASE,
    )
    return " ".join(clue.split()).strip(" .,!?:;—-")


def _collapse_repeated_letters(text: str) -> str:
    """Reduce expressive repeated letters without changing ordinary spelling."""
    return re.sub(r"(.)\1{2,}", r"\1", text, flags=re.UNICODE)


def _within_one_edit(left: str, right: str) -> bool:
    """Return whether two short tokens differ by at most one edit."""
    if abs(len(left) - len(right)) > 1:
        return False
    previous = list(range(len(right) + 1))
    for index, left_char in enumerate(left, start=1):
        current = [index]
        for column, right_char in enumerate(right, start=1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[column] + 1,
                    previous[column - 1] + (left_char != right_char),
                )
            )
        previous = current
    return previous[-1] <= 1


def is_music_feedback_only(text: str) -> bool:
    """True when the user rejects a result but adds no identifying clue."""
    normalized = _collapse_repeated_letters(normalize_music_text(text))
    if normalized in _MUSIC_FEEDBACK_ONLY:
        return True

    # Accept stretched or slightly mistyped short replies such as
    # "неееетууу" and "неееетау", but never consume a message containing
    # an actual artist name or lyric fragment.
    tokens = normalized.split()
    allowed_context = {
        "не",
        "нет",
        "нету",
        "неа",
        "это",
        "другая",
        "другой",
        "та",
        "тот",
        "то",
        "она",
        "песня",
        "песни",
        "трек",
        "трека",
        "моя",
        "моей",
        "мимо",
        "неправильно",
        "подходит",
    }
    has_negative = any(
        _within_one_edit(token, candidate)
        for token in tokens
        for candidate in ("нет", "нету", "неа")
    )
    return bool(
        tokens
        and has_negative
        and all(
            token in allowed_context
            or any(
                _within_one_edit(token, candidate)
                for candidate in ("нет", "нету", "неа")
            )
            for token in tokens
        )
    )


def is_music_status_question(text: str) -> bool:
    """Detect generic status questions that must not start a fresh search."""
    normalized = _collapse_repeated_letters(normalize_music_text(text))
    return normalized in {
        "где песня",
        "а где песня",
        "ну где песня",
        "где она",
        "ну где",
        "а песня",
        "где трек",
        "а где трек",
    }


def extract_artist_search_query(text: str) -> str | None:
    """Extract an artist name from an explicit request for any of their songs."""
    raw = " ".join((text or "").strip().strip(" .,!?:;—-").split())
    patterns = (
        r"^(?:какие\s+)?(?:песни|треки|трек)\s+(.+?)\s+(?:знаешь|посоветуешь|есть)$",
        r"^(.+?)\s+(?:любая|любую|любой|любые)\s+(?:песня|песню|трек|треки)$",
        r"^(?:любая|любую|любой|любые)\s+(?:песня|песню|трек|треки)\s+(.+)$",
        r"^(?:найди|подбери)\s+(?:любую|любая)\s+(?:песню|песня)\s+(.+)$",
    )
    for pattern in patterns:
        match = re.fullmatch(pattern, raw, flags=re.IGNORECASE)
        if match:
            artist = " ".join(match.group(1).split()).strip(" .,!?:;—-")
            if len(artist) >= 2 and len(artist.split()) <= 5:
                normalized_artist = normalize_music_text(artist)
                known_aliases = {
                    "lil pip": "Lil Peep",
                    "lil pipe": "Lil Peep",
                    "lil peep": "Lil Peep",
                }
                return known_aliases.get(normalized_artist, artist)
    return None


def is_artist_hint(text: str) -> bool:
    """Detect an explicit artist clarification such as 'Кишлак поёт'."""
    normalized = normalize_music_text(text)
    return bool(
        re.fullmatch(
            r"(?:нет )?(?:это )?[\w-]+(?: [\w-]+){0,2} поет",
            normalized,
        )
    )


def is_music_refinement(text: str) -> bool:
    """Detect a correction or an additional lyric clue for an active search."""
    normalized = _collapse_repeated_letters(normalize_music_text(text))
    if not normalized:
        return False

    return any(marker in normalized for marker in _MUSIC_CORRECTION_MARKERS)


MAX_MUSIC_CLUE_LENGTH = 500
MAX_MUSIC_CLUE_HISTORY = 5


def recent_music_clues(clues: list[str]) -> list[str]:
    """Keep a bounded, normalized history of the latest lyric clues."""
    normalized = []
    for clue in clues:
        if not isinstance(clue, str):
            continue
        value = " ".join(clue.split()).strip()
        if not value:
            continue
        if len(value) > MAX_MUSIC_CLUE_LENGTH:
            value = value[:MAX_MUSIC_CLUE_LENGTH]
        normalized.append(value)
    return normalized[-MAX_MUSIC_CLUE_HISTORY:]


def format_music_clues_context(clues: list[str]) -> str:
    """Format a bounded recent clue history for LyricsService."""
    return "\n".join(f"user: {clue}" for clue in recent_music_clues(clues))


def is_short_music_clue(text: str) -> bool:
    """Accept short artist names or lyric fragments when a search awaits a clue."""
    words = normalize_music_text(text).split()
    if not 2 <= len(words) <= 4:
        return False
    compact = "".join(words)
    return compact not in {
        "спасибобольшое",
        "доброеутро",
        "добрыйвечер",
        "хорошийдень",
        "какдела",
        "чтонового",
    }


def detect_music_variant(text: str) -> str | None:
    """Extract an explicit version modifier from a primary or follow-up query."""
    normalized = normalize_music_text(text)
    if not normalized:
        return None
    variants = (
        (
            "slowed reverb",
            (
                "slowed reverb",
                "slowed and reverb",
                "слоуед реверб",
                "словед реверб",
                "замедленная с ревербом",
            ),
        ),
        (
            "speed up",
            (
                "speed up",
                "sped up",
                "speedup",
                "спид ап",
                "спидап",
                "ускоренная",
                "ускоренный",
                "ускоренное",
                "ускоренные",
                "ускоренную",
                "ускоренной",
                "ускоренной версии",
            ),
        ),
        (
            "slowed",
            (
                "slowed",
                "slow version",
                "слоуед",
                "словед",
                "замедленная",
                "замедленный",
                "замедленное",
                "замедленные",
                "замедленную",
            ),
        ),
        ("nightcore", ("nightcore", "найткор")),
        ("remix", ("remix", "ремикс")),
        ("cover", ("cover", "кавер")),
        (
            "instrumental",
            (
                "instrumental",
                "инструментал",
                "минусовка",
                "минусовку",
                "минус",
                "без слов",
            ),
        ),
        ("karaoke", ("karaoke", "караоке")),
        ("live", ("live", "лайв", "живой звук", "концертная", "концертный")),
    )
    for canonical, phrases in variants:
        for phrase in phrases:
            if re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", normalized):
                return canonical
    return None
