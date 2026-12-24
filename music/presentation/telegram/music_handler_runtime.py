"""Telegram-specific composition of the music worker and session runtime."""

from dataclasses import dataclass
from threading import BoundedSemaphore, RLock
from typing import Any, Callable

from music.presentation.telegram.music_request_admission import MusicRequestAdmission
from music.presentation.telegram.music_session_manager import MusicSessionManager
from music.presentation.telegram.music_worker_manager import MusicWorkerManager


@dataclass(frozen=True)
class MusicHandlerRuntime:
    """Shared infrastructure owned by one registered music-handler instance."""

    task_queue: Any
    upload_semaphore: BoundedSemaphore
    sessions_lock: Any
    request_admission: MusicRequestAdmission
    worker_manager: MusicWorkerManager
    session_manager: MusicSessionManager


def build_music_handler_runtime(
    *,
    bot: Any,
    request_guard: Any,
    music_pending: Any,
    get_trace_id: Callable[[], str],
    set_trace_id: Callable[[str], Any],
    set_chat_id: Callable[[str], Any],
    set_user_id: Callable[[str], Any],
    set_session_id: Callable[[str], Any],
    delete_session_messages: Callable[[int, Any], None],
    delete_music_screen: Callable[..., None],
    prune_ui_state: Callable[..., None],
    session_ttl_seconds: float,
    anonymous_session_key_offset: int,
    logger: Any,
    task_queue_factory: Callable[[], Any],
    defer_until_after_handler: Callable[..., None] | None = None,
) -> MusicHandlerRuntime:
    """Build the queue, admission, worker, and session coordination layer."""
    task_queue = task_queue_factory()
    upload_semaphore = BoundedSemaphore(2)
    sessions_lock = RLock()

    def bind_music_session_context(chat_id: int, session: Any) -> None:
        """Keep one trace ID across Telegram callbacks and queued workers."""
        if session.trace_id in ("", "-"):
            return
        # Callback updates create a fresh trace. The session trace is the
        # correlation root for its queued search/download/upload lifecycle.
        set_trace_id(session.trace_id)
        set_chat_id(str(chat_id))
        set_user_id(
            str(session.owner_id)
            if isinstance(session.owner_id, int)
            and not isinstance(session.owner_id, bool)
            and session.owner_id > 0
            else "-"
        )
        set_session_id(str(session.session_id))

    worker_manager = MusicWorkerManager(
        bot,
        task_queue,
        sessions_lock,
        bind_music_session_context,
        anonymous_session_key_offset=anonymous_session_key_offset,
        logger=logger,
    )

    def release_unowned_session_guard(session: Any) -> None:
        worker_manager.release_unowned_session_guard(session)

    request_admission = MusicRequestAdmission(
        bot=bot,
        request_guard=request_guard,
        get_trace_id=get_trace_id,
        logger=logger,
        defer_until_after_handler=defer_until_after_handler,
    )
    session_manager = MusicSessionManager(
        music_pending=music_pending,
        music_task_queue=task_queue,
        release_unowned_session_guard=release_unowned_session_guard,
        bind_session_context=bind_music_session_context,
        delete_session_messages=delete_session_messages,
        delete_music_screen=delete_music_screen,
        prune_ui_state=prune_ui_state,
        session_ttl_seconds=session_ttl_seconds,
        anonymous_session_key_offset=anonymous_session_key_offset,
        logger=logger,
        lock=sessions_lock,
    )

    return MusicHandlerRuntime(
        task_queue=task_queue,
        upload_semaphore=upload_semaphore,
        sessions_lock=sessions_lock,
        request_admission=request_admission,
        worker_manager=worker_manager,
        session_manager=session_manager,
    )
