# Music subsystem release slice

Статус: подготовительный manifest для сравнения private-ветки с выбранным
public baseline. Это не команда переноса и не разрешение на публикацию.

Сверенные baseline:
- Historical private P2 source snapshot: `9e3d462c95d9d039c484b2c1f3743ee5f8ea782e`.
- Current private audit source baseline after the 2026-12-22 review: branch `music`, `e892347466a1487a4068cd490f60d95b9be85738` (the documentation-only manifest update itself follows this baseline).

The P2 source SHA above is a historical snapshot, not the current head of `music`.
- Public baseline: `whtfly/Neurovia_Public_Version:main`
- Public baseline SHA: `dccff21ea77d3a099b267503c8e019cf37940ebc`

Public baseline уже содержит частичный `music/` package, но не содержит
`services/music_service_runtime.py` и не использует текущую модульную
структуру private один-в-один. Это миграция поверх существующей реализации,
а не добавление music package с нуля.

## Canonical implementation

Переносить как единый функциональный пакет, не выборочно по отдельным
внутренним файлам:

- music/domain/
- music/ports/
- music/application/
- music/infrastructure/
- music/presentation/telegram/
- music/bootstrap/

Интеграционные точки, которые должны быть сверены с public baseline:

- core/bootstrap.py — создание MusicService и передача зависимостей;
- core/application.py — управление общим lifecycle и shutdown;
- handlers/music_handlers.py и handlers/popular_handlers.py — legacy Telegram facades;
- services/music_service.py и services/music_service_runtime.py — service/runtime entrypoints;
- services/music_ranking.py, services/music_search_utils.py, services/music_task_queue.py, services/artist_popular_service.py;
- storage/sqlite_music_cache.py.

Это manifest областей и интеграционных точек, а не разрешение заменять
одноимённые public-файлы без сравнения diff и их потребителей.

## 2026-12-22 private audit snapshot

The current private branch includes additional runtime hardening beyond the
historical P2 snapshot:

- Search/provider deadlines use completion timestamps so late futures are not
  accepted merely because they are complete when collected; empty provider
  outcomes remain distinct from provider failures.
- Candidate collection and fallback merging preserve recording versions,
  isolate malformed provider payloads, and keep result ordering deterministic.
- Flat metadata enrichment is bounded and best-effort; unnecessary lookups are
  skipped for parsed, high-confidence, and exact-distinctive-title candidates.
- Telegram status updates edit the existing status message where possible;
  fallback replacement deletes the old status first. Filtered empty results
  return the session to its bounded clue-input phase.
- Transferred RequestGuard leases are released before the music worker starts;
  the music task queue remains the owner of active worker capacity.
- Popular-artist cache payloads and track durations are validated before
  presentation; malformed cache entries fall back to provider retrieval.
  Non-string cached title/artist fields are rejected instead of stringified.
- Candidate rejection reasons, provider timeouts, and submission failures
  across primary, extension, and recovery waves are aggregated per search;
  individual rejected candidates and late Future completions do not produce
  separate log records. Top-10 informational logs omit raw artist queries/names;
  provider lookup details are consolidated and queue-capacity warnings are
  emitted once per saturation episode.
- Artist Top-10 cache reads reject non-string title/artist fields and enforce
  the requested TTL at its exact expiry boundary.
- Explicit artist/title audio search now requires a confirmed identity after
  metadata enrichment; exact generic titles without artist evidence are not
  promoted. Direct fallback results and typed candidate-result primary
  items without an explicit confirmed identity status are excluded; only
  explicit uncertain/alternative statuses are retained as typed alternatives.
- Genius partial provider outcomes remain visible as partial and are not stored
  in the full-success result cache. Provider cooldowns map to rate limiting in
  candidate collection and recovery as well as the primary search path.
- Lyrics delivery distinguishes a successfully handled terminal error from
  cancellation. Ambiguous Telegram delivery does not trigger a second generic
  message, including candidate callbacks; progress-message failures do not
  abort provider discovery.
- Candidate Future submission timestamps and collector metadata are kept in a
  consistent four-field contract; regression coverage exercises the collector.

The corresponding regression coverage is in the changed files under
`tests/music/application/`, `tests/music/domain/`,
`tests/music/infrastructure/`, and `tests/music/presentation/`.

### Validation status at this snapshot

