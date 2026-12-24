# Music subsystem architecture

The active music subsystem is organized under music/ across domain,
application, ports, infrastructure, presentation, and bootstrap. Legacy
MusicService, music policy, task queue, popular catalog, and Telegram handler
module aliases have been removed from `services/`, `handlers/`, and `storage/`.
Lyrics orchestration remains a documented transitional area.

## Target dependency direction

    presentation/telegram -> application -> domain
                                  |
                                  v
                                 ports <- infrastructure

- domain/: pure models, policies, and typed outcomes. Provider metadata is
  sanitized before crossing this boundary. No Telegram, SQLite, HTTP, yt-dlp,
  or application configuration imports.
- application/: user scenarios, orchestration, search-intent/refinement
  policies, candidate matching, and ranking. Depends on domain and ports,
  never on concrete adapters.
- ports/: protocols describing provider, persistence, cache, queue, and
  popular-artist catalog capabilities required by use cases.
- infrastructure/: YouTube, SoundCloud, Genius HTTP and LRCLIB transports, YouTube Music,
  SQLite cache, concurrency, task queue, and audio download adapters. Active
  Telegram registration and popular-artist UI live under presentation/telegram.
- presentation/telegram/: update routing, callback decoding, guards,
  keyboards, rendering, and delivery. No provider or SQL access. The active
  music and popular-artist handler implementations live here; handler
  registration imports these canonical modules directly. Download admission and execution are
  separate collaborators. Handlers depend on `ArtistPopularCatalog` and
  `PendingMusicState` ports; concrete adapters are supplied by the outer
  registration root. Three outer Telegram integration modules retain narrow,
  explicit imports for shared request context, common handler utilities,
  configuration, and runtime metrics; the architecture boundary test records
  these exact exceptions. Other presentation workflows must not import legacy
  `handlers`, `services`, `core`, or infrastructure packages. The Telegram
  runtime receives a `task_queue_factory` from the outer registration
  composition root; the concrete `MusicTaskQueue` is constructed there and
  injected into presentation. Popular-artist workers use the same factory
  boundary. Presentation therefore has no direct dependency on
  `music.infrastructure`; the narrow shared Telegram integration imports
  remain explicit exceptions covered by the architecture boundary test.
- bootstrap/: constructs adapters and use cases and owns their lifecycle. The
  active composition root is `music.bootstrap.runtime`; service facades,
  execution helpers and provider composition live under `music/bootstrap/`.
Compatibility is limited to the explicitly documented remaining transition.

## Runtime execution paths and ownership

The similarly named search components below are separate stages or entry paths,
not interchangeable implementations. Keep their contracts distinct until a
call-graph and regression-test review proves that a specific path is redundant.

### Explicit artist/title and ordinary audio search

1. Telegram registration is performed directly from
   `music.presentation.telegram.music_handlers` by `handlers/__init__.py`.
2. `MusicSearchEntryWorkflow` validates/admit the request and dispatches the
   session-bound audio workflow.
3. `MusicAudioSearchWorkflow` invokes the `MusicService` search facade.
4. `MusicServiceSearchFacade.search()` composes `MusicSearch`.
5. `MusicSearch` owns the primary YouTube/SoundCloud provider wave, raw-result
   cache policy, candidate preparation/ranking, deobfuscation recovery and
   the shared search deadline.

### Lyrics-led candidate search and direct fallback

1. The Telegram lyrics workflow resolves Genius/LRCLIB candidates and hands
   candidate discovery to the audio workflow.
2. `MusicServiceSearchFacade.search_candidates_with_fallback()` composes
   `CandidateSearch`, which owns the candidate-to-audio cascade and decides
   when the original lyric fragment should be searched directly.
3. `CandidateProviderSearch` performs provider discovery for lyric-derived
   candidates; its collector, recovery and finalizer split provider collection,
   retry and metadata/identity confirmation.
4. The direct-query branch now calls the same `MusicSearch` provider pipeline
   used by ordinary audio search. It passes `allow_unverified=True` for raw
   lyric fragments, retains provider degradation in a typed `SearchResult`,
   and marks direct hits uncertain until `CandidateIdentityMatcher` confirms
   them against an independently verified lyric candidate.

