# ADR 0007: Границы application policies музыкального пакета

- Статус: Superseded by ADR 0006 (2026-12-26)
- Область: music/application, music/domain, music/ports

## Исторический контекст

Ранее решение переносило search-intent, ranking и provider ports из legacy services в отдельные application modules и временно сохраняло aliases для старых import paths. Эти aliases и связанные с ними compatibility tests не являются целевой архитектурой.

## Действующее правило

Используется единый пакет music/ и его слои, описанные в ADR 0006 и MUSIC_ARCHITECTURE.md. Pure policies принадлежат domain или application по смыслу; provider capabilities объявляются в ports; adapters живут в infrastructure; Telegram presentation получает зависимости из bootstrap.

Не добавляй legacy module aliases, forwarding shims или копии функций для старых импортов. Переводи реальные production consumers на канонический API и удаляй внутреннюю совместимость, если она не является внешним контрактом.

## Примечание

Этот ADR сохранён для истории миграции. Его прежние требования к сохранению legacy services aliases и тестированию alias identity отменены.
