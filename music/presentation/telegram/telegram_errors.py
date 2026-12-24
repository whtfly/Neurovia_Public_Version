"""Classification helpers for expected Telegram API state races."""


def is_message_to_delete_not_found(error: BaseException) -> bool:
    """Return whether Telegram reports that a message was already deleted."""
    return "message to delete not found" in str(error).casefold()
