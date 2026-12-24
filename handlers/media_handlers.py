"""Telegram handlers for voice, photo, and other incoming media."""

import base64
import inspect
import io
import json
import logging
import math
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import requests

from groq import PermissionDeniedError
from PIL import Image

import config
from core.request_context import get_current_admission_context
from security.admission import AdmissionContext
from handlers.common import (
    TypingStatus,
    get_message_actor_id,
    log_incoming,
    process_ai_message,
    send_quota_notice,
    send_request_guard_notice,
)
from services.groq_usage import GroqQuotaExceeded, audio_transcription, chat_completion
from services.runtime_metrics import (
    reset_current_user,
    set_current_user,
)

logger = logging.getLogger(__name__)
user_logger = logging.getLogger("neurovia.user")

# Telegram's Bot API currently limits downloadable files to 20 MB.
MAX_MEDIA_DOWNLOAD_BYTES = 20 * 1024 * 1024
# Keep decoded images bounded as well: compressed files can expand dramatically.
MAX_IMAGE_PIXELS = 25_000_000
MEDIA_AI_TIMEOUT_SECONDS = 30.0
MEDIA_DOWNLOAD_TIMEOUT_SECONDS = 12.0
# Bound expensive voice/photo/sticker processing across the entire TeleBot pool.
MAX_CONCURRENT_MEDIA_PROCESSING = 4
MEDIA_SHUTDOWN_TIMEOUT_SECONDS = 5.0


class _AdmissionMusicSearchAdapter:
    """Preserve reservation ownership across current and legacy music callbacks."""

    def __init__(self, handler, admission_context) -> None:
        self._handler = handler
        self._admission_context = admission_context
        self.transferred = False

    def __call__(self, chat_id, query, *, actor_id=None, **kwargs):
        admission_context = (
            kwargs.pop("admission_context", None) or self._admission_context
        )
        kwargs["actor_id"] = actor_id
        try:
            parameters = inspect.signature(self._handler).parameters
            signature_known = True
            accepts_arbitrary_keywords = any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            )
        except (TypeError, ValueError):
            parameters = {}
            signature_known = False
            accepts_arbitrary_keywords = False

        accepts_context = accepts_arbitrary_keywords or (
            "admission_context" in parameters
        )
        accepts_guard_checked = accepts_arbitrary_keywords or (
            "guard_checked" in parameters
        )
        if accepts_context:
            kwargs["admission_context"] = admission_context
            kwargs["guard_checked"] = True
        elif accepts_guard_checked:
            # A legacy callback owns the transferred raw RequestGuard lease.
            admission_context.handoff_to_background()
            kwargs["guard_checked"] = True
        else:
            kwargs.pop("guard_checked", None)

        if signature_known and not accepts_arbitrary_keywords:
            kwargs = {
                name: value for name, value in kwargs.items() if name in parameters
            }
        result = self._handler(chat_id, query, **kwargs)
        if accepts_context or accepts_guard_checked:
            # The music workflow now owns the transferred RequestGuard lease.
            self.transferred = True
        return result


def _media_groq_client(groq_client):
    """Use a bounded timeout without retrying expensive media requests."""
    with_options = getattr(groq_client, "with_options", None)
    if callable(with_options):
        return with_options(timeout=MEDIA_AI_TIMEOUT_SECONDS, max_retries=0)
    return groq_client


