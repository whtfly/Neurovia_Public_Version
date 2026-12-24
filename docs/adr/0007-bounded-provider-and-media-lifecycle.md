# ADR 0007: Bounded provider and background-worker lifecycle

- Status: Accepted
- Date: 2026-12-23

## Context

The previous runtime had an external Genius SDK dependency, a separate Top-10
worker-pool implementation, synchronous subscription checks in Telegram
handlers, and media work that could perform downloads/transcription on the
handler thread. Shutdown also coupled independent background workers to the
lifetime of the Telegram client and SQLite maintenance.

## Decision

1. **Genius transport**
   - Replace the `lyricsgenius` package with the owned
     `GeniusHttpClient` in `music/infrastructure/providers/`.
   - Send the Bearer token only to the Genius API host; public lyrics pages are
     fetched without authorization.
   - Bound redirects, response size, connect/read timeouts and the caller's
     remaining deadline. Check cooperative cancellation while consuming
     response chunks.
   - Classify rate limits, WAF challenges and HTTP failures through
     `GeniusProviderError`; close the per-search HTTP session through the
     client lifecycle.
   - Remove Shazam-based recognition. Voice messages use the existing Whisper
     transcription flow and then enter ordinary text processing.

2. **Popular artist searches**
   - Use a separate lane of the existing `MusicTaskQueue` rather than another
     worker-pool implementation.
   - Keep four workers, eight pending slots and at most one pending lookup per
     owner in that lane.
   - Keep per-scope prompt/result/generation state in one
     `PopularArtistStateStore` dictionary. Compatibility mapping views are
     projections, not independent state stores.
   - Do not hold the state lock during Telegram network I/O. Reject stale
     completions and failures by generation; cancel queued work and signal
     active work cooperatively.

3. **Media and subscription work**
   - Run voice/photo processing in a bounded executor with a four-task
     admission limit. Bound Telegram downloads by file size, network timeout
     and an overall deadline; validate audio with a bounded FFprobe call.
   - On shutdown, signal media cancellation and cancel queued work. A worker
     still blocked in download must not proceed to AI/DB work after the
     download returns.
   - Run mandatory-subscription checks in a bounded executor with at most four
     concurrent Telegram API calls. A caller waits at most three seconds;
     the Bot API call has a four-second timeout. A timed-out per-user flight
     remains the sole active flight until its worker completes, preventing
     duplicate checks and stale cache writes.

4. **Application shutdown**
   - Signal music, media, Top-10 and subscription workers before stopping the
     Telegram client.
   - Keep daily-report sends bounded by a four-second request timeout and make
     Retry-After waits interruptible; the report worker join is bounded.
   - Unbind quota-alert listeners before waiting for their separately
     supervised workers. Quota-alert completion is not a prerequisite for
     stopping the bot or running unrelated SQLite maintenance.
   - Use `skip_pending=True` only on the first polling attempt. Consume the
     flag before entering `infinity_polling` so reconnect attempts do not
     discard newly arrived updates.

## Consequences

- No new `services/`, `handlers/` or `storage/` compatibility shims are
  introduced for these changes.
- Provider and worker failures remain isolated; active Python threads are not
  forcibly terminated. Their external calls must have bounded timeouts and
  workers must check cancellation before starting dependent work.
- Regression coverage belongs beside the relevant subsystem:
  Genius HTTP, Top-10 state/queue, media lifecycle, subscription checks and
  application shutdown.
