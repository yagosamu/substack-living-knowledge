# 0008 — Record the job before the discovery fan-out

- **Status:** Accepted
- **Date:** 2026-11-29

## Context

`POST /publications` acknowledges a registration with the triggering event id and returns at once. Job
progress is polled by that id (#12), so a job row must exist for every accepted registration before
the caller can observe any progress.

Discovery ends by sending `kb/article.discovered` events. Event delivery and the Postgres write are
two systems without a shared transaction. If the send happened first, a crash before `record-job`
would leave a trace id with no job row, and a retry could announce the same articles twice while
still having nothing to poll. A failed send would give the operator no record of what was attempted.

## Decision

`add-publication` runs six durable steps in this order: `match-allowlist`, `fetch-feed`,
`upsert-publication`, `select-new`, `record-job`, `emit-discovered`. The job row is upserted by the
triggering event id **before** the batched send; the send is one call for the whole non-empty batch.

*Amended by #48 (backfill): the pipeline considers every feed entry, the job's kind is `backfill`
and its `total` is the number of articles announced, not considered. `emit-discovered` sends the
announcements in batches of `backfill_batch_size`, all inside the one step, so a completed step
replays from the journal and announces nothing twice.*

## Consequences

- A send failure leaves a `pending` job with the correct `total`. The retry replays the earlier steps
  from the journal, so it neither refetches the feed nor duplicates the job row.
- The job row does not claim ingestion progress: `done` stays derived from stored articles and is
  repaired on read (#12). Since #48 it counts only the publication's articles created at or after
  the job, so articles stored before the job never make it look complete.
- One event-API call per batch keeps a large feed from costing one network call per article, and
  from becoming one oversized request. A send failing after an earlier batch went out retries the
  whole step, so that earlier batch is announced again; ingestion's upserts absorb the duplicate.
  Each announced article still gets its own independent ingest run (ADR 0003).