def _download_file_bytes(
    bot,
    file_id: str,
    max_bytes: int = MAX_MEDIA_DOWNLOAD_BYTES,
    *,
    cancel_event: threading.Event | None = None,
    download_tracker=None,
) -> bytes:
    """Download one Telegram file with explicit API and file-transfer timeouts."""
    if download_tracker is not None:
        download_tracker(1)
    try:
        deadline = time.monotonic() + MEDIA_DOWNLOAD_TIMEOUT_SECONDS
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Media download cancelled")
        token = getattr(bot, "token", None)
        if not isinstance(token, str) or not token:
            raise RuntimeError("Telegram file download credentials are unavailable")

        remaining = deadline - time.monotonic()
        if remaining <= 0.002:
            raise TimeoutError("Media download deadline exceeded")
        connect_timeout = min(3.0, max(0.001, remaining * 0.25))
        read_timeout = min(8.0, max(0.001, remaining - connect_timeout))
        try:
            with requests.get(
                f"https://api.telegram.org/bot{token}/getFile",
                params={"file_id": file_id},
                timeout=(connect_timeout, read_timeout),
            ) as response:
                response.raise_for_status()
                payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            raise RuntimeError(
                f"Telegram getFile failed: {type(exc).__name__}"
            ) from None
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise RuntimeError("Telegram getFile returned an invalid response")
        file_info = payload.get("result")
        if not isinstance(file_info, dict):
            raise RuntimeError("Telegram getFile response has no file metadata")
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Media download cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Media download deadline exceeded")

        advertised_size = file_info.get("file_size")
        if (
            isinstance(advertised_size, int)
            and not isinstance(advertised_size, bool)
            and advertised_size > max_bytes
        ):
            raise ValueError("Размер медиафайла превышает допустимый предел.")
        file_path = file_info.get("file_path")
        if not isinstance(file_path, str) or not file_path:
            raise RuntimeError("Telegram file download path is unavailable")

        url = f"https://api.telegram.org/file/bot{token}/{file_path.lstrip('/')}"
        remaining = deadline - time.monotonic()
        if remaining <= 0.002:
            raise TimeoutError("Media download deadline exceeded")
        connect_timeout = min(3.0, max(0.001, remaining * 0.25))
        read_timeout = min(8.0, max(0.001, remaining - connect_timeout))
        try:
            with requests.get(
                url,
                stream=True,
                timeout=(connect_timeout, read_timeout),
            ) as response:
                response.raise_for_status()
                content_length = response.headers.get("Content-Length")
                if content_length and int(content_length) > max_bytes:
                    raise ValueError(
                        "Размер медиафайла превышает допустимый предел."
                    )
                chunks = []
                total = 0
                for chunk in response.iter_content(chunk_size=65536):
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("Media download cancelled")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Media download deadline exceeded")
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(
                            "Размер загруженного медиафайла превышает допустимый предел."
                        )
                    chunks.append(chunk)
        except requests.RequestException as exc:
            raise RuntimeError(
                f"Telegram file download failed: {type(exc).__name__}"
            ) from None
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("Media download cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Media download deadline exceeded")
        return b"".join(chunks)
    finally:
        if download_tracker is not None:
            download_tracker(-1)


def _validate_audio_file(
    path: Path,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    """Validate an audio container with a bounded, shutdown-interruptible probe."""
    if not path.is_file() or path.stat().st_size <= 0:
        raise ValueError("Аудиофайл пустой или повреждённый.")
    if not config.FFPROBE_PATH:
        logger.debug("media.ffprobe_unconfigured | skipping container probe")
        return
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Audio validation cancelled")
    command = [
        str(config.FFPROBE_PATH),
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_type",
        "-of", "json",
        str(path),
    ]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    deadline = time.monotonic() + 4.0
    while True:
        if cancel_event is not None and cancel_event.is_set():
            try:
                process.kill()
            except OSError:
                pass
            process.communicate()
            raise RuntimeError("Audio validation cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            try:
                process.kill()
            except OSError:
                pass
            process.communicate()
            raise subprocess.TimeoutExpired(command, 4.0)
        try:
            stdout, _stderr = process.communicate(timeout=min(0.1, remaining))
            break
        except subprocess.TimeoutExpired:
            continue
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Audio validation cancelled")
    completed = subprocess.CompletedProcess(
        command,
        process.returncode,
        stdout=stdout,
        stderr=_stderr,
    )
    if completed.returncode != 0:
        raise ValueError("Аудиофайл повреждён или не поддерживается.")
    try:
        payload = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError("FFprobe вернул некорректный ответ.") from exc
    streams = payload.get("streams") if isinstance(payload, dict) else None
    if not isinstance(streams, list) or not streams:
        raise ValueError("В файле не найдена аудиодорожка.")


def _describe_image(
    groq_client,
    image_bytes: bytes,
    instruction: str,
    user_id: int | None = None,
    usage_type: str = "photo",
) -> str:
    if len(image_bytes) > MAX_MEDIA_DOWNLOAD_BYTES:
        raise ValueError("Размер изображения превышает допустимый предел.")

    with Image.open(io.BytesIO(image_bytes)) as source:
        width, height = source.size
        if width <= 0 or height <= 0 or width * height > MAX_IMAGE_PIXELS:
            raise ValueError("Слишком большое разрешение изображения.")
        source.thumbnail((1024, 1024))
        image = source.convert("RGB")

    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("utf-8")

    media_client = _media_groq_client(groq_client)
    context_token = set_current_user(user_id)
    try:
        response = chat_completion(
            media_client,
            model=config.GROQ_VISION_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": instruction},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                        },
                    ],
                }
            ],
            reasoning_effort="none",
            max_completion_tokens=600,
            usage_type=usage_type,
            timeout=4.0,
        )
        return (
            response.choices[0].message.content or "Изображение не удалось описать."
        ).strip()
    finally:
        reset_current_user(context_token)


