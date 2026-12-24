"""Конфигурация Neurovia: переменные окружения, лимиты и пути ресурсов."""

import math
import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

from core.bot_status import load_bot_status_settings

from core.timezone_config import (
    BOT_TZ as BOT_TZ,
    BOT_TIMEZONE_LABEL as BOT_TIMEZONE_LABEL,
    BOT_TIMEZONE_NAME as BOT_TIMEZONE_NAME,
)


# Корневая папка проекта
BASE_DIR = Path(__file__).resolve().parent

# Загружаем переменные окружения
load_dotenv(BASE_DIR / ".env")


def get_required_env(name: str) -> str:
    """Возвращает обязательную переменную окружения или сообщает об ошибке настройки."""
    value = os.getenv(name)

    if not value:
        raise ValueError(f"Не найдена обязательная настройка {name}. Проверь файл .env")

    return value


def _get_positive_int_env(name: str, default: int) -> int:
    """Читает положительное целое значение и останавливает запуск при ошибке настройки."""
    raw_value = os.getenv(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise ValueError(f"{name} должен быть положительным целым числом.") from exc
    if value < 1:
        raise ValueError(f"{name} должен быть положительным целым числом.")
    return value


def _get_nonnegative_float_env(name: str, default: float) -> float:
    """Читает конечное неотрицательное число из переменной окружения."""
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as exc:
        raise ValueError(
            f"{name} должен быть конечным неотрицательным числом."
        ) from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} должен быть конечным неотрицательным числом.")
    return value


# API-ключи
TELEGRAM_TOKEN = get_required_env("TELEGRAM_TOKEN")
GROQ_API_KEY = get_required_env("GROQ_API_KEY")

# Необязательные настройки
GENIUS_TOKEN = os.getenv("GENIUS_TOKEN")

BOT_STATUS_SETTINGS = load_bot_status_settings()
BOT_STATUS_SYNC_ENABLED = BOT_STATUS_SETTINGS.enabled
BOT_BASE_NAME = BOT_STATUS_SETTINGS.base_name
BOT_STATUS_NAME_ONLINE = BOT_STATUS_SETTINGS.online_suffix
BOT_STATUS_NAME_MAINTENANCE = BOT_STATUS_SETTINGS.maintenance_suffix
BOT_STATUS_NAME_OFFLINE = BOT_STATUS_SETTINGS.offline_suffix


def _parse_yt_dlp_proxy() -> str | None:
    """Validate an optional proxy used exclusively by YouTube yt-dlp calls."""
    value = os.getenv("MUSIC_YTDLP_PROXY", os.getenv("YT_DLP_PROXY", "")).strip()
    if not value:
        return None
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme.casefold()
            in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"}
            and bool(parsed.hostname)
            and not parsed.fragment
            and not any(character.isspace() for character in value)
        )
        _ = parsed.port
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "MUSIC_YTDLP_PROXY (или YT_DLP_PROXY) должен быть URL HTTP(S) или SOCKS с указанным хостом."
        )
    return value


def _parse_yt_dlp_player_clients() -> tuple[str, ...]:
    """Parse supported YouTube extractor clients, defaulting to clients that do not select the android_vr GVS-token path."""
    allowed = {
        "android",
        "android_vr",
        "ios",
        "mweb",
        "tv",
        "tv_embedded",
        "web",
        "web_embedded",
        "web_music",
        "web_creator",
        "web_safari",
    }
    raw = os.getenv(
        "MUSIC_YOUTUBE_PLAYER_CLIENTS",
        os.getenv("YT_DLP_PLAYER_CLIENTS", ""),
    ).strip()
    if not raw:
        return ("ios", "web")
    clients = tuple(
        dict.fromkeys(
            item.strip().casefold() for item in raw.split(",") if item.strip()
        )
    )
    if not clients or any(client not in allowed for client in clients):
        raise ValueError(
            "MUSIC_YOUTUBE_PLAYER_CLIENTS (или YT_DLP_PLAYER_CLIENTS) содержит неподдерживаемый YouTube player client."
        )
    return clients


YT_DLP_PROXY = _parse_yt_dlp_proxy()
YT_DLP_PLAYER_CLIENTS = _parse_yt_dlp_player_clients()
MUSIC_YTDLP_PROXY = YT_DLP_PROXY
MUSIC_YOUTUBE_PLAYER_CLIENTS = YT_DLP_PLAYER_CLIENTS
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0"))
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
_required_channel_id_raw = os.getenv("REQUIRED_CHANNEL_ID", "").strip()
REQUIRED_CHANNEL_ID: int | None = None
REQUIRED_CHANNEL_URL = os.getenv("REQUIRED_CHANNEL_URL", "").strip()


def _validate_required_channel_url(value: str) -> str:
    """Проверяет, что ссылка обязательной подписки ведёт на Telegram."""
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname == "t.me"
            and parsed.port is None
            and not parsed.username
            and not parsed.password
            and parsed.path not in {"", "/"}
            and not parsed.query
            and not parsed.fragment
            and not any(character.isspace() for character in value)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "REQUIRED_CHANNEL_URL должен быть HTTPS-ссылкой вида "
            "https://t.me/channel или https://t.me/+invite."
        )
    return value


