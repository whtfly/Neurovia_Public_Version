"""Telegram command and callback registration for music workflows."""


def register_music_routes(
    *,
    bot,
    ai_service,
    music_pending,
    cancel_popular_search,
    music_callback_router,
    music_download_callback_workflow,
    music_menu_workflow,
    music_lyrics_input_workflow,
    should_receive_user_lyrics,
    get_message_actor_id,
    session_key,
    cancel_music_search,
    delete_music_screen,
    user_logger,
    log_incoming,
    music_button_aliases,
    build_main_keyboard,
) -> None:
    """Register Telegram routes that delegate to music workflows."""
    """Attach music workflow entry points to the Telegram bot."""

    @bot.callback_query_handler(
        func=lambda call: bool(call.data and call.data.startswith("song:"))
    )
    def handle_song_candidate(call):
        """Dispatch a lyrics-derived song candidate selection."""
        music_callback_router.handle_song_candidate(call)

    @bot.callback_query_handler(
        func=lambda call: bool(call.data and call.data.startswith("ytdl:"))
    )
    def handle_music_download(call):
        """Dispatch a selected audio download callback."""
        music_download_callback_workflow.handle(call)

    @bot.message_handler(commands=["music"])
    @bot.message_handler(
        func=lambda message: getattr(message, "text", None) in music_button_aliases
    )
    def show_music_menu(message):
        """Open the music menu for a Telegram message."""
        music_menu_workflow.show(message)

    @bot.message_handler(
        func=should_receive_user_lyrics,
        content_types=["text"],
    )
    def receive_user_lyrics(message):
        """Route a text message to the active lyrics input workflow."""
        music_lyrics_input_workflow.receive(message)

    @bot.callback_query_handler(
        func=lambda call: bool(call.data and call.data.startswith("music:"))
    )
    def handle_music_callbacks(call):
        """Dispatch the remaining music callback actions."""
        music_callback_router.handle_music_callbacks(call)

    @bot.message_handler(commands=["cancel"])
    def cancel_music(message):
        """Cancel the current user's active music work."""
        chat_id = message.chat.id
        actor_id = get_message_actor_id(message) or 0
        scope_key = session_key(chat_id, actor_id)
        user_logger.info(log_incoming(message, "команду /cancel"))
        # Clear input routing before cancelling background work.
        music_pending.pop(scope_key, None)
        upload_may_complete = cancel_music_search(chat_id, actor_id=actor_id)
        if cancel_popular_search is not None:
            cancel_popular_search(chat_id=chat_id, actor_id=actor_id)
        delete_music_screen(
            chat_id,
            actor_id=actor_id,
            preserve_lyrics_page_markup=True,
        )
        ai_service.clear_session(chat_id, actor_id)
        response_text = (
            "Поиск отменён. Отправка аудио уже началась, поэтому файл ещё может прийти. "
            "Проверь чат, чтобы не запустить дубликат.\n"
            "Главное меню снова перед тобой."
            if upload_may_complete
            else "Твоя музыкальная операция отменена.\nГлавное меню снова перед тобой."
        )
        bot.reply_to(
            message,
            response_text,
            reply_markup=build_main_keyboard(message.chat.id),
        )