There is one primary YouTube/SoundCloud provider pipeline. Candidate search
retains distinct input and identity-evidence policies, but no longer owns a
second provider-discovery engine or legacy dictionary-to-domain candidate
adapter.

`music/application/search.py` contained an experimental `SearchCoordinator` that was not composed by the production runtime. A repository-wide `git grep` on the target branch found references only in that module and its two dedicated test files; no production Python imports or compatibility entry points were present. It was therefore not part of the production Telegram search path and has been removed. Its independent orchestration behavior must not be confused with the active `MusicSearch` or candidate-provider collectors. Before removal,
complete a repository-wide import/API compatibility scan and decide whether
its independent behavior is intentionally retained as a reusable application
capability.


### Shared text mechanics and distinct identity policies

- `domain/text_normalization.py` owns reusable low-level normalization,
  mixed-script deobfuscation and transliteration mechanics.
- `domain/identity_matching.py` owns recording-identity and version
  compatibility decisions, including version markers.
- `application/music_ranking.py` owns candidate scoring and requested-version
  ranking policy.
- `infrastructure/providers/artist_popular_catalog.py` owns provider-specific
  artist/catalog matching and alternative-version filtering.

These modules may share normalization primitives, but their policies are not
identical. A consolidation must preserve the separate recording-identity,
ranking and popular-catalog decisions and their regression coverage; replacing
them with one universal regex or one generic matcher is not equivalent.

### Telegram runtime composition and compatibility

The three `*_workflow_builder.py` modules are composition functions: they
construct workflows and inject the handler runtime's existing callbacks,
services and state owners. They do not independently implement the search,
lyrics or download business flows. `music_telemetry_callbacks.py` binds
runtime metric/logging dependencies into callbacks consumed by presentation
workflows. Removing these modules requires moving their composition/binding
responsibility to an existing composition root, not merely inlining or
dropping the calls.

`handlers.music_handlers` and `handlers.popular_handlers` forwarding modules
have been removed. `handlers/__init__.py` registers the canonical
`music.presentation.telegram` modules directly.

### Control Manager Telegram retry ownership

`control_manager.py` has two retry contexts: startup bot identity
initialization and the outer `infinity_polling` retry loop. The polling loop
installs `_TelegramPollingConnectionMonitor` to observe transport-level
polling failures, record connection-state transitions and suppress duplicate
TeleBot network-error logs, while the local retry state/helpers aggregate
retry failure and recovery logs for the startup and outer retry loops.
`core/privacy.py` provides sensitive-text sanitization; it is not a polling
lifecycle monitor. These responsibilities overlap at error reporting but are
not currently interchangeable. Do not remove the local retry helpers until
startup and polling retry behavior, log deduplication and secret redaction
have an explicit replacement and regression tests.

### Existing regression coverage for these paths

| Runtime responsibility | Existing tests |
|---|---|
| Primary YouTube/SoundCloud search, retry reserve, deobfuscation recovery and cache-facing execution | `tests/music/application/test_music_search_execution.py`, `test_music_search_retry.py`, `test_music_search_recovery.py`, `test_music_search_reporting.py`, `test_music_search_limits.py`, `test_music_search_submission.py` |
| Lyrics candidate discovery, provider collection, metadata finalization and direct fallback | `tests/music/application/test_candidate_search_fallback.py`, `test_candidate_search_limits.py`, `test_candidate_provider_search.py`, `test_candidate_provider_recovery.py`, `test_candidate_provider_result_collector.py`, `test_candidate_provider_track_processor.py`, `test_candidate_provider_aggregator.py` |
| Shared provider discovery, deadlines, cancellation, typed outcomes and direct fallback composition | `tests/music/application/test_music_search_execution.py`, `test_music_search_submission.py`, `test_music_search_recovery.py`, `tests/music/application/test_candidate_search_fallback.py`, `tests/music/services/test_music_search_composition.py` |
| Recording identity, normalization and version ranking | `tests/music/domain/test_identity_matching.py`, `test_music_ranking.py`, `test_normalization_and_censorship.py`, `tests/music/application/test_candidate_identity.py`, `test_track_identity_resolver.py` |
| Telegram workflow, session lifecycle and compatibility aliases | `tests/music/presentation/test_music_search_entry.py`, `test_music_audio_search.py`, `test_music_lyrics_candidates.py`, `test_music_handler_runtime.py`, `tests/music/handlers/test_music_worker_lifecycle.py`, `tests/music/test_legacy_module_aliases.py` |
| Control Manager retry/logging and secret redaction | `tests/services/test_control_manager.py`, `tests/security/test_privacy.py` |

