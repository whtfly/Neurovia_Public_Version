# ADR 0007: Music Application Policy Boundaries

- Status: Accepted
- Date: 2026-12-20

## Context

The music package already separates domain identity rules, provider adapters,
and Telegram presentation. However, search-intent classification, candidate
fallback decisions, and deterministic result ranking still lived in legacy
`services/*` modules. Presentation code also constructed the popular-artist
provider adapter directly, coupling Telegram handlers to one infrastructure
implementation.

## Decision

1. Move pure search-intent and candidate-fallback policies to
   `music/application/search_intent.py` and
   `music/application/music_search_policy.py`.
2. Move deterministic candidate ranking to
   `music/application/music_ranking.py`. These policies depend only on domain
   helpers and the Python standard library.
3. Preserve the legacy `services.music_search_utils` and
   `services.music_ranking` import paths as module aliases to the new
   application modules. This preserves shared module identity for existing
   imports and monkeypatch paths; do not create parallel wrappers or copies.
4. Keep pure text normalization in `music/domain/text_normalization.py`.
   Application and infrastructure modules import the domain implementation
   directly rather than depending on the legacy services facade.
5. Define `ArtistPopularCatalog` in `music/ports/`. The YouTube Music catalog
   adapter implements this protocol; Telegram presentation receives the
   capability from the outer handler-registration composition root and does
   not construct the provider itself.

## Consequences

Application policies no longer depend on legacy services, and presentation
uses a port for popular-artist lookup. Legacy import paths remain supported
until callers can be migrated independently. The Telegram runtime builder
continues to own Telegram-specific worker/session assembly; this is a
composition boundary, not a location for provider or search policy logic.

## Validation

Regression tests cover legacy module alias identity, lyrics UI state/presenter
wiring, and explicit popular-catalog injection. Static import review checks
that domain, ports, and application do not import legacy services, handlers,
presentation, or infrastructure. Pytest and Ruff remain to be run in the
developer's local environment.
