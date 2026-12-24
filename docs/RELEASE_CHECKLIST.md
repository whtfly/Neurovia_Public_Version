# Release checklist

Назначение: единый gate перед переносом проверенных изменений из private
`whtfly/Neurovia_pravite_repozitoria` в публичный
`whtfly/Neurovia_Public_Version`. Этот документ не разрешает автоматический
перенос, merge или публикацию: целевой commit и момент релиза согласует Team Lead.

## 1. Состояние исходников

- [ ] Проверена целевая private-ветка и зафиксирован исходный commit SHA.
- [ ] Рабочее дерево не содержит случайных изменений, секретов, БД, WAL, логов,
      кэшей, временных файлов и пользовательских данных.
- [ ] Изменения ограничены согласованной областью; нет не связанных с задачей
      массовых форматирований или переименований.
- [ ] Все новые compatibility shims имеют запись в
      [DEPRECATIONS.md](DEPRECATIONS.md): replacement, причина, removal gate
      и дата пересмотра.
- [ ] Список удалённых и оставшихся legacy aliases проверен; защищённые
      compatibility paths отдельно отмечены.
- [ ] Срез music-файлов и legacy aliases сверен с
      [RELEASE_MUSIC_SLICE.md](RELEASE_MUSIC_SLICE.md).

## 2. Автоматические проверки

- [ ] GitHub Actions зелёный на целевом commit (Linux и Windows).
- [ ] В чистом Python 3.11 venv установлены `requirements-dev.txt`; сохранён `python -m pip freeze` для release candidate.
- [ ] `python -m pip check` завершился без конфликтов зависимостей.
- [ ] Полный Ruff: `python -m ruff check .`.
- [ ] `python -m mypy` завершился без ошибок.
- [ ] `python -m compileall -q .` завершился без ошибок.
- [ ] Полная регрессия: `python -m pytest -q`.
- [ ] Архитектурные тесты входят в полный suite:
      `tests/architecture/test_architecture_boundaries.py`,
      `tests/architecture/test_import_cycles.py` и
      `tests/music/test_music_architecture_boundaries.py`.
- [ ] Smoke-набор `python -m pytest -m smoke -q` проходит локально.
- [ ] При изменениях lifecycle проверены запуск, повторный shutdown,
      cancellation, timeout и отсутствие закрытия ресурсов при живых workers.

## 3. Ручная проверка

- [ ] Основные Telegram-сценарии проверены на целевом окружении.
- [ ] Проверены ошибки/недоступность внешних провайдеров и fallback-поведение.
- [ ] Проверены callback ownership, повторные нажатия, отмена и переходы между
      экранами, если они затронуты изменением.
- [ ] Обычные текстовые, audio, voice и photo handlers не регрессировали.

## 4. Сборка и lifecycle

- [ ] `core/bootstrap.py` создаёт `MusicService` через
      `services.music_service` compatibility entrypoint и передаёт его в
      `core.application.Application`; `core/application.py` сам runtime не
      создаёт, а управляет его lifecycle.
- [ ] `MusicService` создаёт ограниченные executors и SQLite cache при
      инициализации; startup отдельно запускает maintenance worker.
- [ ] Maintenance worker останавливается до закрытия music cache.
- [ ] Startup запускает только предусмотренные workers/maintenance tasks.
- [ ] Shutdown сначала закрывает admission Top-10 `PopularWorkerPool` и
      `MusicTaskQueue`, дожидается их worker-потоков, затем завершает search,
      candidate и discovery executors в этом порядке и только после этого
      закрывает общий music cache/provider clients.
- [ ] Если worker или executor не остановился, зависимые клиенты/cache не
      закрываются (защита от use-after-close).
- [ ] Не осталось фоновых задач, которые используют уже закрытые клиенты,
      executors или SQLite connections.

## 5. Публикация

- [ ] Проверен diff private относительно выбранного публичного baseline.
- [ ] Все env-параметры сверены с `config.py`, `core/timezone_config.py`, `control_manager.py`, `.env.example` и `docs/CONFIGURATION.md`; реальные секреты не включены в diff.
- [ ] Подтверждены совместимость конфигурации, миграций и публичных импортов.
- [ ] Сверены `requirements.txt` и `requirements-dev.txt`; отсутствуют случайные зависимости, локальные пути и секреты.
- [ ] Release notes отражают пользовательские и эксплуатационные изменения.
- [ ] Team Lead явно согласовал целевой commit и перенос в Public.
- [ ] Публичный репозиторий изменён только в рамках отдельно согласованного
      релиза.