This map records existing coverage, not a claim that the suite has just passed.
When a responsibility is moved, keep its existing regression tests and add a
focused test for the new composition boundary before deleting the old owner.

### Removal gate

Before deleting or merging any implementation module:

1. Trace its production callers, imports, injected callbacks and monkeypatch
   or introspection compatibility points in the target branch.
2. Record the current successful and degraded user-visible paths, including
   timeout, cancellation, provider failure, empty results and fallback.
3. Identify the tests that protect those paths; add/adjust regression tests
   before changing ownership.
4. Move the behavior and dependencies to the surviving owner, then update this
   architecture document, the developer map and the relevant deprecation
   entry in the same change.
5. Run the focused tests and `pytest tests/architecture tests/music`; run
   Ruff on changed Python files. Do not claim a removal is safe based only on
   duplicate names, similar helper bodies or absence of a direct import.

## Provider result contract

The new ProviderOutcome distinguishes:

| Status | Meaning |
|---|---|
| ok | Provider completed and returned one or more items |
| partial | Provider returned usable items while another source or stage degraded |
| empty | Provider completed successfully and found no items |
| rate_limited | Provider rejected/throttled the request |
| timeout | Provider did not complete within its deadline |
| error | Provider or adapter failed |
| cancelled | Operation was cancelled |

The `RawTrackCandidate` domain model validates provider-entry identity
before it is converted to the dictionary shape consumed by the current
`MusicSearch` ranking contract. Only allowlisted scalar metadata crosses the
provider boundary; arbitrary transport credentials and non-scalar values must
not be retained.

Only an explicit empty provider outcome may drive a not-found decision.
Timeouts, rate limits, and errors must be handled through retry/fallback
policy, not negative caching. A Future cancelled by executor shutdown is
reported as `cancelled`, not misclassified as an ordinary provider error.
The same cancellation mapping is required in the primary `MusicSearch`
provider collector and candidate-provider collectors when the shared task
supervisor rejects or cancels queued work during shutdown.

`MusicSearch` primary execution and candidate-provider recovery record actual
provider/Future completion times.
Results completing after their own provider-wave or retry deadline are rejected,
even if scheduler wake-up jitter makes the Future appear done before collection.
The primary `MusicSearch` wave has a separate cutoff from its retry reserve;
retry futures use the remaining shared deadline. Deadlines are created before
executor submission, so time spent waiting for an executor slot is charged to
the same budget.

Candidate aggregation and the direct/lyrics coordinator include recording
version in their identity key; a live/remix/acoustic candidate is not collapsed
into the original solely because duration metadata is absent. Only `ok`,
`empty`, and legacy-success provider outcomes are non-degraded; `partial`,
timeout, rate-limit, cancellation, and errors remain explicit failure reasons.
Collection follows submission order rather than set iteration, so equal-score
results remain deterministic.

Candidate-provider collection is CPU-only: the per-track validation loop never
performs yt-dlp/network metadata calls. Candidates with a matching title but
missing artist metadata remain provisional; after aggregation, the finalizer
resolves metadata concurrently for at most three highest-ranked flat candidates
within its short deadline, then repeats the identity verdict. Unresolved or
contradictory candidates are not selectable. An exact, distinctive title may
still confirm a candidate without artist metadata only when there is no
contradictory artist evidence. This prevents provider result count from
multiplying serial metadata requests and keeps the candidate deadline
meaningful. Rejected candidates are counted by reason and reported in
one operation-level summary; individual candidate drops and late provider
completions are not emitted as separate log records. Provider timeout details
are aggregated by source so a multi-candidate search does not flood the log.
Provider submission failures from the primary, extension, and deobfuscation
recovery waves share the same per-search degradation counters; a late-wave
admission failure cannot be omitted from the final provider outcome. The
candidate Future metadata contract includes its submission timestamp; the
collector and search coordinator must keep this tuple shape in sync.

