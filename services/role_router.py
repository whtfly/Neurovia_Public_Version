"""Deterministic, zero-LLM routing for common Neurovia intents.

The router deliberately handles only clear signals. Ambiguous messages fall back
to the conversational role; they are never forced into a specialist mode merely
because an old topic appears in the context.
"""

import re


class RoleRouter:
    """Select a response role without spending a separate Groq request."""

    _MUSIC_LOOKUP = re.compile(
        r"\b(что (?:это )?за (?:песня|трек|композици\w*|музык\w*)|"
        r"(?:угадай|определи|узнай|найди) (?:мне )?"
        r"(?:эту )?(?:песн\w*|трек\w*|композици\w*)|"
        r"что (?:сейчас )?играет|как называется (?:эта )?(?:песня|трек)|"
        r"кто по[её]т|название (?:песни|трека)|"
        r"найди по словам|по строчк\w* из песн\w*)\b",
        re.I,
    )
    _BARE_MUSIC_LOOKUP = re.compile(
        r"^(?:"
        r"что\s+(?:это\s+)?за\s+(?:песн\w*|трек\w*|композици\w*|музык\w*)|"
        r"что\s+(?:сейчас\s+)?играет|"
        r"кто\s+(?:это\s+)?по[её]т|"
        r"(?:угадай|определи|узнай)\s+(?:мне\s+)?(?:эту\s+)?(?:песн\w*|трек\w*|композици\w*)|"
        r"(?:название|как\s+называется)\s+(?:этой\s+)?(?:песн\w*|трек\w*)"
        r")$",
        re.I,
    )
    _MUSIC_ACTION = re.compile(
        r"\b(скачай|скачать|пришли|скинь|отправь|найди|поищи|дай)\b",
        re.I,
    )
    _MUSIC_OBJECT = re.compile(
        r"\b(песн\w*|трек\w*|музык\w*|аудио|композици\w*|мелоди\w*)\b",
        re.I,
    )
    _MUSIC_REFERENCE = re.compile(r"\b(эту|этот|этого|её|ее|его|той|тот)\b", re.I)

    @classmethod
    def is_bare_music_lookup(cls, text: str) -> bool:
        """Return True only for a short identification question without a clue."""
        normalized = re.sub(r"\s+", " ", (text or "").strip().casefold())
        normalized = re.sub(r"[?!.,;:…]+$", "", normalized).replace("ё", "е")
        return bool(cls._BARE_MUSIC_LOOKUP.fullmatch(normalized))

    @classmethod
    def is_music_lookup_request(cls, text: str) -> bool:
        """Return whether a message explicitly asks to identify a song."""
        value = (text or "").strip()
        return bool(value and cls._MUSIC_LOOKUP.search(value))

    @classmethod
    def resolve(
        cls,
        text: str,
        previous_context: str = "",
        *,
        has_recent_song: bool = False,
    ) -> str:
        """Return a known role; ambiguous input safely remains conversational."""
        value = (text or "").strip()
        if not value:
            return "friend"

        has_music_action = bool(cls._MUSIC_ACTION.search(value))
        has_music_object = bool(cls._MUSIC_OBJECT.search(value))
        has_music_reference = bool(cls._MUSIC_REFERENCE.search(value))
        refers_to_previous_music = has_music_reference and bool(
            cls._MUSIC_OBJECT.search(previous_context or "")
        )
        refers_to_recent_song = has_recent_song and has_music_reference

        # A remembered song is relevant only when the current message points
        # back to it ("send it/her"). Generic actions such as "give advice"
        # must not become music searches merely because a song was selected
        # earlier in the conversation.
        if cls._MUSIC_LOOKUP.search(value) or (
            has_music_action
            and (has_music_object or refers_to_previous_music or refers_to_recent_song)
        ):
            return "music_downloader"

        return "friend"
