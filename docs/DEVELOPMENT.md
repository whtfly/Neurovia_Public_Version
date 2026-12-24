# Руководство разработчика Neurovia

> Назначение: техническая карта проекта, инженерные контракты и порядок безопасного изменения кодовой базы.
> Ветка и remote выбираются владельцем репозитория; инструкции не закрепляют конкретный remote или имя ветки.
> Обязательные правила взаимодействия AI-разработчика находятся в [AGENTS.md](../AGENTS.md).

## 1. Технологический стек

- Python 3.11+
- pyTelegramBotAPI 4.37.1, синхронный TeleBot с пулом потоков
- SQLite через стандартный модуль Python
- Groq API (chat, image analysis and Whisper transcription), Genius HTTP API, LRCLIB, yt-dlp, ytmusicapi
- Pillow, psutil, requests, FFmpeg/FFprobe
- pytest и Ruff

Зависимости приложения находятся в `requirements.txt`, инструменты разработки — в `requirements-dev.txt`. `pyproject.toml` содержит настройки инструментов, но не дублирует зависимости приложения. Lock-файла в репозитории нет; `yt-dlp[default]` намеренно не закреплён по версии, чтобы установка получала актуальные исправления экстракторов.

## 2. Карта проекта

| Путь | Ответственность |
|---|---|
| `main.py` | Точка входа основного бота |
| `core/` | Сборка приложения, жизненный цикл, IPC, логирование, метрики и системные механизмы |
| `control_manager.py` | Отдельный Telegram-процесс управления основным ботом |
| `handlers/` | Telegram-команды, кнопки, маршрутизация и доставка ответов |
| `services/` | Остальные бизнес-сервисы и переходный `LyricsService`; музыкальные search/runtime-компоненты находятся в `music/` |
| `music/` | Новая модульная музыкальная подсистема: domain, application, ports, infrastructure и presentation |
| `storage/` | SQLite, репозитории, соединения и кэш |
| `security/` | Рейт-лимиты, модерация и защитные контуры |
| `presentation/` | Форматирование и безопасная доставка Telegram-сообщений |
| `prompts/` | Системные правила и роли ИИ |
| `tests/` | Регрессионные, модульные и интеграционные тесты |
| `docs/` | Пользовательская, эксплуатационная и архитектурная документация |

Это карта ответственности, а не исчерпывающий перечень модулей. Перед изменениями проверяй фактическую структуру и импорты. Legacy music forwarding modules удалены, а service facades перенесены в `music/bootstrap`; оставшиеся переходные границы перечислены в [MUSIC_ARCHITECTURE.md](MUSIC_ARCHITECTURE.md).

### Практическая карта импортов

- `main.py` и `core/` собирают приложение и его ресурсы; создание общих сервисов и клиентов должно происходить в существующем composition root.
- `handlers/` зависит от публичных контрактов `services/` и `presentation/`, но не реализует SQL и инфраструктурные адаптеры.
- `services/` использует `storage/` через его API; `storage/` не импортирует handlers или прикладные сервисы.
- `security/` предоставляет защитные механизмы верхним слоям и не должен зависеть от Telegram UI.
- В `music/` соблюдай отдельную схему зависимостей из раздела 3.1; не прокладывай импорты из нового пакета обратно через legacy `handlers/`, `services/` или `storage/`.
- Не создавай новый shim-файл в `services/` или `storage/` ради сохранения старого пути без подтверждённого потребителя/теста и записи в `docs/DEPRECATIONS.md`. Сам факт существования реэкспорта не делает его ошибкой: проверяй конкретный контракт и направление зависимости.


## 2.1. Текущая музыкальная архитектура

Активная музыкальная подсистема находится в `music/`. Это не параллельная
экспериментальная реализация: новые музыкальные изменения вносятся в этот
пакет. Legacy forwarding modules для MusicService, music policies, task queue,
popular catalog, Telegram music handlers и SQLite music cache удалены.

- `music/domain/` — модели, identity-политики и типизированные исходы
  провайдеров; не зависит от Telegram, SQLite и внешних API.
- `music/ports/` — контракты провайдеров, каталогов, кэша и состояния.
- `music/application/` — поиск, candidate cascade, ranking, recovery,
  session-bound use cases и orchestration; не импортирует конкретные адаптеры.
- `music/infrastructure/` — YouTube/SoundCloud/YouTube Music, SQLite cache,
  provider runtime, concurrency, task queue и audio download adapters.