GitHub Actions run `50968336820` for `e8923474` ended before runner
allocation: both Linux and Windows jobs report `runner_id=0` and zero executed
steps. Repeated runs in this audit window failed at the same pre-runner stage.
This is an infrastructure/runner failure, not a test result. Local pytest,
Ruff, compileall, and Telegram runtime checks were not executed by the assistant
in this session. Release gates remain unmet; do not treat this snapshot as
green CI or production verification.

## Current P2 engineering delta

Эти файлы относятся к проверкам и release governance; они не являются
самостоятельным runtime payload музыкальной подсистемы:

- tests/music/test_legacy_module_aliases.py
- tests/music/presentation/test_music_candidate_callbacks.py
- tests/music/test_music_architecture_boundaries.py
- tests/architecture/test_import_cycles.py
- .github/workflows/ci.yml
- docs/RELEASE_MUSIC_SLICE.md

Перед публичным переносом включать их только если соответствующие CI и
документационные изменения нужны в public baseline; решение принимается
по фактическому diff, а не по этому перечню автоматически.

## Public baseline shim decision

Проверен фактический public tree на `dccff21ea77d3a099b267503c8e019cf37940ebc`.
В нём существуют реальные legacy-модули `handlers/music_handlers.py`,
`handlers/popular_handlers.py`, `services/music_service.py`,
`services/music_ranking.py`, `services/music_task_queue.py` и
`storage/sqlite_music_cache.py`; `services/music_service_runtime.py`
отсутствует.

Для первого согласованного modular-music release решение такое:

| Alias | Решение для первого release | Следующий шаг |
|---|---|---|
| D-MUSIC-001…004 | Сохранить symbol exports в handler facade | Удалять только после перевода всех callers на canonical symbols |
| D-MUSIC-005 `handlers.music_handlers` | Заменить реализацию facade shim-ом, сохранить import path | Кандидат на удаление в следующем major/minor migration tag после проверки public imports |
| D-MUSIC-006 `handlers.popular_handlers` | То же | То же |
| D-MUSIC-007 `services.music_service` | Сохранить shim как основной public import path | Кандидат на удаление после миграции consumers; не удалять в первом modular release |
| D-MUSIC-008 `services.music_service_runtime` | Добавить в public как обязательный compatibility module | Не планировать удаление до отдельной миграции pickle/introspection contract |
| D-MUSIC-009 `services.music_ranking` | Сохранить shim | Кандидат на удаление после миграции imports и monkeypatch tests |
| D-MUSIC-010 `services.music_search_utils` | Сохранить shim | Кандидат на удаление после миграции imports и monkeypatch tests |
| D-MUSIC-011 `services.music_task_queue` | Сохранить shim | Кандидат на удаление после миграции imports и queue lifecycle tests |
| D-MUSIC-012 `storage.sqlite_music_cache` | Сохранить shim | Кандидат на удаление после миграции imports и cache compatibility tests |
| D-MUSIC-013 `services.artist_popular_service` | Сохранить shim | Кандидат на удаление после миграции imports and injection tests |

Почему shims остаются: public baseline сейчас предоставляет эти legacy module
paths как реальные модули, а private-код сохраняет их для imports, monkeypatch
compatibility и/или class identity. Их удаление одновременно с первой
архитектурной миграцией создаст ненужный breaking change. Для D-MUSIC-008
риск сильнее: private `MusicService.__module__` явно указывает на этот путь,
которого в public baseline пока нет.


## Composition root and lifecycle facts

- `main.py` делегирует создание приложения в `core.bootstrap.create_application()`.
- `core/bootstrap.py` создаёт `MusicService(task_supervisor=...)`, передаёт
  его в Telegram handler registration и затем в `core.application.Application`.
- `core/application.py` не создаёт music runtime; он управляет общим lifecycle.
- `music/bootstrap/runtime.py` содержит реализацию `MusicService`; SQLite
  cache создаётся в конструкторе, а не отдельным startup hook.
- `core/application.py` останавливает maintenance worker до shutdown music
  service. Затем cancellation/supervisor barriers должны завершиться до
  закрытия service.
- `MusicService.shutdown()` делегирует закрытие в media lifecycle facade:
  search executor -> candidate executor -> discovery provider executor ->
  SQLite cache.close().
- Если worker/shutdown barrier вернул failure, приложение не закрывает
  зависимые clients/cache, предотвращая use-after-close.

