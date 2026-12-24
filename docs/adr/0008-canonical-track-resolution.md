# ADR 0008: Canonical Track Resolution and Audio Acquisition

- Status: Accepted
- Date: 2026-12-20

## Context

Music search currently combines lyric-provider candidate discovery, direct audio
search, provider metadata recovery, identity scoring, and audio-source ranking.
The direct-query branch is started even when lyric resolution already produced
multiple high-confidence candidates. This adds provider traffic and another
candidate set without necessarily adding useful identity evidence.

The next iteration needs a clearer boundary between identifying a composition
and finding an audio representation of that composition. Public/free catalog
APIs can supply metadata and search candidates, but their responses are not a
proof that a YouTube or SoundCloud result is the same recording. Search
availability, metadata identity, and recording/version identity are separate
facts.

## Decision

1. Introduce a canonical track identity model in `music/domain/`. It contains
   normalized artist/title identity and optional evidence such as ISRC,
   duration, album, explicitness, and provider identifiers.
2. Keep provider access behind ports in `music/ports/`; implement catalog and
   lyric adapters under `music/infrastructure/providers/`.
3. Use free catalog/lyric sources as the primary identity evidence where they
   support the query type. The read-only iTunes Search API adapter is wired
   through `TrackIdentityResolver` for explicit artist/title queries. It supplies
   structured song metadata, not lyric-fragment search or proof of a particular
   audio upload:
   - iTunes Search API for structured artist/title metadata lookup;
   - existing Genius and LRCLIB integrations for lyric-led candidate discovery
     and lyric records;
   - Gemini with search grounding only as a bounded fallback for ambiguous or
     heavily distorted input, never as the canonical source of truth.
4. Do not make Deezer a required dependency. Its public API availability and
   access policy are not stable enough for a mandatory resolution stage.
5. Keep identity resolution separate from audio acquisition. SoundCloud and
   YouTube are searched for the resolved composition; source preference is
   subordinate to identity and requested recording/version accuracy.
6. Retain a final identity/version boundary before an audio result becomes
   selectable. Remove duplicated or low-value intermediate checks only when
   stronger evidence replaces them; do not trust raw provider search order or
   a single API response as proof.
7. Use one bounded deadline for each resolution/acquisition stage. Catalog ports
   return the shared typed `ProviderOutcome`: empty results, timeouts, rate
   limits, malformed payloads, and transport failures remain distinguishable.
   A failed provider must never be converted into a successful empty response.
8. Keep two cache responsibilities separate:
   - identity cache: query/aliases to a confirmed canonical track, with
     confidence-aware TTL;
   - Telegram delivery cache: bot-scoped canonical track/version/quality to
     Telegram `file_id`.
   Existing cache contracts remain compatible until the new keys and migration
   behavior are covered by tests.
9. Do not add mandatory credentials for free catalog sources. Gemini remains
   optional and must have an explicit budget, timeout, and disabled behavior
   when credentials or quota are unavailable.

## Resolution flow

1. Normalize the user query and classify it as structured artist/title,
   artist-only, or lyric fragment.
2. Query only sources that support that query type. Run independent cheap
   sources concurrently within a shared deadline.
3. Normalize source responses into canonical track candidates and preserve
   evidence (source, identifiers, title/artist match, duration, version).
4. Confirm high-confidence identity from independent metadata where possible.
   Ask for a choice or use the bounded Gemini fallback when evidence remains
   ambiguous; never silently promote a low-confidence guess.
5. Search SoundCloud and YouTube for the canonical identity. Rank by identity,
   requested version, availability, and then source preference.
6. Revalidate the selected audio metadata and deliver through the existing
   Telegram flow. Reuse a cached Telegram `file_id` only for the same bot,
   canonical track, recording/version, and quality.

## Consequences

- A catalog hit is metadata evidence, not proof that an audio URL is the same
  recording.
- iTunes is not used as a lyric-fragment search engine. A catalogue miss or
  provider outage preserves existing lyric candidates. For an explicit
  artist/title query, an exact catalogue match enriches matching lyric
  candidates or seeds audio discovery when lyric candidates are absent or
  contradictory.
- Gemini is a query resolver/fallback, not a music catalog and not a substitute
  for deterministic metadata checks.
- Existing Genius/LRCLIB and audio provider contracts are migrated incrementally;
  the public `MusicService` compatibility facade and Telegram callback contract
  remain unchanged.
- No provider becomes mandatory for successful search when another independent
  source can complete the operation.

## Validation

Each implementation slice must add unit/regression tests for normalization,
provider payload handling, confidence thresholds, timeout/cancellation,
partial success, cache identity, and legacy facade compatibility. Run the
focused music tests and Ruff for changed files, followed by the broader suite
when the integration radius requires it. A change is not complete until the
current branch CI result is inspected and failures are distinguished from
runner/infrastructure failures.