Ordinary explicit artist/title search applies the same identity verdict after
metadata enrichment as the candidate-provider path. A candidate with missing
artist metadata is selectable only when the title is exact and distinctive;
generic exact titles without artist evidence remain provisional and are
rejected. Direct fallback results and typed candidate-result primary items
must explicitly carry `identity_status="confirmed"`; absent or uncertain
identity status is not treated as confirmation. Typed alternatives are limited
to explicit `alternative` and `uncertain` statuses.

Genius search may return usable candidates after an intermediate provider call
fails. Such a result is surfaced as `partial`, not full success, and is not
written to the full-success result cache. Provider cooldowns are classified as
rate limiting consistently in primary, candidate, and recovery paths.

Telegram terminal delivery is at-most-once: after a final message send is
attempted, a transport exception is treated as an ambiguous delivery result.
The workflow records the failure and cleans up progress state, but does not
send a contradictory second terminal message automatically.

## Implemented migration scope

The six planned implementation stages are reflected in the current package as
six completed areas:

1. **Domain and contracts:** typed track identity, audio candidates, provider
   outcomes, search results, deadlines, ports, and dependency-boundary tests.
2. **Provider infrastructure:** YouTube/SoundCloud discovery and download,
   metadata enrichment, bounded Genius HTTP/LRCLIB and YouTube Music adapters, with
   explicit timeout, cancellation, rate-limit, and partial-result semantics.
3. **Search orchestration:** bounded provider waves, candidate aggregation,
   identity verification, deterministic ranking, recovery, and direct-audio
   fallback under shared deadlines.
4. **Download and media lifecycle:** selected-candidate ownership, bounded
   download admission, FFmpeg cancellation, upload cleanup, and explicit
   terminal outcomes.
5. **Lyrics, recognition, and Telegram workflows:** lyrics candidate
   orchestration, session/UI ownership, callback routing, result publication,
   and isolated popular-artist workers.
6. **Cache, concurrency, and compatibility:** SQLite cache composition,
   single-flight coordination, worker/task supervision, shutdown ordering, and
   removed legacy module aliases.

This section records the implemented architecture, not a claim that every
legacy module has been deleted. `services/lyrics_service.py` remains a
transitional public facade, and legacy forwarding modules have been removed after their
caller and regression-test migration. Regression tests
and `tests/music/test_music_architecture_boundaries.py` protect the current
contracts. New changes must preserve these contracts and update this document
when architecture or runtime behavior changes.

The Telegram session/worker extraction has an additional prerequisite: document
and test resource ownership before introducing another coordinator. In the
current music runtime, `MusicRequestAdmission` calls RequestGuard with
`reserve_concurrency=False`; it accounts for request admission/budget but
does not reserve an active worker slot. `MusicTaskQueue` owns worker capacity
and pending-task limits. `guard_user_id` and `guard_owner` track cleanup/worker
ownership; `guard_reserved` is true only when a caller explicitly transfers a
real RequestGuard lease. Do not treat these metadata fields as proof of an
active concurrency reservation. Upload semaphore acquisition belongs to the
active operation and must be released by its cleanup path.

## Transitional legacy extraction

`music/bootstrap/lyrics_service.py` is the composition-root facade for
lyrics; the legacy `services.lyrics_service.py` entry point and
`services/lyrics/` package have been removed. Pure lyric matching is in
`music/domain/lyrics_matching.py`; the shared artist/title parser is in
`music/domain/identity.py`; query parsing, candidate lookup, record lookup,
Genius search orchestration, verification and result caching are in
`music/application/`; and Genius/LRCLIB transports and record retrieval are
in `music/infrastructure/providers/`. Provider outcomes and deadlines travel
through explicit call arguments/callbacks; provider-outcome and deadline
`threading.local` state has been removed. Genius uses the owned
`GeniusHttpClient`, not the `lyricsgenius` package. The client keeps the
Bearer token on API requests only, bounds redirects and response size, applies
the caller's remaining deadline, checks cancellation while reading response
chunks, and classifies rate-limit/WAF/HTTP failures. The process-wide LRCLIB
semaphore, rate lock, next-request timestamp and Retry-After cooldown remain
shared across service instances.