- `music/presentation/telegram/` — маршрутизация callback, session/UI state,
  search/download workflows, result presentation и Top-10.
- `music/bootstrap/` — composition root, runtime, service facades, provider
  composition и lifecycle музыкальной подсистемы.

`music/` является действующей музыкальной реализацией, а не планом миграции.
Шесть этапов перестройки охватили domain/ports, provider infrastructure,
search orchestration, download lifecycle, lyrics/Telegram workflows, а также
cache/concurrency/compatibility. Состав модулей и точные ограничения каждого
слоя приведены в [MUSIC_ARCHITECTURE.md](MUSIC_ARCHITECTURE.md).

`MusicSearchEntryWorkflow` отвечает за admission и dispatch нового запроса;
`MusicAudioSearchWorkflow` — за session-bound audio search и терминальный
результат; `MusicDownloadWorkflow` — за выбор, admission, скачивание, upload
и cleanup. `MusicSessionManager`, `MusicScreenManager` и
`MusicWorkerManager` разделяют session identity, временные UI-экраны и
worker/RequestGuard lifecycle. Не дублируй эти обязанности в legacy handlers.

Top-10 использует один `PopularArtistStateStore` с generation-проверками
и отдельную lane на существующем `MusicTaskQueue`: четыре worker-потока и
восемь pending slots. Отдельный `PopularWorkerPool` не существует. Состояние
scope хранится одной записью; совместимые mapping views не создают параллельные
словари. Telegram I/O выполняется без удержания state lock. Worker проверяет
generation до обращения к каталогу и перед публикацией результата; отмена
сессии устанавливает cooperative cancel event и снимает queued задачи.
RequestGuard concurrency lease передаётся в фон только если он уже был
зарезервирован внешним admission-контекстом; Top-10 не занимает и не
освобождает чужой общий слот.

Voice/photo pipeline использует ограниченный executor и semaphore на четыре
задачи. Telegram handler выполняет только admission и submit; загрузка и
обработка медиа выполняются в worker. Telegram download ограничен размером,
сетевыми таймаутами и общим deadline; FFprobe имеет отдельный timeout.
Shutdown выставляет cancellation event и отменяет ожидающие задачи. Если
после deadline остаются только download workers, они не запускают AI/DB work
после возврата из загрузки, поэтому не блокируют SQLite maintenance; активная
AI-обработка по-прежнему удерживает зависимые ресурсы до завершения или
bounded shutdown timeout. Голосовые сообщения транскрибируются Whisper;
Shazam/audio-recognition pipeline отсутствует.

При shutdown приложение сначала сигнализирует music, media, Top-10 и
subscription workers, затем останавливает Telegram polling/client и отдельно
ожидает worker pools в пределах общего deadline. Проверки обязательной
подписки выполняются в ограниченном executor (не более четырёх запросов);
handler ждёт не более трёх секунд, а Bot API request ограничен четырьмя
секундами. Истёкший caller deadline не удаляет активный per-user flight:
повторный запрос не запускает дубликат, пока старый worker не завершился.

`DailyReportService.stop()` ограничен пятью секундами; Telegram send/document
имеют четырёхсекундный timeout, а ожидание Retry-After прерывается stop event.
Quota-alert delivery имеет отдельный supervisor с двухсекундным shutdown
budget. Listener unbind выполняется до ожидания worker; quota worker не
удерживает bot shutdown или SQLite maintenance, поскольку не владеет этими
ресурсами.

Polling передаёт `skip_pending=True` только первой попытке запуска.
Флаг потребляется до вызова `infinity_polling`, поэтому все reconnect attempts
используют `skip_pending=False`; ручное чтение/осушение backlog перед polling
не выполняется.

Lyrics orchestration находится в `music/bootstrap/lyrics_service.py` и
собирает application/infrastructure capabilities. `services/lyrics_service.py`
не является активным facade. Query parser и matching policies находятся в
`music/application/` и `music/domain/`; Genius transport — собственный
bounded HTTP client в `music/infrastructure/providers/genius_http_client.py`,
LRCLIB transport остаётся в infrastructure. Не возвращай зависимость
`lyricsgenius` и не создавай параллельный provider/cache state. Подробная
карта модулей описана в [MUSIC_ARCHITECTURE.md](MUSIC_ARCHITECTURE.md).

## 2.2. Безопасное удаление и объединение модулей