Уже существующие проверки покрывают порядок shutdown в
`tests/core/test_application_lifecycle.py`, executor shutdown в
`tests/music/services/test_music_service.py`, и кэш/maintenance в
`tests/music/storage/test_sqlite_music_cache.py`. Это source-level/test
coverage, не результат запуска приложения на production-like окружении.

## Legacy compatibility register

На private source зарегистрировано 13 deprecation records: девять module
paths и шесть symbol exports. Они все должны иметь точное соответствие в
`tests/music/test_legacy_module_aliases.py`; malformed rows, duplicates и
неизвестные записи должны валить тест.

| ID | Legacy path/symbol | Решение для первого public release |
|---|---|---|
| D-MUSIC-001 | `handlers.music_handlers.MusicSearchSession` | Сохранить export в handler facade |
| D-MUSIC-002 | `handlers.music_handlers.LyricsUIState` | Сохранить export в handler facade |
| D-MUSIC-003 | `handlers.music_handlers.split_lyrics_pages`, `format_lyrics_page` | Сохранить оба exports в handler facade |
| D-MUSIC-004 | `handlers.music_handlers._normalise_track_identity`, `_genius_lyrics_record_id` | Сохранить оба exports в handler facade |
| D-MUSIC-005 | `handlers.music_handlers` | Включить как shim; кандидат на удаление в следующем migration tag после проверки imports |
| D-MUSIC-006 | `handlers.popular_handlers` | Включить как shim; кандидат на удаление в следующем migration tag после проверки imports |
| D-MUSIC-007 | `services.music_service` | Включить как основной public shim; не удалять в первом modular release |
| D-MUSIC-008 | `services.music_service_runtime` | Добавить в public как обязательный protected shim для `MusicService.__module__`; не планировать удаление без отдельной pickle/introspection миграции |
| D-MUSIC-009 | `services.music_ranking` | Включить как shim; кандидат на удаление после перевода imports/monkeypatch callers |
| D-MUSIC-010 | `services.music_search_utils` | Включить как shim; кандидат на удаление после перевода imports/monkeypatch callers |
| D-MUSIC-011 | `services.music_task_queue` | Включить как shim; кандидат на удаление после перевода imports и queue tests |
| D-MUSIC-012 | `storage.sqlite_music_cache` | Включить как shim; кандидат на удаление после перевода imports и cache tests |
| D-MUSIC-013 | `services.artist_popular_service` | Включить как shim; кандидат на удаление после перевода imports и injection tests |

Public baseline уже содержит реальные модули для D-MUSIC-005…007 и
D-MUSIC-009…013. Это существующие public import paths, поэтому безопасное
решение для первого modular release — сохранить их как shims, а не удалить
одновременно с переносом. D-MUSIC-008 отсутствует в public baseline, но
обязателен для сохранения текущего class identity/pickle path.

Ни один shim не удалять в рамках текущего P2. "Кандидат на удаление" не
означает автоматическое удаление в следующем теге: сначала должны быть
мигрированы production imports, monkeypatch sites и соответствующие tests.

## Release exclusion rules

1. Не переносить временные compatibility files только потому, что они есть в private.
   Для каждого module path требуется подтверждённый потребитель в public baseline
   либо сознательно сохранённый публичный контракт.
2. Не удалять и не переименовывать public aliases до сравнения public imports,
   monkeypatch paths, pickle/introspection и тестов совместимости.
3. Не включать новые или незарегистрированные shims.
4. Не переносить локальные базы, WAL/SHM, кэши, логи, .env, медиа и временные файлы.
5. Каждый оставшийся shim должен иметь тест фактического alias identity и запись
   в docs/DEPRECATIONS.md. Запись в документации без проверки реализации не считается покрытием.

## Release gates

Перед переносом Team Lead фиксирует:
- точный public baseline SHA и private source SHA;
- список изменённых файлов из diff этих baseline-ов;
- подтверждённых public consumers для каждого сохраняемого alias;
- aliases, удалённые из private и безопасные для удаления из public;
- зелёные Linux/Windows CI, Ruff, полный pytest и smoke;
- ручную проверку Telegram сценариев и согласование релиза.

Пока public baseline и его потребители не исследованы, ни один alias из
таблицы не объявляется автоматически безопасным для удаления или переноса.