Telegram UI lifecycle, session ownership, and worker admission are
separated under `music/presentation/telegram/`: `MusicScreenManager` owns
temporary screen state and cleanup; `MusicSessionManager` owns session
identity, the shared registry/lock, TTL invalidation, replacement, and
session-scoped cancellation; `MusicWorkerManager` owns queue admission,
worker ownership callbacks, idempotent RequestGuard metadata cleanup, and
shutdown admission state. `MusicHandlerUIRuntime` composes screen state and lyrics
pagination state through `MusicScreenManager`, `LyricsUIState`, and
`MusicLyricsPagePresenter`, sharing the session lock. `register_music_handlers()`
remains the compatibility composition root and route-registration boundary.
Session cleanup and UI deletion are injected callbacks so the managers do not
depend on Telegram rendering APIs.

The current music admission path uses `reserve_concurrency=False`, so the
RequestGuard does not own active worker capacity. When a Telegram
`AdmissionContext` is available, `MusicSearchEntryWorkflow` records the
`music` category and the `music_search` sublimit through that context. An
AI-classified request reclassifies its existing admission into `music`; a
direct search-mode entry records `music` explicitly because the outer SQLite
gate only counted the incoming content category. The additional search check
does not replace the primary decision or acquire another concurrency slot.
Without an `AdmissionContext`, the legacy `MusicRequestAdmission` path remains
the compatibility fallback.

`MusicWorkerManager` retains the admission user ID as session metadata,
assigns `guard_owner` when a worker starts, and clears unowned metadata on
rejected/cancelled work. Any real RequestGuard lease explicitly transferred to
a session is released before the worker target starts; the queue does not
reacquire that general concurrency slot. `MusicTaskQueue` enforces active
worker and pending queue limits, and its capacity arguments must be positive
integers (booleans and fractional values are rejected).
Regression tests cover named and anonymous queue identities,
worker callbacks, rejected submissions, and shutdown rejection. These are
transitional compatibility components, not a replacement for the target
`music/application` and `music/infrastructure` provider/worker ports.

`MusicResultPresenter` owns session-aware publication of status messages and
audio candidate keyboards. It rechecks session ownership under the session UI
lock before publishing, tracks message IDs on the owning session, filters
unavailable providers, and records the search metric exactly once. Repeated
`track_status=True` updates edit the existing status message; if no status
exists, the previous result message is promoted into the status surface.
Final result pages use the same edit-in-place path, replacing the progress
message or current result keyboard without appending another message. Only a
definitive Telegram edit rejection permits delete-and-send fallback; an
ambiguous edit/delete failure is propagated without a second publication.
This keeps lyric progress, provider progress, and terminal cleanup from leaving
multiple stale messages in the chat. Empty terminal result pages therefore
replace obsolete candidate-selection keyboards while preserving clue-input
state. Telegram
handlers retain thin wrappers for compatibility; presentation behavior is
covered independently from provider orchestration.

`MusicAudioSearchWorkflow` owns the session-bound audio search branch: legacy
candidate API compatibility, direct-query fallback only for verified track
identity, cooperative cancellation, provider progress notification, no-result
state transitions, and explicit result publication. Progress is announced only
while its extension deadline remains open. Progress-message delivery is
best-effort and cannot abort provider discovery. Terminal and lyrics messages
are not followed by a generic retry after an ambiguous Telegram delivery
attempt. Lyrics presenter outcomes distinguish a handled terminal failure
message from cancellation; lyrics callbacks restore selection only when no
terminal message was published. Terminal Telegram messages are not replaced by
a second generic error when best-effort status cleanup or telemetry fails. Its
Telegram dependencies are injected callbacks; the handler retains only the
composition/wiring layer.

Regression tests for the session manager, result presenter, and audio search
workflow are kept in separate presentation tests. They exercise identity
isolation, cancellation/TTL cleanup, message ownership, explicit keyboard
publication, and propagation of the session cancellation event.