Файл не является лишним только потому, что у другого модуля похожее имя,
набор провайдеров или вспомогательная функция. До удаления или объединения
проследи полный production call graph целевой ветки: composition root,
внедрённые callback, module aliases, monkeypatch/introspection-контракты и
тесты. Зафиксируй текущий успешный сценарий и деградированные исходы
(пустой результат, ошибка провайдера, timeout, cancellation и fallback) в
профильном архитектурном документе.

Сначала перенеси поведение и владение зависимостями, затем добавь регрессионные
тесты. Старый модуль удаляй только после прохождения конкретного removal gate.
Если меняются границы, синхронно обновляй README, этот документ,
`docs/MUSIC_ARCHITECTURE.md` и `docs/DEPRECATIONS.md`. Не объявляй активную
реализацию deprecated, пока у неё нет реальной замены и проверяемого условия
удаления. Compatibility alias и активный implementation module — разные
категории.


## 3. Границы слоёв
1. `handlers/` принимает обновления, валидирует ввод, вызывает сервисы и отправляет ответы. Бизнес-логика, SQL и сетевой парсинг здесь не размещаются.
2. `services/` содержит бизнес-логику и интеграции. Прямой доступ к SQLite в обход `storage/` запрещён.
3. `storage/` владеет SQL, соединениями, миграциями, репозиториями и кэшем.
4. `core/` отвечает за инфраструктуру приложения и его жизненный цикл.
5. `security/` координирует допуск запросов, лимиты и модерацию.
6. `presentation/` отвечает за форматирование и безопасную доставку.

Расширяй существующие компоненты. Не создавай параллельные обработчики, сервисы, источники состояния или конфигурационные механизмы без обоснованной необходимости.

## 3.1. Контракт зависимостей модульных подсистем

Для новых модульных подсистем (в первую очередь `music/`) направление
зависимостей фиксируется следующим образом:

- `domain/` содержит модели, правила и чистые алгоритмы. Он не импортирует
  application, ports, infrastructure, presentation или legacy-пакеты
  `handlers/`, `services/`, `storage/`, `security/`, `core/`.
- `ports/` содержит контракты, необходимые application-сценариям. Он может
  зависеть от domain, но не от application и конкретных адаптеров.
- `application/` координирует use cases и зависит от domain и ports.
  Он не импортирует Telegram handlers, legacy services, storage или
  конкретные infrastructure-адаптеры.
- `infrastructure/` реализует ports и может зависеть от domain и внешних
  библиотек. Она не зависит от application, presentation или legacy UI.
- `presentation/` преобразует входные события и результаты use cases.
  Она не обращается напрямую к storage, provider adapters или legacy services.
- Composition root создаёт конкретные реализации и связывает их с use cases.
  Конкретные зависимости не должны собираться внутри domain/application.

Legacy music forwarding modules удалены после миграции callers и тестов.
Не добавляй новый alias; новая логика не должна импортировать legacy-фасад.

Эти правила проверяются AST-тестами в
`tests/music/test_music_architecture_boundaries.py`. Проверка охватывает
абсолютные и относительные импорты. Она не доказывает отсутствие динамических
зависимостей, поэтому при ревью дополнительно проверяются конструкторы,
передаваемые зависимости и вызовы через фасады.

## 4. Потоки и фоновые задачи


TeleBot работает в многопоточном режиме; размер пула задаётся `TELEGRAM_NUM_THREADS`. Музыкальные задачи используют отдельную ограниченную очередь.

При изменениях учитывай:

- конкурентную обработку сообщений одного и разных пользователей;
- привязку состояния к участнику в групповом чате;
- синхронизацию общих словарей и состояния сессий;
- ограничения worker- и pending-нагрузки;
- кооперативную отмену задач;
- освобождение request-guard слотов в любом пути завершения;
- завершение worker-потоков до закрытия используемых ими ресурсов.

Python-потоки нельзя безопасно принудительно остановить. Длительные задачи должны использовать предусмотренные механизмы отмены и таймауты. Ошибки телеметрии и очистки временного Telegram-статуса не должны менять уже отправленный пользователю терминальный результат или провоцировать противоречивое повторное сообщение.

