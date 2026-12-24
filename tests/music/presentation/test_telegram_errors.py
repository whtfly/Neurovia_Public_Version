from music.presentation.telegram.telegram_errors import (
    is_message_to_delete_not_found,
)


def test_already_deleted_message_is_classified_as_expected_race():
    error = RuntimeError("Bad Request: message to delete not found")

    assert is_message_to_delete_not_found(error)


def test_other_telegram_delete_errors_are_not_suppressed():
    error = TimeoutError("Telegram delete response timed out")

    assert not is_message_to_delete_not_found(error)


def test_deleted_message_matching_is_case_insensitive():
    error = RuntimeError("MESSAGE TO DELETE NOT FOUND")

    assert is_message_to_delete_not_found(error)