`MusicLyricsSearchWorkflow` now owns the Genius/LRCLIB candidate-to-audio
handoff: variant bypass, rejected-identity filtering, LRCLIB metadata fallback,
ambiguous-candidate selection, and fallback to direct audio search when lyric
verification yields no candidates. The session cancellation token and all
Telegram-facing operations are injected; handler code only composes workflows.

`MusicSearchEntryWorkflow` owns admission and dispatch for a new request:
query validation, transferred RequestGuard admission-decision handling, session creation,
explicit artist/title routing, artist-only routing, and lyric-led fallback.
The handler supplies the existing managers and callbacks; the workflow keeps
the admission-metadata/session ownership transition in one place. If the presenter
returns no status message because the session no longer owns the UI, the entry
workflow releases only an unowned session guard before returning; provider work
is never dispatched for that stale session. This cleanup is idempotent with
session replacement and cancellation.

`MusicDownloadWorkflow` owns the selected-result lifecycle from atomic
selection claim through RequestGuard admission, provider download, upload-slot
acquisition, Telegram delivery confirmation, session completion, and partial
file cleanup. It preserves the distinction between a confirmed upload, a
failed download, and an ambiguous Telegram delivery; ambiguous delivery must
not re-enable the same track for automatic retry. Session locks, provider
services, and presentation callbacks are injected so the handler remains the
composition layer.

`MusicCallbackRouter` owns callback decoding and authorization for restart,
reject, lyrics-candidate, song-candidate, lyrics-page, continue, and menu
actions. It validates session/message ownership before mutating state and
delegates the actual work through injected callbacks. The Telegram
registration layer keeps callback decorators and passes the router instance to
the registered functions.

`MusicRefinementWorkflow` owns follow-up message classification and state
transitions: ordinary chat passthrough, explicit rejection, artist hints,
version refinements, status questions, clue-window handling, and creation of a
replacement session. Its guard/session/search dependencies are injected so
conversation routing does not duplicate session ownership logic.

`MusicSessionFeedback` owns the shared rejected-track identity update and the
bounded `awaiting_clue` transition used by download rejection and refinement
callbacks.

`MusicExplicitLyricsWorkflow` owns the lyrics-only path: LRCLIB/Genius record
resolution, rejected-track filtering, ambiguity selection, delivery, outcome
logging, and worker rejection cleanup. It never starts audio discovery; this
keeps the explicit lyrics mode separate from the mixed lyrics-to-audio search.

`MusicLyricsPresenter` owns the final resolved-record boundary: usable-text
validation, pagination, scoped lyric cache writes, first-page selection for
continuation requests, track-context persistence, and completed-session state.
The message input handler now delegates to the same explicit lyrics workflow
instead of maintaining a second copy of candidate resolution logic.

The yt-dlp adapter is composed from focused discovery and metadata-resolution
mixins. Flat-candidate enrichment is limited to missing or low-confidence
artist identities; parsed, high-confidence, and exact-distinctive-title matches
bypass extra network lookups. The metadata batch deadline starts before submission, rejected
or malformed futures are ignored, and only on-time mapping results are applied.
YouTube statistics enrichment is best-effort; malformed nested API payloads and
cache failures do not replace usable search results, and its semaphore is always
released when rate limiting or HTTP enrichment fails. The Telegram download workflow keeps admission and session ownership in
`MusicDownloadWorkflow`; `MusicDownloadExecutionMixin` coordinates upload and cleanup;
`MusicDownloadProviderMixin` isolates the selected-candidate provider call and
partial-file handling, while `MusicDownloadOutcomeMixin` owns success
finalization and the distinction between failed and ambiguous delivery.

The result presenter treats a list emptied by session-scoped provider filtering as a
no-result outcome (including error telemetry), rather than publishing a success
message with an empty selection keyboard. Empty keyboards are omitted from the
Telegram request; when a provider was disabled, the restart action remains available.
If filtering removes every candidate without a provider restart action, the audio
workflow returns the session to its bounded clue-input phase.

The Telegram callback router delegates lyrics-page, lyrics-candidate, and
continuation actions to `MusicLyricsCallbackMixin`; song-candidate selection
and its guarded audio-search handoff live in `MusicSongCandidateCallbackMixin`.
The router retains session/menu routing and composes both focused callback
handlers without changing the registered callback API.