`core/task_supervisor.py` владеет учётом `Future`-задач, которые создают `MusicService` и `AIService`. Он не заменяет executors и не меняет их worker limits, provider semaphores, rate limiters или `MusicTaskQueue`. При завершении приложения Supervisor атомарно закрывает admission для новых executor-задач, отменяет ожидающие `Future` и повторно собирает snapshot отслеживаемых задач, если новые уже запущенные `Future` были зарегистрированы во время ожидания. Все snapshot-ы используют один общий monotonic deadline. Если работа не завершилась, `Application` не закрывает сервисы и клиентов, которыми эти задачи могут пользоваться. Отмена `Future` не останавливает выполняющийся Python-поток.


## 5. SQLite и кэш

Основные базы:

- `storage/data/neurovia.sqlite3` — пользователи, история, квоты Groq, модерация и метрики;
- `storage/data/music_cache.sqlite3` — музыкальные метаданные и результаты поиска.

Обязательные правила:

- Используй общую фабрику соединений `storage/sqlite_connection.py`.
- Каждая операция владеет своим соединением; не разделяй connection между произвольными потоками.
- Учитывай WAL, busy timeout, блокировки и короткие транзакции.
- Не запускай полную очистку музыкального кэша в пользовательском запросе: `SQLiteMusicCache.maintenance()` удаляет истёкшие записи и ограничивает суммарный логический объём всех четырёх таблиц — поиска, track metadata, Top-10 и Telegram file_id — вне hot path. Цикл pruning ограничен 1000 пакетами удаления; один пакет удаляет до 100 старейших записей из очередной таблицы. Если после лимита целевой логический размер не достигнут, maintenance пишет предупреждение и завершает проход, не зацикливаясь. После commit выполняется ограниченный `PRAGMA incremental_vacuum(256)`; схема включает `auto_vacuum=INCREMENTAL`, поэтому освобождение свободных страниц происходит порциями, без полного `VACUUM`. Периодический запуск принадлежит общему lifecycle supervisor, а не отдельному daemon-потоку хранилища. `Application` запускает `PeriodicMaintenanceWorker` с интервалом 15 минут; worker останавливается до закрытия `MusicService`. Если callback не завершился в пределах shutdown timeout, зависимые ресурсы не закрываются.
- Не держи транзакцию во время сетевого запроса или длительной обработки.
- Для атомарной проверки с записью используй подходящий режим транзакции; резервирование квот требует атомарности.
- Не удаляй SQLite и WAL-файлы при работающих потребителях.
- Изменение схемы сопровождай миграционными и совместимостными тестами.

## 6. Внешние сервисы и квоты

Внешний источник может быть недоступен, вернуть пустой результат, ограничить частоту или изменить формат ответа. Сбой Genius HTTP API, LRCLIB, YouTube, SoundCloud, YouTube Music или Groq не должен без необходимости ронять хендлер или весь процесс.

При интеграции:

- Genius transport находится в `music/infrastructure/providers/genius_http_client.py`: не возвращай зависимость `lyricsgenius`. API Bearer token передаётся только на `api.genius.com`; публичные страницы текстов запрашиваются без авторизации. Клиент ограничивает размер ответа, redirects, общий deadline и проверяет cancellation между чанками. Ошибки HTTP, rate limit и WAF классифицируются через `GeniusProviderError`.
- задавай сетевые таймауты и ограничивай объём данных;
- проверяй и нормализуй ответы;
- изолируй ошибки отдельных источников;
- сохраняй fallback только там, где он не искажает результат;
- учитывай локальные квоты и rate-limit headers провайдера;
- не логируй секреты.

Квоты Groq резервируются и хранятся в SQLite. Не заменяй этот механизм локальными счётчиками или блокировкой одного Python-процесса.

## 7. Маршрутизация и безопасность

Порядок допуска апдейта принципиален:

1. Режим технического обслуживания.
2. Фильтрация Silent Chat.
3. Проверка обязательной подписки, если она включена.
4. Проверки модерации и ограничений запросов.
5. Функциональные Telegram-обработчики.

Silent Chat блокирует входящие сообщения и обычные callback, но не исходящие уведомления. Callback `nvadmin:` и `nvmod:` допускаются для служебных действий, однако каждый обработчик обязан повторно проверить полномочия. Maintenance имеет приоритет и блокирует эти исключения.

Подписка работает по принципу fail-closed: временная ошибка проверки не открывает доступ и не должна кэшироваться как подтверждённая подписка.

Для callback используй `safe_answer_callback_query` из `presentation/telegram_delivery.py`. Не вызывай `bot.answer_callback_query` напрямую.

### 7.1 Ограничения подписки и фонового статуса

