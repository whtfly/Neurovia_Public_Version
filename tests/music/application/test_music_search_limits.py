from types import SimpleNamespace

import pytest

from music.application.music_search import MusicSearch


@pytest.mark.parametrize("max_results", [0, -1, True, 1.5])
def test_primary_music_search_rejects_non_positive_result_limit(max_results):
    search = MusicSearch(SimpleNamespace())

    with pytest.raises(ValueError, match="max_results must be positive"):
        search.search("Artist - Track", max_results=max_results)