if _required_channel_id_raw:
    try:
        REQUIRED_CHANNEL_ID = int(_required_channel_id_raw)
    except ValueError as exc:
        raise ValueError(
            "REQUIRED_CHANNEL_ID должен быть числовым Telegram ID канала."
        ) from exc
    if REQUIRED_CHANNEL_ID >= 0:
        raise ValueError("REQUIRED_CHANNEL_ID должен быть отрицательным ID канала.")
    if not REQUIRED_CHANNEL_URL:
        raise ValueError(
            "REQUIRED_CHANNEL_URL обязателен, если включена проверка подписки."
        )
    REQUIRED_CHANNEL_URL = _validate_required_channel_url(REQUIRED_CHANNEL_URL)


def _parse_int_set_env(name: str) -> frozenset[int]:
    """Разбирает список числовых Telegram ID, разделённых запятыми."""
    result: set[int] = set()
    for item in os.getenv(name, "").split(","):
        value = item.strip()
        if not value:
            continue
        try:
            parsed = int(value)
        except ValueError as exc:
            raise ValueError(
                f"{name} должен содержать числовые Telegram ID через запятую."
            ) from exc
        if parsed == 0:
            raise ValueError(f"{name} не должен содержать Telegram ID равный нулю.")
        result.add(parsed)
    return frozenset(result)


def _parse_silent_chat_ids() -> frozenset[int]:
    """Объединяет настроенные служебные чаты с административной группой."""
    chat_ids = set(_parse_int_set_env("SILENT_CHAT_IDS"))
    if ADMIN_CHAT_ID < 0:
        chat_ids.add(ADMIN_CHAT_ID)
    return frozenset(chat_ids)


def _parse_admin_ids() -> frozenset[int]:
    values = [os.getenv("ADMIN_IDS", ""), str(ADMIN_ID or "")]
    result: set[int] = set()
    for raw in values:
        for item in raw.split(","):
            value = item.strip()
            if not value:
                continue
            try:
                admin_id = int(value)
            except ValueError as exc:
                raise ValueError(
                    "ADMIN_IDS должен содержать числовые Telegram ID через запятую."
                ) from exc
            if admin_id > 0:
                result.add(admin_id)
    return frozenset(result)


ADMIN_IDS = _parse_admin_ids()
SILENT_CHAT_IDS = _parse_silent_chat_ids()

# Явный размер пула обработчиков pyTelegramBotAPI для предсказуемой нагрузки.
TELEGRAM_NUM_THREADS = _get_positive_int_env("TELEGRAM_NUM_THREADS", 8)


# Модели Groq
GROQ_CHAT_MODEL = "openai/gpt-oss-120b"
GROQ_CLASSIFIER_MODEL = "openai/gpt-oss-20b"
GROQ_VISION_MODEL = "qwen/qwen3.8-27b"
GROQ_WHISPER_MODEL = "whisper-large-v3"

# Лимиты организации Groq для текущего тарифа. Для каждой модели действует
# отдельный бюджет; значения можно переопределить через переменные окружения.
GROQ_CHAT_RPM = _get_positive_int_env("GROQ_CHAT_RPM", 30)
GROQ_CHAT_RPD = _get_positive_int_env("GROQ_CHAT_RPD", 1000)
GROQ_CHAT_TPM = _get_positive_int_env("GROQ_CHAT_TPM", 8000)
GROQ_CHAT_TPD = _get_positive_int_env("GROQ_CHAT_TPD", 200000)

GROQ_CLASSIFIER_RPM = _get_positive_int_env("GROQ_CLASSIFIER_RPM", 30)
GROQ_CLASSIFIER_RPD = _get_positive_int_env("GROQ_CLASSIFIER_RPD", 1000)
GROQ_CLASSIFIER_TPM = _get_positive_int_env("GROQ_CLASSIFIER_TPM", 8000)
GROQ_CLASSIFIER_TPD = _get_positive_int_env("GROQ_CLASSIFIER_TPD", 200000)

GROQ_VISION_RPM = _get_positive_int_env("GROQ_VISION_RPM", 30)
GROQ_VISION_RPD = _get_positive_int_env("GROQ_VISION_RPD", 1000)
GROQ_VISION_TPM = _get_positive_int_env("GROQ_VISION_TPM", 8000)
GROQ_VISION_TPD = _get_positive_int_env("GROQ_VISION_TPD", 200000)

GROQ_WHISPER_RPM = _get_positive_int_env("GROQ_WHISPER_RPM", 20)
GROQ_WHISPER_RPD = _get_positive_int_env("GROQ_WHISPER_RPD", 2000)
GROQ_WHISPER_AUDIO_SECONDS_PER_HOUR = _get_positive_int_env(
    "GROQ_WHISPER_AUDIO_SECONDS_PER_HOUR", 7200
)
GROQ_WHISPER_AUDIO_SECONDS_PER_DAY = _get_positive_int_env(
    "GROQ_WHISPER_AUDIO_SECONDS_PER_DAY", 28800
)
GROQ_QUOTA_SAFETY_MARGIN = float(os.getenv("GROQ_QUOTA_SAFETY_MARGIN", "0.9"))