- Проверки обязательной подписки объединяются для одного пользователя; число одновременных обращений к Telegram API ограничено четырьмя. Handler ждёт результат до трёх секунд, а вызов Telegram API имеет timeout четыре секунды. При timeout текущий worker остаётся единственным inflight для пользователя до завершения; force retry не создаёт дубликат.
- Повторные уведомления о необходимости подписки ограничены cooldown на пользователя и чат. Callback подтверждения также имеет per-user cooldown.
- Typing-индикатор — best-effort: одновременно допускается не более четырёх worker-потоков. При исчерпании ёмкости индикатор пропускается, основной запрос продолжается.
- Служебные строки moderation_user_events хранятся 90 дней, moderation_attempts — 24 часа. Очистка выполняется периодически по мере записи (не реже чем после 1000 записей или суток).
- История санкций (moderation_episodes, moderation_mutes, moderation_admin_actions) и пользовательские профили автоматически этой очисткой не удаляются.

## 8. Логирование и приватность

В developer log сохраняй DEBUG для собственных событий приложения, но не
пересылай потоковый DEBUG yt-dlp (каждая страница/элемент выдачи) и DEBUG
низкоуровневого HTTP-транспорта. Ожидаемые случаи отсутствия аудиоформатов
(SABR/only-images/requested-format-unavailable) должны отражаться итогом
адаптера, а не отдельными WARNING/ERROR на каждый кандидат. Отказы кандидатов
и таймауты провайдеров агрегируй один раз на поиск; не записывай отдельное
событие для каждого отброшенного кандидата или позднего Future.
Предупреждение о заполнении Top-10 очереди выводи один раз на эпизод
переполнения, а не для каждого отклонённого callback. Telegram progress updates
должны быть best-effort: ошибка обновления статуса не должна останавливать
поиск провайдеров. После неоднозначной попытки отправки terminal/lyrics
сообщения не запускай второй общий ответ автоматически. Не подавляй
неожиданные ошибки и полезные предупреждения провайдера.

Используй существующую настройку логирования и единый диагностический контекст: `trace`, `chat` и тег подсистемы, например `[MUSIC]`, `[AI]`, `[GROQ]`.

Не записывай в логи:

- Telegram-токены и API-ключи;
- query-параметры Telegram Bot API (`text`, `reply_markup` и аналогичные payload-поля);
- секреты IPC;
- полные пользовательские сообщения и ответы без необходимости;
- содержимое файлов и медиа;
- персональные данные, не нужные для диагностики.

Не подавляй исключения широким `except`, если после этого система остаётся в некорректном состоянии. Используй подходящий уровень логирования и сохраняй тип причины отказа.

## 9. Тестирование и качество

Создай окружение и установи зависимости:

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

Запуск:

```powershell
python -m pytest -q
ruff check .
```

Ruff Format применяй инкрементально: форматируй только новые или изменённые Python-файлы, не запускай массовую переформатировку старого дерева. Для затронутых файлов используй `ruff format --check path/to/file.py`; если форматирование требуется — `ruff format path/to/file.py`, затем повтори проверку. Форматтер пока не является глобальным CI gate.

Музыкальные тесты находятся в `tests/music/` и сгруппированы по слоям:
`application/`, `domain/`, `handlers/`, `infrastructure/`, `presentation/`,
`services/` и `storage/`. Набор покрывает исходы провайдеров, дедлайны,
частичный успех, legacy-адаптеры, Telegram-сценарии, кэш и границы импортов.

Для целевого набора:

```powershell
python -m pytest tests/music/handlers/test_music_request_guard.py -q
ruff check handlers/music_handlers.py services/music_service.py
```

Перед коммитом:

1. Запусти тесты затронутых сценариев.
2. Запусти полный набор тестов, если изменение затрагивает общий контур.
3. Проверь Ruff.
4. Проверь `git diff` и `git status`.
5. Убедись, что не добавлены `.env`, SQLite, WAL, логи, медиа и временные файлы.
6. Сверь документацию с изменённым поведением.

Для бага добавляй регрессионный тест, воспроизводящий исходную причину, а не только тестирующий новый helper. Не объявляй проверки успешными, если они фактически не запускались.

### 9.1 Регрессионное покрытие runtime consistency

Критические эксплуатационные контракты покрываются отдельными наборами тестов:

