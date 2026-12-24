import pytest

from music.domain.models.search_deadline import SearchDeadline


@pytest.mark.parametrize(
    "value",
    [True, 0, -1, float("nan"), float("inf"), "1", 10**1000],
)
def test_search_deadline_rejects_invalid_duration(value):
    with pytest.raises(ValueError, match="timeout_seconds"):
        SearchDeadline.after(value)


@pytest.mark.parametrize(
    "value",
    [True, float("nan"), float("inf"), "1", 10**1000],
)
def test_search_deadline_rejects_invalid_now(value):
    with pytest.raises(ValueError, match="now"):
        SearchDeadline.after(1, now=value)


@pytest.mark.parametrize(
    "value",
    [True, float("nan"), float("inf"), "1", 10**1000],
)
def test_search_deadline_rejects_invalid_absolute_expiration(value):
    with pytest.raises(ValueError, match="expires_at"):
        SearchDeadline(value)


def test_search_deadline_normalizes_integer_expiration_and_caps_child():
    deadline = SearchDeadline(10)
    child = deadline.child(5, now=8)

    assert deadline.expires_at == 10.0
    assert child.expires_at == 10.0
    assert child.remaining_seconds(now=8) == 2.0