# Ограничения пользовательских запросов независимы от квот организации Groq.
# Скользящие 60-секундные лимиты на пользователя; квоты Groq учитываются отдельно.
REQUEST_GUARD_REQUESTS_PER_MINUTE = _get_positive_int_env(
    "REQUEST_GUARD_REQUESTS_PER_MINUTE", 100
)
REQUEST_GUARD_TOTAL_RPM = _get_positive_int_env("REQUEST_GUARD_TOTAL_RPM", 11)
REQUEST_GUARD_TEXT_RPM = _get_positive_int_env("REQUEST_GUARD_TEXT_RPM", 5)
REQUEST_GUARD_VOICE_RPM = _get_positive_int_env("REQUEST_GUARD_VOICE_RPM", 5)
REQUEST_GUARD_PHOTO_RPM = _get_positive_int_env("REQUEST_GUARD_PHOTO_RPM", 3)
REQUEST_GUARD_MUSIC_RPM = _get_positive_int_env("REQUEST_GUARD_MUSIC_RPM", 9)
# Поиск использует часть общего лимита музыкальных запросов.
REQUEST_GUARD_MUSIC_SEARCH_RPM = _get_positive_int_env(
    "REQUEST_GUARD_MUSIC_SEARCH_RPM", 3
)
REQUEST_GUARD_STICKER_RPM = _get_positive_int_env("REQUEST_GUARD_STICKER_RPM", 6)
REQUEST_GUARD_MIN_INTERVAL_SECONDS = _get_nonnegative_float_env(
    "REQUEST_GUARD_MIN_INTERVAL_SECONDS", 0.6
)


# Ограничения
MAX_HISTORY_MESSAGES = 30
MAX_HISTORY_CONTEXT_MESSAGES = int(os.getenv("MAX_HISTORY_CONTEXT_MESSAGES", "6"))
MAX_HISTORY_CONTEXT_CHARS = int(os.getenv("MAX_HISTORY_CONTEXT_CHARS", "2400"))
MAX_VOICE_DURATION = 60
# Оставляет запас относительно ограничения Telegram Bot API на загрузку 50 MiB.
MAX_AUDIO_UPLOAD_BYTES = 49 * 1024 * 1024
# Ограничивает загрузку источника, даже если yt-dlp не может заранее определить размер.
MAX_AUDIO_SOURCE_BYTES = 150 * 1024 * 1024
MAX_AI_RESPONSE_TOKENS = int(os.getenv("MAX_AI_RESPONSE_TOKENS", "1200"))
GROQ_MIN_COMPLETION_TOKENS = int(os.getenv("GROQ_MIN_COMPLETION_TOKENS", "256"))
if not 1 <= GROQ_MIN_COMPLETION_TOKENS <= MAX_AI_RESPONSE_TOKENS:
    raise ValueError(
        "GROQ_MIN_COMPLETION_TOKENS must be between 1 and MAX_AI_RESPONSE_TOKENS"
    )


# Папки проекта и единая база данных
DATA_DIR = BASE_DIR / "storage" / "data"
DATABASE_PATH = DATA_DIR / "neurovia.sqlite3"
LOG_DIR = BASE_DIR / "logs"
TEMP_DIR = BASE_DIR / "temp"

# Кэш музыкальных метаданных и поиска: SQLite на диске и небольшой LRU в памяти.
MUSIC_CACHE_DB_PATH = DATA_DIR / "music_cache.sqlite3"
MUSIC_CACHE_ENABLED = os.getenv("MUSIC_CACHE_ENABLED", "true").strip().lower() not in {
    "0",
    "false",
    "no",
    "off",
}
MUSIC_CACHE_MAX_BYTES = 500 * 1024 * 1024
MUSIC_CACHE_MEMORY_BYTES = 48 * 1024 * 1024
MUSIC_CACHE_MAX_TRACKS = 100_000
MUSIC_SEARCH_CACHE_TTL_SECONDS = 30 * 60


# Внешние программы
BIN_DIR = BASE_DIR / "bin"

NODE_PATH = (
    os.getenv("NODE_PATH")
    or (BIN_DIR / "node.exe" if (BIN_DIR / "node.exe").is_file() else None)
    or shutil.which("node")
)

FFMPEG_PATH = (
    os.getenv("FFMPEG_PATH")
    or (
        str(BIN_DIR)
        if ((BIN_DIR / "ffmpeg.exe").is_file() and (BIN_DIR / "ffprobe.exe").is_file())
        else None
    )
    or shutil.which("ffmpeg")
)

FFPROBE_PATH = (
    os.getenv("FFPROBE_PATH")
    or (BIN_DIR / "ffprobe.exe" if (BIN_DIR / "ffprobe.exe").is_file() else None)
    or shutil.which("ffprobe")
)
