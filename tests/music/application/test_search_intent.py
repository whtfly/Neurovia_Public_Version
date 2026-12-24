from music.application.search_intent import (
    MAX_MUSIC_CLUE_HISTORY,
    MAX_MUSIC_CLUE_LENGTH,
    format_music_clues_context,
    recent_music_clues,
)


def test_recent_music_clues_keeps_only_latest_bounded_history():
    clues = [f"clue {index} " + ("x" * 600) for index in range(8)]

    recent = recent_music_clues(clues)
    context = format_music_clues_context(clues)

    assert len(recent) == MAX_MUSIC_CLUE_HISTORY
    assert all(len(clue) <= MAX_MUSIC_CLUE_LENGTH for clue in recent)
    assert recent[-1].startswith("clue 7")
    assert context.count("user:") == MAX_MUSIC_CLUE_HISTORY
    assert "clue 7" in context
    assert "clue 0" not in context


def test_recent_music_clues_normalizes_and_skips_invalid_entries():
    assert recent_music_clues(["  first   clue  ", "", None, "second\nclue"]) == [
        "first clue",
        "second clue",
    ]