| Набор | Что защищает |
|---|---|
| `tests/test_maintenance_gates.py` | Приоритет maintenance gate, блокировку сообщений и callback, порядок admission-проверок и исключения служебных callback |
| `tests/test_subscription_service.py` | Кэширование статуса, single-flight на пользователя, ограничение параллелизма, backoff и обработку временной недоступности Telegram API |
| `tests/test_subscription_handlers.py` | Корректные пользовательские уведомления, callback подтверждения и восстановление сценария после ошибок проверки |
| `tests/test_common_handlers.py` | Ограничение фоновых typing workers, передачу request-guard reservation и корректную идентификацию отправителя |
| `tests/test_sqlite_moderation_store.py` | Конкурентную запись, retention операционных записей и сохранение истории санкций и административного аудита |

При изменении admission flow, подписки, фоновых worker-ов или retention запускай соответствующий набор вместе с полным тестовым suite. Проверяй не только успешный путь, но и повторные callback, одновременные запросы, таймауты провайдера и сохранность долговременных данных.

## 10. Рабочий процесс изменений

### Новая функциональность

До реализации зафиксируй:

- затрагиваемые модули и существующие механизмы, которые будут переиспользованы;
- последовательность работы и пользовательский сценарий Telegram;
- влияние на пользовательское состояние, кэш, БД, очередь и внешние интеграции;
- обработку ошибок и граничные случаи;
- регрессионные тесты.

Сначала согласуй план с Team Lead. Не задавай вопросы, ответы на которые уже следуют из требований или текущего кода.

### Исправление бага

1. Собери последовательность событий по логам, trace и коду.
2. Раздели подтверждённые факты и гипотезы.
3. Найди первопричину и минимальную точку корректного исправления.
4. Проверь смежные сценарии, конкурентность, кэш, таймауты и совместимость.
5. Добавь тест, который воспроизводит исходный дефект.
6. Согласуй решение до изменения кода.

### Аудит

Проверяй заявленную область по фактической реализации, вызовам и тестам. Каждую находку сопровождай доказательством, приоритетом, последствиями и рекомендуемым исправлением. Явно указывай непроверенные области; не называй частичный просмотр полным аудитом.

## 11. GitHub и ветка

- Перед операциями с Git проверь текущую ветку и remote; используй только ветку и remote, согласованные владельцем репозитория.
- Перед редактированием получи актуальное содержимое файла и проверь его текущую версию.
- Проверь связанные вызовы и тесты до изменения публичных интерфейсов.
- Отправляй согласованные изменения непосредственно в целевую ветку, если подключение GitHub предоставляет необходимые права.
- Не утверждай, что файл изменён или коммит создан, пока GitHub не подтвердил операцию.
- После изменений проверь diff/результат коммита и сообщи SHA, затронутые файлы и фактически выполненные проверки.

Не предполагай, что `origin` или имя ветки указывают на нужный приватный репозиторий. Перед обновлением явно проверь remote и целевую ветку.

## 12. Документация и конфигурация

- Изменился пользовательский сценарий — обнови [FEATURES.md](FEATURES.md).
- Изменилась переменная окружения — обнови [CONFIGURATION.md](CONFIGURATION.md) и `.env.example`.
- Изменились инженерные правила, слои или эксплуатационные контракты — обнови это руководство и при необходимости [AGENTS.md](../AGENTS.md).
- Существенное архитектурное решение фиксируй в [ADR](adr/README.md).
- Не дублируй одну и ту же подробную информацию в нескольких документах: каждый документ должен иметь одну основную ответственность.


## Музыкальный поиск: контракты фаз

- `RawTrackCandidate` описывает результат провайдера до скоринга. `uploader` — издатель/канал, а не автоматически исполнитель; `is_flat` отмечает облегчённые метаданные.
- Сырые результаты прямого аудиопоиска кэшируются отдельно от ранжированных результатов с префиксом `audio_raw:v3:combined`. При чтении скоринг выполняется заново.
- Не отбрасывай кандидатов по версии, популярности, длительности или отсутствующему исполнителю на уровне сбора. Такие признаки оцениваются после объединения источников.
- Прямой YouTube/SoundCloud поиск использует общий бюджет 22 секунды: до 18 секунд на primary wave, до 2 секунд grace и до 2 секунд recovery reserve. Candidate-provider stage имеет общий дедлайн 35 секунд и primary deadline 20 секунд; отдельный recovery/extension бюджет остаётся внутри общего deadline.
- Отмена Future не гарантирует остановку уже работающего сетевого вызова; поздние результаты не должны попадать в завершённую пользовательскую сессию.

