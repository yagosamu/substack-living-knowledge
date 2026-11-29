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

## Consequences

- A send failure leaves a `pending` job with the correct `total`. The retry replays the earlier steps
  from the journal, so it neither refetches the feed nor duplicates the job row.
- The job row does not claim ingestion progress: `done` stays derived from stored articles and is
  repaired on read (#12).
- One event-API call per registration keeps a large feed from costing one network call per article.
  Each announced article still gets its own independent ingest run (ADR 0003).
