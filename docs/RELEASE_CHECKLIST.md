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
- [ ] Срез music-файлов и legacy aliases проверен по текущему дереву и `DEPRECATIONS.md`.

## 2. Автоматические проверки

- [ ] GitHub Actions и обязательные проверки целевого commit проверены владельцем проекта.
- [ ] В чистом Python 3.11 venv установлены requirements-dev.txt; сохранён pip freeze для release candidate.
- [ ] python -m pip check, Ruff, mypy и compileall проверены в согласованном окружении.
- [ ] Локально запущены tests/music/test_music_behavior.py, tests/music/test_music_smoke.py и tests/music/test_music_architecture_boundaries.py. Компактный behavior suite заменяет около 2400 хрупких legacy-тестов и не зависит от приватных helper-ов или внутренних таймеров.
- [ ] Проверки охватывают санитарный шлюз, обычный чат/awaiting_clue, параллельный resolver и LRCLIB/Genius, nonsense, версии, лимит 900 секунд, direct URLs, canonical metadata и Telegram delivery.
- [ ] При изменениях lifecycle проверены запуск, повторный shutdown, cancellation, timeout и отсутствие закрытия ресурсов при живых workers.

AI-агент не запускает pytest. Владелец проекта выполняет локальный прогон и проверяет CI; чек-лист не подразумевает, что непроведённые команды прошли.

## 3. Ручная проверка

- [ ] Основные Telegram-сценарии проверены на целевом окружении.
- [ ] Проверены ошибки/недоступность внешних провайдеров и fallback-поведение.
- [ ] Проверены callback ownership, повторные нажатия, отмена и переходы между
      экранами, если они затронуты изменением.
- [ ] Обычные текстовые, audio, voice и photo handlers не регрессировали.

## 4. Сборка и lifecycle

- [ ] Composition root создаёт музыкальные зависимости через music/bootstrap и передаёт их в Telegram presentation.
- [ ] Music runtime использует существующие ограниченные workers, provider clients и SQLite cache без дублирующих lifecycle owners.
- [ ] Shutdown прекращает admission, сигнализирует cancellation и дожидается активных workers в пределах deadline до закрытия cache/provider clients.
- [ ] Если worker не остановился, зависимые клиенты/cache не закрываются (защита от use-after-close).

## 5. Публикация

- [ ] Проверен diff private относительно выбранного публичного baseline.
- [ ] Все env-параметры сверены с `config.py`, `core/timezone_config.py`, `control_manager.py`, `.env.example` и `docs/CONFIGURATION.md`; реальные секреты не включены в diff.
- [ ] Подтверждены совместимость конфигурации, миграций и публичных импортов.
- [ ] Сверены `requirements.txt` и `requirements-dev.txt`; отсутствуют случайные зависимости, локальные пути и секреты.
- [ ] Release notes отражают пользовательские и эксплуатационные изменения.
- [ ] Team Lead явно согласовал целевой commit и перенос в Public.
- [ ] Публичный репозиторий изменён только в рамках отдельно согласованного
      релиза.