- Сборщик provider results не выполняет сетевые запросы внутри цикла обработки каждого трека. Кандидаты с подходящим названием, но без исполнителя остаются provisional; после ранжирования финализатор параллельно уточняет метаданные максимум для трёх лучших flat-кандидатов за короткий дедлайн и повторяет identity verdict. Не подтверждённые или противоречивые варианты не попадают в Telegram; исключение — точное совпадение выразительного названия без противоречащих данных об исполнителе.
- Фаза B уточняет метаданные не более чем у трёх неоднозначных кандидатов; запросы ограничены коротким дедлайном и кооперативной отменой. Сырые данные для кэша не мутируются.

- Для прямого и lyric-led аудиопоиска нельзя отменять второй провайдер только потому, что первый уже набрал `max_results`; оба получают оставшееся общее окно до дедлайна.
- Кэш extractor yt-dlp для SoundCloud хранится отдельно в `storage/cache/yt-dlp`: он нужен, в частности, для повторного использования публичного `client_id` при временной недоступности главной страницы SoundCloud. Cookies и пользовательские credentials туда не передаются.


### Music candidate search (Stage 1)

Genius candidates may omit artist metadata and are still searched by title. Provider results pass through one identity verdict: confirmed, uncertain (metadata missing), or rejected (explicit contradiction). Generic source labels such as `YouTube`, `SoundCloud`, and `VK` are not artist evidence, including in the final short-title gate. A requested artist explicitly present in the full video title can confirm identity when provider artist metadata is absent. Mixed-script/leet text must be normalized before transliteration on both sides of title and artist comparisons. Uncertain candidates can be enriched; short titles remain withheld until artist identity is supported.

Candidate provider work is admitted through an instance-scoped six-slot semaphore. The first wave searches the three highest-ranked Genius candidates across YouTube and SoundCloud; later candidates and mixed-script recovery are submitted only when a slot is actually available. Duration is a soft ranking signal only when both values are finite positive numeric seconds; missing or invalid values are neutral.


### Provider outcome contract

`music/domain/results/provider_outcome.py` defines the active typed domain
contract: `ok`, `partial`, `empty`, `timeout`, `rate_limited`,
`error`, and `cancelled`. Only `empty` is a confirmed no-match result.
`MusicSearch` and candidate-provider collectors use this contract in their respective execution paths.

`services/provider_outcome.py` is a separate legacy contract
(`success`, `partial`, `not_found`, `timeout`, `rate_limited`,
`transient_error`, `cancelled`, `system_error`) still used by compatibility
paths in `MusicService` and `LyricsService`. These enums are not aliases:
keep their adapters explicit and do not silently mix statuses. Future
cancellation must remain `cancelled`, not become a generic provider error.


Telegram music session state is owned by `music/presentation/telegram/music_session_manager.py`; handler closures retain compatibility wrappers and UI callback wiring.

## 13. CI и быстрый smoke-набор

GitHub Actions запускает полный `python -m pytest -q`; в этот suite входят
архитектурные тесты `tests/architecture/test_architecture_boundaries.py` и
`tests/music/test_music_architecture_boundaries.py`, а также проверки legacy
экспортов `tests/music/test_deprecation_compatibility.py`. Их нельзя исключать
из полного CI. Ruff запускается по полному набору правил, заданному в
`pyproject.toml`.

Stage 6 расширяет AST-контракты для `domain`, `ports`, `application` и
`presentation` и проверяет идентичность legacy-экспортов D-MUSIC-001..004.
Фабрика `MusicTaskQueue` создаётся в `handlers/__init__.py` и передаётся
в `register_music_handlers()` через `task_queue_factory`; presentation не
импортирует инфраструктурную очередь напрямую.

Для короткой локальной обратной связи помечены тесты smoke-набора:

```powershell
python -m pytest -m smoke -q
```

Smoke включает типизированные исходы провайдеров, audio discovery, базовые
audio/download/session workflows, legacy module aliases и архитектурные
границы. Целевой ориентир — 15–30 секунд; фактическое время нужно измерить
локально. Если набор стабильно выходит за этот бюджет, сокращай его только
после анализа длительности тестов, не ослабляя assertions и не исключая
важные контракты. Полная регрессия остаётся обязательной перед интеграцией:

```powershell
python -m pytest -q
python -m ruff check .
```