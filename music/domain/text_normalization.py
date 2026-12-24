"""Pure text normalization for music identity matching."""

from __future__ import annotations

import re

_CYRILLIC_TRANSLITERATION = str.maketrans(
    {
        "а": "a",
        "б": "b",
        "в": "v",
        "г": "g",
        "д": "d",
        "е": "e",
        "ё": "e",
        "ж": "zh",
        "з": "z",
        "и": "i",
        "й": "y",
        "к": "k",
        "л": "l",
        "м": "m",
        "н": "n",
        "о": "o",
        "п": "p",
        "р": "r",
        "с": "s",
        "т": "t",
        "у": "u",
        "ф": "f",
        "х": "h",
        "ц": "ts",
        "ч": "ch",
        "ш": "sh",
        "щ": "shch",
        "ъ": "",
        "ы": "y",
        "ь": "",
        "э": "e",
        "ю": "yu",
        "я": "ya",
    }
)

def normalize_censored_tokens(value: object) -> str:
    """Restore common masked profanity before punctuation is discarded."""
    text = str(value or "")
    text = re.sub(r"(?i)(?<!\w)f(?:[\W_]*[*xх]){1,4}[\W_]*k(?!\w)", "fuck", text)
    text = re.sub(r"(?i)(?<!\w)бл(?:[\W_]*[*xх]){1,4}[\W_]*ть(?!\w)", "блять", text)
    return text


def normalize_text(value: object) -> str:
    """Case-fold text, normalize ё, censorship, punctuation and whitespace."""
    text = normalize_censored_tokens(value).casefold().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())



def normalize_match_text(value: object) -> str:
    """Return the canonical normalized text used for music identity matching."""
    return normalize_text(value)


_PHONETIC_DIGRAPHS = (
    ("shch", "щ"),
    ("sch", "щ"),
    ("zh", "ж"),
    ("kh", "х"),
    ("ts", "ц"),
    ("ch", "ч"),
    ("sh", "ш"),
    ("yu", "ю"),
    ("ya", "я"),
    ("yo", "ё"),
    ("ye", "е"),
    ("jo", "ё"),
    ("ju", "ю"),
    ("ja", "я"),
)
_PHONETIC_LETTERS = {
    "a": "а",
    "b": "б",
    "v": "в",
    "w": "в",
    "g": "г",
    "d": "д",
    "e": "е",
    "z": "з",
    "i": "и",
    "y": "й",
    "k": "к",
    "q": "к",
    "l": "л",
    "m": "м",
    "n": "н",
    "o": "о",
    "p": "п",
    "r": "р",
    "s": "с",
    "t": "т",
    "u": "у",
    "f": "ф",
    "h": "х",
    "c": "к",
    "x": "кс",
}


def transliterate_phonetic_ru_en(value: object) -> str:
    """Convert Latin phonetic Russian spellings to Cyrillic comparison text."""
    text = normalize_censored_tokens(value).casefold()
    text = re.sub(r"[^a-zа-яё\s]", " ", text)
    converted: list[str] = []
    for token in " ".join(text.split()).split():
        if not re.fullmatch(r"[a-z]+", token):
            converted.append(token)
            continue
        result: list[str] = []
        index = 0
        while index < len(token):
            for latin, cyrillic in _PHONETIC_DIGRAPHS:
                if token.startswith(latin, index):
                    result.append(cyrillic)
                    index += len(latin)
                    break
            else:
                result.append(_PHONETIC_LETTERS.get(token[index], token[index]))
                index += 1
        converted.append("".join(result))
    return " ".join(converted)


def transliterate_words(text: str, *, min_token_length: int = 3) -> str:
    """Transliterate Cyrillic words of at least the configured length."""
    return " ".join(
        token.translate(_CYRILLIC_TRANSLITERATION)
        if len(token) >= min_token_length
        else token
        for token in normalize_text(text).split()
    )


def normalize_music_text(value: object) -> str:
    """Return normalized music text using the shared normalization rules."""
    return normalize_text(value)


def transliterate_music_text(value: object, *, min_token_length: int = 3) -> str:
    """Transliterate a music query while preserving short tokens."""
    return transliterate_words(str(value or ""), min_token_length=min_token_length)
