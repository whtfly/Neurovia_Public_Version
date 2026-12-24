# Neurovia

[English](README.md) · [Русский](README.ru.md)

**Neurovia** is a multifunctional Telegram bot for AI conversations, music discovery, multimedia processing, and application management.

> The documentation describes the implementation in the current release. If documentation and code differ, the code is the source of truth.

## Features

- **AI assistant:** conversational AI with history, specialized roles, help with learning and programming, translation, writing, and humor.
- **Music:** audio search and downloads, song lyrics, track continuation, and popular-track discovery. Voice messages are transcribed through Whisper and handled as text; audio-based song recognition is not provided. The modular `music/` subsystem separates domain, ports, application workflows, provider infrastructure, Telegram presentation, and runtime composition. Search and download work use bounded queues, deadlines, cancellation, and provider fallback. Top-10 lookups use a bounded background worker pool with four workers, eight pending slots, and at most one pending lookup per user. YouTube bot-check/sign-in failures suppress YouTube choices for the current search session; a new search restores them. Artist parsing is best-effort, and cookie-based authentication or CAPTCHA bypass is intentionally unsupported.
- **Multimedia:** photo and sticker analysis, speech recognition for Telegram voice messages.
- **User tools:** interactive main menu, conversation history cleanup, and cancellation of music operations.
- **Administration:** user registry, user profiles, moderation, API diagnostics, and access control.
- **Operations:** request limits, persistent Groq quotas, SQLite caching, daily reports, Silent Chat, and a separate Control Manager.

The music runtime has distinct ordinary audio-search, lyrics-led candidate-search, and direct-discovery paths. Their coordinators share provider infrastructure but have different inputs, identity checks, deadlines, and fallback rules. See [Music Architecture](docs/MUSIC_ARCHITECTURE.md) before consolidating or removing modules.

See the [Feature Catalog](docs/FEATURES.md) for supported scenarios, commands, and limitations.

## Documentation

| Document | Description |
|---|---|
| [Feature Catalog](docs/FEATURES.md) | Bot capabilities, user scenarios, commands, and administrative tools |
| [Music Architecture](docs/MUSIC_ARCHITECTURE.md) | Music search architecture, provider behavior, and known limitations |
| [Configuration](docs/CONFIGURATION.md) | Environment variables and required/optional settings |
| [Developer Guide](docs/DEVELOPMENT.md) | Architecture, contribution rules, tests, and engineering conventions |
| [Control Manager](docs/CONTROL_MANAGER.md) | Remote management of the main process |
| [Architecture Decision Records](docs/adr/README.md) | Decisions about SQLite, IPC, quotas, and task queues |
| [Deprecation Register](docs/DEPRECATIONS.md) | Compatibility paths and conditions for safe removal |

## Technology Stack

- Python 3.11+
- pyTelegramBotAPI, Groq API
- yt-dlp, ytmusicapi, Genius HTTP API, LRCLIB
- Pillow, psutil, requests
- SQLite
- FFmpeg/FFprobe; Node.js may be required for certain YouTube scenarios

## Requirements

- Python 3.11 or newer.
- A Telegram Bot Token and a Groq API Key.
- Internet access.
- FFmpeg and FFprobe for audio processing.
- Node.js when required by the selected YouTube workflow and environment.

## Quick Start (PowerShell)

Run these commands from the project root:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip check
Copy-Item .env.example .env
```

Set the required `TELEGRAM_TOKEN` and `GROQ_API_KEY` values in `.env`, then start the bot:

```powershell
python main.py
```

If PowerShell blocks virtual-environment activation, use the interpreter directly:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

All settings are documented in [`.env.example`](.env.example) and the [configuration guide](docs/CONFIGURATION.md). Never commit `.env` files, tokens, or API keys.

## Rebuilding the Virtual Environment

For a clean dependency refresh, preserve the old environment instead of deleting it immediately. Run from the project root in PowerShell:

```powershell
if (Test-Path .venv) {
    Rename-Item .venv ".venv.backup-$(Get-Date -Format yyyyMMdd-HHmmss)"
}
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip check
```

The backup can be removed after the new environment is verified. Keep the existing `.env`, SQLite databases, logs, downloads, and other runtime data: recreating `.venv` does not require touching them. The repository currently uses version ranges for several dependencies and does not provide a fully pinned lock file, so a fresh environment may resolve newer compatible releases. Record `python -m pip freeze` when diagnosing a dependency-specific regression.

## Tests and Code Quality

Run the checks in the new environment:

```powershell
python -m ruff check .
python -m mypy
python -m compileall -q .
python -m pytest -q
```

The CI workflow runs these static/type/compile checks and the full pytest suite on Python 3.11 for Linux and Windows. A local `pip check` verifies installed package metadata consistency; it does not replace runtime or regression tests.

## Data and Logs

- `storage/data/neurovia.sqlite3` — users, conversation history, Groq quotas, moderation, and metrics.
- `storage/data/music_cache.sqlite3` — music metadata and search results.
- `logs/` — application and Control Manager logs.

Do not delete SQLite databases or WAL files while the application is running. Local data, media, logs, and secrets must not be committed to Git.

## Feedback and Contacts

Found a bug or have an idea? Open an issue in the repository or contact the project author:

- **Telegram bot:** [@NEUR0VIA_bot](https://t.me/NEUR0VIA_bot) — currently available in limited introductory mode, subject to daily API quotas.
- **Author:** [@ur_rnaster](https://t.me/ur_rnaster)
- **YouTube:** [@whtfly](https://www.youtube.com/@whtfly)
- **TikTok:** [@whtflyx](https://www.tiktok.com/@whtflyx)

---

[Русская версия документации](README.ru.md)
