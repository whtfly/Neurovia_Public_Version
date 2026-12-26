"""Minimal import smoke test for the music composition roots."""

import importlib


def test_music_bootstrap_modules_import() -> None:
    """Ensure the runtime and lyrics composition roots import cleanly."""
    importlib.import_module("music.bootstrap.runtime")
    importlib.import_module("music.bootstrap.lyrics_service")
