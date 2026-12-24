"""yt-dlp audio download and provider URL validation."""

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, cast
from urllib.parse import urlsplit

import config
import yt_dlp
from music.infrastructure.providers.yt_dlp_search import _soundcloud_ytdlp_cache_dir
from music.infrastructure.provider_runtime import (
    DOWNLOAD_SLOT_WAIT_TIMEOUT,
    DOWNLOAD_TIMEOUT_SECONDS,
    FFmpegWatchdogCancelled,
    FFmpegWatchdogTimeout,
    run_ffmpeg_convert_with_cancel,
    _YtDlpLogger,
    YOUTUBE_PLAYER_CLIENT_PROFILES,
    abandon_provider_probe,
    provider_is_available,
    record_provider_failure,
    record_provider_success,
)

logger = logging.getLogger("music.provider")

_ALLOWED_MUSIC_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
        "soundcloud.com",
        "www.soundcloud.com",
        "m.soundcloud.com",
        "on.soundcloud.com",
        "api-v2.soundcloud.com",
        "api.soundcloud.com",
    }
)


class AudioDownloader:
    """Download audio using the facade's shared runtime hooks and semaphore."""

    def __init__(
        self,
        download_semaphore: threading.BoundedSemaphore,
        acquire_provider_slot: Callable[
            [threading.BoundedSemaphore, threading.Event | None, float], bool
        ],
        build_ydl_options: Callable[[dict], dict],
        download_slot_wait_timeout: float = DOWNLOAD_SLOT_WAIT_TIMEOUT,
        download_timeout_seconds: float = DOWNLOAD_TIMEOUT_SECONDS,
    ) -> None:
        self._download_semaphore = download_semaphore
        self._acquire_provider_slot = acquire_provider_slot
        self._build_ydl_options = build_ydl_options
        self.download_slot_wait_timeout = download_slot_wait_timeout
        self.download_timeout_seconds = download_timeout_seconds

    @staticmethod
    def _is_allowed_music_url(url: str) -> bool:
        """Allow HTTPS track URLs only from the supported music providers."""
        try:
            parsed = urlsplit(str(url).strip())
            hostname = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return False
        if (
            parsed.scheme.lower() != "https"
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False

        return hostname in _ALLOWED_MUSIC_HOSTS

    def download(
        self,
        url: str,
        output_path: str | Path,
        cancel_event: threading.Event | None = None,
        attempt_id: int | None = None,
        on_failure: Callable[[str], None] | None = None,
    ) -> str | None:
        """Скачивает аудио в MP3 и поддерживает отмену текущей операции.

        `on_failure` получает причину cooldown, YouTube sign-in или bot-check.
        """
        attempt_label = attempt_id if attempt_id is not None else "-"
        normalized_url = url.strip() if isinstance(url, str) else ""
        if not normalized_url or not self._is_allowed_music_url(normalized_url):
            logger.warning(
                "[MUSIC][DOWNLOAD][PROVIDER_FAILED] attempt=%s reason=invalid_source_url",
                attempt_label,
            )
            return None

        output_path = str(output_path)
        source_host = urlsplit(normalized_url).hostname or "unknown"
        provider_name = (
            "YouTube"
            if source_host.casefold().endswith(("youtube.com", "youtu.be"))
            else "SoundCloud"
        )
        if not provider_is_available(provider_name, operation="download"):
            logger.info(
                "[MUSIC][DOWNLOAD][COOLDOWN] provider=%s attempt=%s",
                provider_name,
                attempt_label,
            )
            if on_failure is not None:
                try:
                    on_failure("provider_cooldown")
                except Exception:
                    logger.exception(
                        "[MUSIC][DOWNLOAD][FAILURE_CALLBACK_ERROR] attempt=%s",
                        attempt_label,
                    )
            return None
        download_started_at = time.monotonic()

        def log_download_failure(reason: str, error_type: str = "-") -> None:
            """Log a sanitized provider failure and notify the download caller."""
            logger.warning(
                "[MUSIC][DOWNLOAD][PROVIDER_FAILED] attempt=%s reason=%s source=%s error=%s",
                attempt_label,
                reason,
                source_host,
                error_type,
            )

        def check_cancellation(status: dict) -> None:
            """Abort the download when cancellation or the total deadline fires."""
            if cancel_event is not None and cancel_event.is_set():
                raise yt_dlp.utils.DownloadCancelled("Загрузка отменена пользователем.")
            if time.monotonic() - download_started_at > self.download_timeout_seconds:
                raise yt_dlp.utils.DownloadError(
                    "Загрузка аудио превысила общий лимит времени."
                )
            downloaded_bytes = status.get("downloaded_bytes", 0)
            if downloaded_bytes > config.MAX_AUDIO_SOURCE_BYTES:
                raise yt_dlp.utils.DownloadError(
                    "Размер исходного аудио превышает безопасный лимит загрузки."
                )

        options: dict[str, Any] = {
            "format": "bestaudio/best",
            "logger": _YtDlpLogger(),
            "outtmpl": output_path,
            "noplaylist": True,
            "quiet": True,
            "cachedir": (
                _soundcloud_ytdlp_cache_dir()
                if provider_name == "SoundCloud"
                else False
            ),
            # Bound stalled network operations. Hooks handle user cancellation
            # between chunks; socket_timeout bounds the wait for the next chunk.
            "socket_timeout": 20,
            "retries": 1,
            "fragment_retries": 1,
            "file_access_retries": 1,
            "extractor_retries": 1,
            "max_filesize": config.MAX_AUDIO_SOURCE_BYTES,
            "progress_hooks": [check_cancellation],
            "postprocessor_hooks": [check_cancellation],
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }

        try:
            provider_slot_acquired = self._acquire_provider_slot(
                self._download_semaphore,
                cancel_event,
                self.download_slot_wait_timeout,
            )
        except Exception:
            abandon_provider_probe(provider_name, operation="download")
            raise
        if not provider_slot_acquired:
            abandon_provider_probe(provider_name, operation="download")
            if cancel_event is None or not cancel_event.is_set():
                log_download_failure("provider_capacity_timeout")
            else:
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=capacity_wait",
                    attempt_label,
                )
            return None

        output_base = Path(output_path)
        mp3_path = Path(output_path + ".mp3")
        download_succeeded = False

        try:
            if cancel_event is not None and cancel_event.is_set():
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=before_provider",
                    attempt_label,
                )
                return None
            if source_host.casefold().endswith(("youtube.com", "youtu.be")):
                options["_neurovia_youtube_egress"] = True
            self._build_ydl_options(options)

            def run_download() -> None:
                """Run one attempt with yt-dlp's standard audio postprocessors."""
                with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                    run_ffmpeg_convert_with_cancel(
                        lambda: ydl.download([normalized_url]),
                        output_path=output_base,
                        cancel_event=cancel_event,
                        timeout_seconds=self.download_timeout_seconds,
                        started_at=download_started_at,
                    )

            try:
                run_download()
            except yt_dlp.utils.DownloadError as exc:
                message = str(exc)
                normalized_message = message.casefold()
                youtube_clients = tuple(
                    options.get("extractor_args", {})
                    .get("youtube", {})
                    .get("player_client", [])
                )
                age_restricted = _YtDlpLogger._is_age_restriction(message)
                retryable_client_error = (
                    provider_name == "YouTube"
                    and not age_restricted
                    and any(
                        marker in normalized_message
                        for marker in (
                            "not a bot",
                            "bot check",
                            "bot-check",
                            "verify you're human",
                            "confirm you're human",
                            "confirm you are human",
                            "sign in to confirm",
                            "sign in to view",
                            "http error 403",
                            "403 forbidden",
                            "extractor error",
                            "extractor_error",
                            "extractorerror",
                            "unable to extract",
                        )
                    )
                )
                if retryable_client_error:
                    last_error = exc
                    retry_count = 0
                    for profile in YOUTUBE_PLAYER_CLIENT_PROFILES:
                        if tuple(profile) == youtube_clients:
                            continue
                        if retry_count >= 2:
                            break
                        remaining = self.download_timeout_seconds - (
                            time.monotonic() - download_started_at
                        )
                        if remaining <= 5.0 or (
                            cancel_event is not None and cancel_event.is_set()
                        ):
                            break
                        retry_count += 1
                        options["_neurovia_player_client_profile"] = list(profile)
                        self._build_ydl_options(options)
                        logger.warning(
                            "[MUSIC][DOWNLOAD][YOUTUBE_CLIENT_RETRY] attempt=%s "
                            "profile=%s retry=%s",
                            attempt_label,
                            ",".join(profile),
                            retry_count,
                        )
                        check_cancellation({})
                        try:
                            run_download()
                        except yt_dlp.utils.DownloadError as retry_error:
                            last_error = retry_error
                            if _YtDlpLogger._is_age_restriction(str(retry_error)):
                                break
                        else:
                            last_error = None
                            break
                    if last_error is not None:
                        raise last_error
                else:
                    can_retry_android = (
                        provider_name == "YouTube"
                        and "android" not in youtube_clients
                        and (
                            "requested format is not available" in normalized_message
                            or "only images are available for download"
                            in normalized_message
                        )
                        and time.monotonic() - download_started_at
                        < self.download_timeout_seconds
                        and not (cancel_event is not None and cancel_event.is_set())
                    )
                    if not can_retry_android:
                        raise

                    logger.warning(
                        "[MUSIC][DOWNLOAD][YOUTUBE_CLIENT_RETRY] attempt=%s "
                        "previous_clients=%s fallback=android reason=no_downloadable_format",
                        attempt_label,
                        ",".join(youtube_clients) or "default",
                    )
                    options["extractor_args"]["youtube"]["player_client"] = ["android"]
                    check_cancellation({})
                    run_download()

            if cancel_event is not None and cancel_event.is_set():
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=after_provider",
                    attempt_label,
                )
                return None

            if not mp3_path.is_file() or mp3_path.stat().st_size == 0:
                log_download_failure("output_missing")
                logger.error("После скачивания MP3-файл не найден или пуст.")
                return None

            if mp3_path.stat().st_size > config.MAX_AUDIO_UPLOAD_BYTES:
                log_download_failure("upload_file_too_large")
                logger.warning("MP3 превышает безопасный лимит отправки в Telegram.")
                try:
                    mp3_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Не удалось удалить слишком большой MP3.")
                return None

            logger.info(
                "[MUSIC][DOWNLOAD][PROVIDER_SUCCESS] attempt=%s source=%s size_bytes=%s",
                attempt_label,
                source_host,
                mp3_path.stat().st_size,
            )
            logger.info(
                "Музыка успешно скачана. size_bytes=%s", mp3_path.stat().st_size
            )
            provider_name = (
                "YouTube"
                if source_host.casefold().endswith(("youtube.com", "youtu.be"))
                else "SoundCloud"
            )
            record_provider_success(provider_name, operation="download")
            download_succeeded = True
            return output_path

        except FFmpegWatchdogCancelled:
            logger.info(
                "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=ffmpeg_watchdog",
                attempt_label,
            )
            return None

        except FFmpegWatchdogTimeout:
            log_download_failure("ffmpeg_timeout", "FFmpegWatchdogTimeout")
            logger.error(
                "[MUSIC][DOWNLOAD][FFMPEG_TIMEOUT] attempt=%s timeout_seconds=%.1f",
                attempt_label,
                self.download_timeout_seconds,
            )
            return None

        except yt_dlp.utils.DownloadCancelled:
            logger.info(
                "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=provider",
                attempt_label,
            )
            logger.info("Скачивание музыки отменено.")
            return None

        except yt_dlp.utils.DownloadError as exc:
            if cancel_event is None or not cancel_event.is_set():
                message = _YtDlpLogger._sanitize(str(exc))
                normalized_message = message.casefold().replace("’", "'")
                is_youtube_source = source_host.casefold().endswith(
                    ("youtube.com", "youtu.be")
                )
                is_youtube_bot_check = is_youtube_source and any(
                    marker in normalized_message
                    for marker in (
                        "not a bot",
                        "bot check",
                        "bot-check",
                        "verify you're human",
                        "confirm you're human",
                        "confirm you are human",
                    )
                )
                is_youtube_sign_in_required = (
                    is_youtube_source
                    and not _YtDlpLogger._is_age_restriction(message)
                    and (
                        "sign in to confirm" in normalized_message
                        or "sign in to view" in normalized_message
                    )
                )
                is_rate_limited = any(
                    marker in normalized_message
                    for marker in ("429", "too many requests", "rate limit")
                )
                is_provider_timeout = any(
                    marker in normalized_message
                    for marker in ("timed out", "timeout", "timed-out")
                )
                provider_name = "YouTube" if is_youtube_source else "SoundCloud"
                if is_youtube_bot_check or is_youtube_sign_in_required:
                    record_provider_failure(
                        "YouTube", operation="download", cooldown_seconds=180.0
                    )
                    failure_reason = (
                        "youtube_bot_check"
                        if is_youtube_bot_check
                        else "youtube_sign_in_required"
                    )
                    log_download_failure(failure_reason, type(exc).__name__)
                    logger.warning(
                        "YouTube требует входа или проверки пользователя; источник "
                        "этой площадки в текущем поиске будет исключён. source=%s",
                        source_host,
                    )
                    if on_failure is not None:
                        try:
                            on_failure(failure_reason)
                        except Exception:
                            logger.exception(
                                "[MUSIC][DOWNLOAD][FAILURE_CALLBACK_ERROR] attempt=%s",
                                attempt_label,
                            )
                elif (
                    is_rate_limited
                    or is_provider_timeout
                    or _YtDlpLogger._is_server_error(message)
                ):
                    record_provider_failure(
                        provider_name,
                        operation="download",
                        cooldown_seconds=90.0 if is_rate_limited else 45.0,
                    )
                    log_download_failure(
                        "provider_rate_limited"
                        if is_rate_limited
                        else "download_timeout",
                        type(exc).__name__,
                    )
                    logger.warning(
                        "yt-dlp provider is temporarily degraded. source=%s",
                        source_host,
                    )
                elif _YtDlpLogger._is_age_restriction(message):
                    # A per-video age gate is not a provider-wide failure.
                    record_provider_success("YouTube", operation="download")
                    log_download_failure("youtube_age_restricted", type(exc).__name__)
                elif "DRM protected" in message:
                    log_download_failure("drm_protected", type(exc).__name__)
                    logger.warning(
                        "Источник недоступен для скачивания из-за DRM. source=%s",
                        source_host,
                    )
                elif "HTTP Error 403" in message or "403 Forbidden" in message:
                    log_download_failure("http_403", type(exc).__name__)
                    logger.warning(
                        "Источник отклонил запрос (HTTP 403). source=%s. "
                        "Пробуем следующий вариант, если он есть.",
                        source_host,
                    )
                elif any(
                    marker in message.casefold()
                    for marker in (
                        "timed out",
                        "timeout",
                        "превысила общий лимит времени",
                    )
                ):
                    log_download_failure("download_timeout", type(exc).__name__)
                    logger.warning(
                        "yt-dlp не смог завершить загрузку из-за тайм-аута. source=%s",
                        source_host,
                    )
                elif any(
                    marker in message.casefold()
                    for marker in ("size", "размер", "max_filesize")
                ):
                    log_download_failure("source_too_large", type(exc).__name__)
                    logger.warning(
                        "yt-dlp остановил загрузку из-за ограничения размера. source=%s",
                        source_host,
                    )
                else:
                    log_download_failure("provider_error", type(exc).__name__)
                    logger.warning(
                        "yt-dlp не смог скачать источник %s: %s",
                        source_host,
                        _YtDlpLogger._sanitize(message),
                    )
            return None

        except Exception as exc:
            if cancel_event is None or not cancel_event.is_set():
                log_download_failure("unexpected_error", type(exc).__name__)
                logger.exception("Ошибка скачивания музыки.")
            else:
                logger.info(
                    "[MUSIC][DOWNLOAD][CANCELLED] attempt=%s stage=provider_exception",
                    attempt_label,
                )
            return None
        finally:
            # yt-dlp may leave source media and partial downloads when a
            # postprocessor is cancelled or fails. Keep only the validated MP3
            # returned to the caller; remove every other artifact for this job.
            try:
                for artifact in output_base.parent.glob(f"{output_base.name}*"):
                    if download_succeeded and artifact == mp3_path:
                        continue
                    if artifact.is_file() or artifact.is_symlink():
                        try:
                            artifact.unlink(missing_ok=True)
                        except OSError as exc:
                            logger.warning(
                                "[MUSIC][DOWNLOAD][CLEANUP_FAILED] attempt=%s "
                                "artifact=%s error=%s",
                                attempt_label,
                                artifact.name,
                                type(exc).__name__,
                            )
            except OSError as exc:
                logger.warning(
                    "[MUSIC][DOWNLOAD][CLEANUP_FAILED] attempt=%s error=%s",
                    attempt_label,
                    type(exc).__name__,
                )
            abandon_provider_probe(provider_name, operation="download")
            self._download_semaphore.release()