def _cancel_media_music_searches(
    cancel_music_search,
    cancel_popular_search,
    message,
) -> None:
    """Cancel music modes only for the media sender with a known Telegram ID."""
    actor_id = get_message_actor_id(message)
    if not isinstance(actor_id, int) or isinstance(actor_id, bool) or actor_id <= 0:
        return
    if cancel_music_search is not None:
        cancel_music_search(message.chat.id, actor_id=actor_id)
    if cancel_popular_search is not None:
        cancel_popular_search(chat_id=message.chat.id, actor_id=actor_id)


def register_media_handlers(
    bot,
    ai_service,
    groq_client,
    on_music_search=None,
    cancel_music_search=None,
    request_guard=None,
    cancel_popular_search=None,
) -> Callable[..., bool]:
    """Register Telegram handlers for incoming media messages."""
    media_shutdown_event = threading.Event()
    media_processing_slots = threading.BoundedSemaphore(MAX_CONCURRENT_MEDIA_PROCESSING)
    media_executor = ThreadPoolExecutor(
        max_workers=MAX_CONCURRENT_MEDIA_PROCESSING,
        thread_name_prefix="neurovia-media",
    )
    media_futures = set()
    media_futures_lock = threading.Lock()
    media_lifecycle_lock = threading.Lock()
    media_activity_lock = threading.Lock()
    active_media_handlers = 0
    active_media_downloads = 0

    def track_media_download(delta: int) -> None:
        nonlocal active_media_downloads
        with media_activity_lock:
            active_media_downloads = max(0, active_media_downloads + delta)


    def _handle_voice(
        message,
        music_search_handler=None,
        typing_status=None,
        guard_decision=None,
        admission_context=None,
    ):
        chat_id = message.chat.id
        voice_path: Path | None = None
        user_text = None
        incoming_logged = False

        def _log_voice_incoming() -> None:
            nonlocal incoming_logged
            if incoming_logged:
                return
            user_logger.info(
                log_incoming(
                    message,
                    "голосовое сообщение",
                    message_content_override=user_text,
                )
            )
            incoming_logged = True

        try:
            _cancel_media_music_searches(
                cancel_music_search, cancel_popular_search, message
            )

            if message.voice.duration > config.MAX_VOICE_DURATION:
                bot.reply_to(
                    message,
                    f"Голосовое слишком длинное.\nЛимит: {config.MAX_VOICE_DURATION} сек.",
                )
                return

            config.TEMP_DIR.mkdir(parents=True, exist_ok=True)
            # A unique path prevents concurrent deliveries of the same Telegram
            # file_unique_id from overwriting each other's audio.
            with tempfile.NamedTemporaryFile(
                dir=config.TEMP_DIR,
                prefix="voice_",
                suffix=".ogg",
                delete=False,
            ) as temporary_file:
                voice_path = Path(temporary_file.name)

            audio_bytes = _download_file_bytes(
                bot,
                message.voice.file_id,
                cancel_event=media_shutdown_event,
                download_tracker=track_media_download,
            )
            voice_path.write_bytes(audio_bytes)
            if media_shutdown_event.is_set():
                return
            _validate_audio_file(voice_path, cancel_event=media_shutdown_event)
            if media_shutdown_event.is_set():
                return

            media_client = _media_groq_client(groq_client)
            user_id = get_message_actor_id(message)
            context_token = set_current_user(user_id)
            try:
                with voice_path.open("rb") as audio_file:
                    transcription = audio_transcription(
                        media_client,
                        audio_seconds=message.voice.duration,
                        file=audio_file,
                        model=config.GROQ_WHISPER_MODEL,
                        response_format="text",
                        usage_type="voice",
                        timeout=4.0,
                    )
            finally:
                reset_current_user(context_token)

            if isinstance(transcription, str):
                user_text = transcription.strip()
            elif transcription is None:
                user_text = ""
            else:
                user_text = str(transcription).strip()
            _log_voice_incoming()

            max_text_length = getattr(request_guard, "max_text_length", None)
            if (
                user_text
                and isinstance(max_text_length, int)
                and len(user_text) > max_text_length
            ):
                bot.reply_to(
                    message,
                    "Распознанный текст слишком длинный. Сократи голосовое сообщение и попробуй снова.",
                )
                return

            if user_text and not media_shutdown_event.is_set():
                process_ai_message(
                    bot,
                    ai_service,
                    chat_id,
                    user_text,
                    on_music_search=music_search_handler or on_music_search,
                    actor_id=get_message_actor_id(message),
                    actor_name=(
                        getattr(getattr(message, "from_user", None), "first_name", None)
                        or getattr(
                            getattr(message, "from_user", None), "username", None
                        )
                    )
                    if get_message_actor_id(message) is not None
                    else None,
                    typing_status=typing_status,
                    request_type="voice",
                    request_guard=request_guard,
                    guard_checked=guard_decision is not None,
                    guard_decision=guard_decision,
                    admission_context=admission_context,
                    cancel_event=media_shutdown_event,
                    routing_context=(
                        getattr(
                            getattr(message, "reply_to_message", None), "text", None
                        )
                        or getattr(
                            getattr(message, "reply_to_message", None), "caption", None
                        )
                    ),
                )
            elif not media_shutdown_event.is_set():
                bot.reply_to(message, "Не получилось разобрать речь. Попробуй ещё раз.")

        except GroqQuotaExceeded as exc:
            logger.warning(
                "[GROQ][QUOTA][WHISPER_REJECTED] exception=%s chat=%s model=%s reason=%s retry_after=%.1f",
                type(exc).__name__,
                chat_id,
                exc.model,
                exc.reason,
                exc.retry_after,
                exc_info=True,
            )
            actor_id = get_message_actor_id(message)
            user_logger.error(
                "ERROR | chat=%s | user_id=%s | reason=whisper_quota_exceeded",
                chat_id,
                actor_id
                if isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
                else "unknown",
            )
            send_quota_notice(
                bot,
                chat_id,
                exc,
                feature="voice",
                actor_id=get_message_actor_id(message),
            )
        except PermissionDeniedError:
            logger.warning(
                "[GROQ][VOICE][PROVIDER_FORBIDDEN] chat=%s",
                chat_id,
            )
            actor_id = get_message_actor_id(message)
            user_logger.error(
                "ERROR | chat=%s | user_id=%s | reason=voice_provider_forbidden",
                chat_id,
                actor_id
                if isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
                else "unknown",
            )
            bot.reply_to(
                message,
                "Голосовой сервис ИИ временно недоступен со стороны провайдера. "
                "Попробуй написать текстом.",
            )
        except Exception:
            if media_shutdown_event.is_set():
                logger.debug("voice processing cancelled during shutdown")
                return
            logger.exception("Ошибка обработки голосового сообщения в чате %s", chat_id)
            actor_id = get_message_actor_id(message)
            user_logger.error(
                "ERROR | chat=%s | user_id=%s | reason=voice_processing_failed",
                chat_id,
                actor_id
                if isinstance(actor_id, int)
                and not isinstance(actor_id, bool)
                and actor_id > 0
                else "unknown",
            )
            bot.reply_to(message, "Не получилось распознать голосовое сообщение.")
        finally:
            # Log early exits and failures too; successful paths already logged
            # immediately after Whisper and are protected against duplicates.
            _log_voice_incoming()
            if voice_path is not None:
                try:
                    voice_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning(
                        "Не удалось удалить временное голосовое сообщение %s",
                        voice_path,
                    )

    def _handle_sticker(
        message,
        music_search_handler=None,
        guard_decision=None,
        admission_context=None,
    ):
        chat_id = message.chat.id
        _cancel_media_music_searches(
            cancel_music_search, cancel_popular_search, message
        )

        user_logger.info(log_incoming(message, "стикер"))
        try:
            sticker = message.sticker
            file_id = (
                sticker.thumbnail.file_id if sticker.thumbnail else sticker.file_id
            )
            image_bytes = _download_file_bytes(
                bot,
                file_id,
                cancel_event=media_shutdown_event,
                download_tracker=track_media_download,
            )
            description = _describe_image(
                groq_client,
                image_bytes,
                "Опиши стикер коротко, 3–6 словами. Укажи эмоцию или действие.",
                get_message_actor_id(message),
                "sticker",
            )
            prompt = f"[Стикер: {description}]"
        except GroqQuotaExceeded as exc:
            logger.warning(
                "[GROQ][QUOTA][VISION_REJECTED] chat=%s model=%s reason=%s retry_after=%.1f",
                chat_id,
                exc.model,
                exc.reason,
                exc.retry_after,
            )
            send_quota_notice(
                bot,
                chat_id,
                exc,
                feature="photo",
                actor_id=get_message_actor_id(message),
            )
            return
        except Exception:
            logger.exception("Не удалось распознать стикер в чате %s", chat_id)
            emoji = message.sticker.emoji or "неизвестная эмоция"
            prompt = f"[Стикер: эмоция {emoji}]"

        if media_shutdown_event.is_set():
            return
        process_ai_message(
            bot,
            ai_service,
            chat_id,
            prompt,
            on_music_search=music_search_handler or on_music_search,
            is_sticker=True,
            actor_id=get_message_actor_id(message),
            actor_name=(
                getattr(getattr(message, "from_user", None), "first_name", None)
                or getattr(getattr(message, "from_user", None), "username", None)
            )
            if get_message_actor_id(message) is not None
            else None,
            request_type="sticker",
            request_guard=request_guard,
            guard_checked=guard_decision is not None,
            guard_decision=guard_decision,
            admission_context=admission_context,
            cancel_event=media_shutdown_event,
        )

    def _handle_photo(
        message,
        music_search_handler=None,
        typing_status=None,
        guard_decision=None,
        admission_context=None,
    ):
        chat_id = message.chat.id
        _cancel_media_music_searches(
            cancel_music_search, cancel_popular_search, message
        )

        try:
            image_bytes = _download_file_bytes(
                bot,
                message.photo[-1].file_id,
                cancel_event=media_shutdown_event,
                download_tracker=track_media_download,
            )
            description = _describe_image(
                groq_client,
                image_bytes,
                "Перепиши текст или условие задачи с картинки. Если текста нет, кратко опиши изображение.",
                get_message_actor_id(message),
                "photo",
            )
            caption = (
                f" Подпись пользователя: «{message.caption}». "
                if message.caption
                else ""
            )
            prompt = f"[Фото: {description}].{caption}"
        except GroqQuotaExceeded as exc:
            logger.warning(
                "[GROQ][QUOTA][VISION_REJECTED] chat=%s model=%s reason=%s retry_after=%.1f",
                chat_id,
                exc.model,
                exc.reason,
                exc.retry_after,
            )
            send_quota_notice(
                bot,
                chat_id,
                exc,
                feature="photo",
                actor_id=get_message_actor_id(message),
            )
            return
        except Exception:
            logger.exception("Не удалось распознать фото в чате %s", chat_id)
            prompt = "Пользователь прислал фото, но я не смог его распознать."

        if media_shutdown_event.is_set():
            return
        process_ai_message(
            bot,
            ai_service,
            chat_id,
            prompt,
            on_music_search=music_search_handler or on_music_search,
            actor_id=get_message_actor_id(message),
            actor_name=(
                getattr(getattr(message, "from_user", None), "first_name", None)
                or getattr(getattr(message, "from_user", None), "username", None)
            )
            if get_message_actor_id(message) is not None
            else None,
            typing_status=typing_status,
            request_type="photo",
            request_guard=request_guard,
            guard_checked=guard_decision is not None,
            guard_decision=guard_decision,
            admission_context=admission_context,
            cancel_event=media_shutdown_event,
        )

    @bot.message_handler(content_types=["video"])
    def handle_video(message):
        """Handle an incoming video by extracting and processing its audio."""
        _cancel_media_music_searches(
            cancel_music_search, cancel_popular_search, message
        )

        user_logger.info(log_incoming(message, "видео"))
        bot.reply_to(
            message,
            "Ого, видео!  Я пока не умею смотреть видео напрямую, "
            "но можешь прислать скриншот — я его разберу.",
        )

    def _run_guarded_media(message, handler, media_type: str) -> None:
        # Voice logging is deferred until Whisper completes so the recognized
        # text can be included. Other media is logged only after admission.
        admission_context = get_current_admission_context()
        if admission_context is None or admission_context.update is not message:
            admission_context = AdmissionContext(
                message,
                request_guard=request_guard,
            )
        decision = admission_context.acquire_category(
            request_guard,
            category=media_type,
            content_length=len(getattr(message, "caption", None) or ""),
            reserve_concurrency=True,
            defer_limit_warning=True,
        )
        if not decision.allowed:
            logger.warning(
                "Медиа-запрос отклонён RequestGuard. Чат: %s, тип: %s, причина: %s.",
                message.chat.id,
                media_type,
                decision.reason,
            )
            try:
                send_request_guard_notice(
                    bot,
                    message.chat.id,
                    decision,
                    category=media_type,
                )
            finally:
                admission_context.flush_deferred_warning(request_guard)
                admission_context.release(request_guard)
            return

        if media_type == "photo":
            user_logger.info(log_incoming(message, "фото"))

        if not media_processing_slots.acquire(blocking=False):
            try:
                bot.reply_to(
                    message,
                    "Сейчас обрабатывается слишком много медиа. Попробуй ещё раз немного позже.",
                )
            finally:
                try:
                    admission_context.flush_deferred_warning(request_guard)
                finally:
                    admission_context.release(request_guard)
            return

        if admission_context.concurrency_reserved:
            admission_context.handoff_to_background()

        music_search_handler = None
        release_lock = threading.Lock()
        released = False
        def finish_once():
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            media_processing_slots.release()
            try:
                admission_context.flush_deferred_warning(request_guard)
            finally:
                if (
                    admission_context.transferred_to_background
                    and not (
                        isinstance(music_search_handler, _AdmissionMusicSearchAdapter)
                        and music_search_handler.transferred
                    )
                ):
                    admission_context.release_background(request_guard)
                elif not admission_context.transferred_to_background:
                    admission_context.release(request_guard)

        def process_media():
            nonlocal active_media_handlers, music_search_handler
            with media_activity_lock:
                active_media_handlers += 1
            try:
                if media_shutdown_event.is_set():
                    return
                music_search_handler = (
                    _AdmissionMusicSearchAdapter(on_music_search, admission_context)
                    if on_music_search is not None
                    else None
                )
                if media_type in {"voice", "photo"}:
                    with TypingStatus(bot, message.chat.id) as typing_status:
                        handler(
                            message,
                            music_search_handler,
                            typing_status=typing_status,
                            guard_decision=decision,
                            admission_context=admission_context,
                        )
                else:
                    handler(
                        message,
                        music_search_handler,
                        guard_decision=decision,
                        admission_context=admission_context,
                    )
            except Exception:
                logger.exception(
                    "media.worker_failed | chat=%s type=%s",
                    message.chat.id,
                    media_type,
                )
                try:
                    bot.reply_to(
                        message,
                        "Не удалось обработать медиа. Попробуй отправить его ещё раз.",
                    )
                except Exception:
                    logger.debug(
                        "media.worker_failure_notice_failed | chat=%s type=%s",
                        message.chat.id,
                        media_type,
                        exc_info=True,
                    )
            finally:
                try:
                    finish_once()
                finally:
                    with media_activity_lock:
                        active_media_handlers = max(0, active_media_handlers - 1)

        rejected_by_shutdown = False
        submit_failed = False
        future = None
        with media_lifecycle_lock:
            if media_shutdown_event.is_set():
                rejected_by_shutdown = True
            else:
                try:
                    future = media_executor.submit(process_media)
                except RuntimeError:
                    submit_failed = True
                else:
                    with media_futures_lock:
                        media_futures.add(future)
        if rejected_by_shutdown:
            finish_once()
            return
        if submit_failed:
            finish_once()
            try:
                bot.reply_to(message, "Медиа-обработка временно недоступна. Попробуй позже.")
            except Exception:
                logger.debug("media.submit_rejection_notice_failed", exc_info=True)
            return
        if future is None:
            finish_once()
            return

        def on_media_done(completed):
            if completed.cancelled():
                finish_once()
            with media_futures_lock:
                media_futures.discard(completed)
        future.add_done_callback(on_media_done)

    def begin_shutdown_media_workers() -> None:
        """Reject new media tasks and cancel queued futures without waiting."""
        with media_lifecycle_lock:
            media_shutdown_event.set()
            media_executor.shutdown(wait=False, cancel_futures=True)

    def wait_for_media_workers(wait_timeout: float = 5.0) -> bool:
        """Wait for registered media tasks within the supplied deadline."""
        if isinstance(wait_timeout, bool) or not isinstance(wait_timeout, (int, float)):
            raise ValueError("wait_timeout must be finite and non-negative")
        try:
            timeout = float(wait_timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError(
                "wait_timeout must be finite and non-negative"
            ) from exc
        if (
            not math.isfinite(timeout)
            or timeout < 0
            or timeout > threading.TIMEOUT_MAX
        ):
            raise ValueError("wait_timeout must be finite and non-negative")
        with media_futures_lock:
            futures = tuple(media_futures)
        if not futures:
            return True
        _done, pending = wait(
            futures,
            timeout=min(MEDIA_SHUTDOWN_TIMEOUT_SECONDS, timeout),
        )
        return not pending

    def shutdown_media_workers(wait_timeout: float = 5.0) -> bool:
        """Compatibility wrapper for callers that still combine signal and wait."""
        begin_shutdown_media_workers()
        return wait_for_media_workers(wait_timeout)

    shutdown_media_workers.begin_shutdown = begin_shutdown_media_workers
    shutdown_media_workers.wait_for_shutdown = wait_for_media_workers

    @bot.message_handler(content_types=["voice"])
    def handle_voice(message):
        """Process an incoming voice message through bounded Whisper transcription."""
        _run_guarded_media(message, _handle_voice, "voice")

    @bot.message_handler(content_types=["sticker"])
    def handle_sticker(message):
        """Process an incoming sticker using the supported media workflow."""
        _run_guarded_media(message, _handle_sticker, "sticker")

    @bot.message_handler(content_types=["photo"])
    def handle_photo(message):
        """Process an incoming photo using the supported media workflow."""
        _run_guarded_media(message, _handle_photo, "photo")

    return shutdown_media_workers