The popular-artist handler uses a separate lane of the shared
`MusicTaskQueue`; there is no `PopularWorkerPool`. `PopularArtistStateStore`
owns one scope-state dictionary with compatibility views, TTL pruning and
generation invalidation. The lane is configured for four workers and eight
pending slots and admits at most one pending lookup per owner. Request admission
and Telegram presentation remain in the registration workflow; provider work
is bounded and late results/failures are rejected by generation checks.
Prompt creation and result/terminal rendering perform Telegram network I/O
without holding the state lock. Shutdown discards queued tasks, signals active
sessions through cooperative cancellation and waits within the shared
application deadline. A queued lookup checks its generation before calling
the provider. The capacity warning is emitted once per queue-saturation
episode, not once per rejected submission.

The SQLite music cache keeps schema creation, connection policy, and shared
resource initialization in `SQLiteMusicCache`. Artist Top-10 records are
normalized on read: malformed cache containers, track entries, artist-credit
collections, non-string title/artist fields, and invalid duration fields are
discarded before they can reach the Telegram presenter. Reads also enforce the
caller's requested TTL against the original creation time, not only the stored
expiry timestamp. Search/LRU persistence,
track-and-lyrics metadata, artist Top-10 records, and pruning/lifecycle methods
are composed from separate cache mixins. The maintenance byte budget includes
search results, track metadata, artist Top-10 payloads, and Telegram file_id
records. A maintenance pass prunes expired/over-limit rows and removes oldest
rows in batches of up to 100, with a hard cap of 1000 batches. It stops early
when the estimated logical payload reaches the 90% target; if the cap is hit,
it logs the remaining size rather than looping indefinitely. After the write
transaction commits, `PRAGMA incremental_vacuum(256)` reclaims a bounded number
of free pages. The cache initializes SQLite with `auto_vacuum=INCREMENTAL`;
this is incremental reclamation, not a full `VACUUM` and not a guarantee that
the database file immediately shrinks to the logical payload target. The public cache class remains stable; the old `storage.sqlite_music_cache`
forwarding module has been removed in favour of the canonical `music/` import.
This is a bounded maintenance policy, not a schema migration.

## Known issues and roadmap

### Known issues

- A YouTube `Requested format is not available` / images-only response is
  handled separately from a bot-check: when the active player-client profile
  does not include Android, the downloader makes one bounded retry with the
  Android player client. The retry stays inside the download deadline and
  observes cancellation. This expected format fallback is logged as a retry,
  not as an ERROR; unrelated download failures remain visible.
- YouTube may reject a download with a sign-in or bot-check challenge. The
  application does not attempt CAPTCHA solving or use yt-dlp's `--cookies` /
  `--cookies-from-browser` options. It marks YouTube unavailable for the
  current search session, removes all YouTube choices from that session's
  results, and leaves other providers available for explicit user selection.
  Starting «Новый поиск» creates a fresh session and resets this provider
  availability state. A video-specific age restriction does not disable
  YouTube for the session.
- Provider-title parsing is heuristic. It supports `Artist - Title`, some
  hyphenated artist names, and common quote styles, but ambiguous titles may
  not yield an artist. In that case the internal candidate can keep
  `artist=None`; Telegram displays «Неизвестный исполнитель» rather than
  treating an uploader/channel label as the artist.
- Runtime logs have shown transient `ProxyError` / `SSLError` failures in
  Telegram callback or message delivery, SoundCloud read timeouts, and
  `lyrics_candidates` cascade timeouts. These are network/provider failures,
  not evidence that every search path failed: a completed direct-audio path
  may still return results. Inspect per-provider outcomes and `degraded_paths`
  when diagnosing a partial result.

### Roadmap

- Keep provider fallback bounded and session-scoped; do not automatically
  cycle through other YouTube buttons after a provider-wide bot-check.
- Add focused regression coverage when provider error wording, title parsing,
  or network recovery policy changes.
- Improve artist resolution only from explicit track metadata or a
  confidently parsed provider title; do not promote uploader/channel names
  without evidence.

