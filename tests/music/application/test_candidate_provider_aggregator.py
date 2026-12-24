from types import SimpleNamespace

from music.application.candidate_provider_aggregator import (
    combine_provider_candidate_groups,
)


def _dependencies():
    return SimpleNamespace(
        normalize_match_text=lambda value: " ".join(str(value or "").casefold().split())
    )


def test_aggregator_interleaves_groups_and_deduplicates_track_identity():
    grouped = [
        [
            {
                "url": "https://youtube.com/watch?v=one",
                "source": "YouTube",
                "artist": "Artist",
                "title": "First Song",
                "duration": 180,
                "ranking_score": 0.9,
            },
            {
                "url": "https://youtube.com/watch?v=two",
                "source": "YouTube",
                "artist": "Artist",
                "title": "Second Song",
                "duration": 190,
                "ranking_score": 0.8,
            },
        ],
        [
            {
                "url": "https://soundcloud.com/artist/first",
                "source": "SoundCloud",
                "artist": "Artist",
                "title": "First Song",
                "duration": 181,
                "ranking_score": 0.95,
            },
            {
                "url": "https://soundcloud.com/artist/third",
                "source": "SoundCloud",
                "artist": "Artist",
                "title": "Third Song",
                "duration": 200,
                "ranking_score": 0.7,
            },
        ],
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert [item["url"] for item in result] == [
        "https://soundcloud.com/artist/first",
        "https://soundcloud.com/artist/third",
        "https://youtube.com/watch?v=one",
        "https://youtube.com/watch?v=two",
    ]


def test_aggregator_respects_per_provider_limit():
    grouped = [
        [
            {
                "url": f"https://youtube.com/watch?v={index}",
                "source": "YouTube",
                "artist": f"Artist {index}",
                "title": f"Song {index}",
                "duration": 100 + index * 10,
                "ranking_score": 1 - index * 0.1,
            }
            for index in range(3)
        ]
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 2)

    assert len(result) == 2


def test_aggregator_tolerates_non_finite_duration_metadata():
    grouped = [
        [
            {
                "url": "https://youtube.com/watch?v=invalid-duration",
                "source": "YouTube",
                "artist": "Artist",
                "title": "Song",
                "duration": float("inf"),
                "ranking_score": 0.9,
            }
        ]
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert len(result) == 1
    assert result[0]["title"] == "Song"


def test_aggregator_rejects_non_positive_result_limits():
    import pytest

    for max_results in (0, -1):
        with pytest.raises(ValueError, match="max_results must be positive"):
            combine_provider_candidate_groups(_dependencies(), [[]], max_results)


def test_aggregator_keeps_distinct_recording_versions_without_duration():
    grouped = [
        [
            {
                "url": "https://youtube.com/watch?v=original",
                "source": "YouTube",
                "artist": "Artist",
                "title": "Song",
                "version_type": "original",
                "ranking_score": 0.9,
            },
            {
                "url": "https://youtube.com/watch?v=live",
                "source": "YouTube",
                "artist": "Artist",
                "title": "Song",
                "version_type": "live",
                "ranking_score": 0.8,
            },
        ],
        [
            {
                "url": "https://soundcloud.com/artist/song-original",
                "source": "SoundCloud",
                "artist": "Artist",
                "title": "Song",
                "version_type": "original",
                "ranking_score": 0.95,
            }
        ],
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert {item["version_type"] for item in result} == {"original"}
    assert len(result) == 2


def test_aggregator_requires_integer_result_limit():
    import pytest

    for max_results in (True, 1.5, 0, -1):
        with pytest.raises(ValueError, match="positive integer"):
            combine_provider_candidate_groups(_dependencies(), [[]], max_results)


def test_aggregator_discards_malformed_candidate_rows_and_urls():
    grouped = [
        [
            None,
            "not a mapping",
            {
                "url": 123,
                "source": "YouTube",
                "artist": "Artist",
                "title": "Invalid URL",
                "ranking_score": 1.0,
            },
            {
                "url": "https://youtube.com/watch?v=valid",
                "source": "YouTube",
                "artist": "Artist",
                "title": "Valid",
                "ranking_score": "not-a-number",
            },
        ]
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert len(result) == 1
    assert result[0]["title"] == "Valid"



def test_aggregator_deduplicates_bracketed_same_source_titles_within_twelve_seconds():
    grouped = [[
        {
            "url": "https://youtube.com/watch?v=first",
            "source": "YouTube",
            "artist": "The Artist",
            "title": "My Song (Official Audio)",
            "duration": 180,
            "ranking_score": 0.99,
        },
        {
            "url": "https://youtube.com/watch?v=second",
            "source": "youtube",
            "artist": " THE ARTIST ",
            "title": "My Song [Lyrics]",
            "duration": 191,
            "ranking_score": 0.95,
        },
        {
            "url": "https://youtube.com/watch?v=third",
            "source": "YouTube",
            "artist": "The Artist",
            "title": "My Song (Extended)",
            "duration": 193,
            "ranking_score": 0.9,
        },
    ]]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert [item["url"] for item in result] == [
        "https://youtube.com/watch?v=first",
        "https://youtube.com/watch?v=third",
    ]


def test_aggregator_keeps_same_source_recordings_more_than_twelve_seconds_apart():
    grouped = [[
        {
            "url": "https://youtube.com/watch?v=short",
            "source": "YouTube",
            "artist": "Artist",
            "title": "Song (Official)",
            "duration": 180,
            "ranking_score": 0.9,
        },
        {
            "url": "https://youtube.com/watch?v=long",
            "source": "YouTube",
            "artist": "Artist",
            "title": "Song [Extended]",
            "duration": 193,
            "ranking_score": 0.8,
        },
    ]]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert [item["url"] for item in result] == [
        "https://youtube.com/watch?v=short",
        "https://youtube.com/watch?v=long",
    ]



def test_aggregator_prioritizes_two_soundcloud_then_three_youtube_candidates():
    grouped = [
        [
            {
                "url": f"https://youtube.com/watch?v=youtube-{index}",
                "source": "YouTube",
                "artist": f"YT Artist {index}",
                "title": f"YT Song {index}",
                "duration": 180 + index,
                "ranking_score": 1.0 - index * 0.01,
            }
            for index in range(5)
        ],
        [
            {
                "url": f"https://soundcloud.com/artist/soundcloud-{index}",
                "source": "SoundCloud",
                "artist": f"SC Artist {index}",
                "title": f"SC Song {index}",
                "duration": 200 + index,
                "ranking_score": 0.8 - index * 0.01,
            }
            for index in range(4)
        ],
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert [item["source"] for item in result] == [
        "SoundCloud",
        "SoundCloud",
        "YouTube",
        "YouTube",
        "YouTube",
    ]


def test_aggregator_fills_missing_provider_slots_from_the_available_source():
    grouped = [
        [
            {
                "url": f"https://youtube.com/watch?v={index}",
                "source": "YouTube",
                "artist": f"Artist {index}",
                "title": f"Song {index}",
                "duration": 100 + index,
                "ranking_score": 1.0 - index * 0.01,
            }
            for index in range(5)
        ]
    ]

    result = combine_provider_candidate_groups(_dependencies(), grouped, 5)

    assert len(result) == 5
    assert all(item["source"] == "YouTube" for item in result)
