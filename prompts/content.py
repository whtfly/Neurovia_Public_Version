"""Текстовые данные и шаблоны Neurovia."""

# Keys are the public music-menu actions and must match ModeManager.SUPPORTED_MODES.
MUSIC_PROMPTS = {
    "lyrics": (
        "Какую песню ищем?\\n"
        "Напиши название, исполнителя или фрагмент текста."
    ),
    "search": (
        "Какой трек ищем?\\n"
        "Напиши название, исполнителя или строчку из песни — можно даже с ошибками."
    ),
}
