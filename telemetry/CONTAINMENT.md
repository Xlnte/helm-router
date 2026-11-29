# Telemetry ingestion containment (THS-126)

`ingest.py` processes one bounded source chunk per invocation. The systemd timer
continues the backlog. Every event family and the byte checkpoint commit in one
transaction. PostgreSQL session advisory locking excludes a second cooperating
writer. Systemic database errors abort the chunk; only explicitly understood
input SQLSTATEs may be isolated and skipped.

Limits are 1,000 complete JSONL records, 4 MiB input, 1 MiB per record and 1,000
inserted model children. Partial final lines remain for the next invocation.
Cumulative model limits end the chunk before the next record; an individually
oversized record stops progress and requires investigation. Statement/lock
timeouts are transaction-local, not changes to global PostgreSQL configuration.

Before enabling this writer, apply the existing `sql/002_bench_runs.sql` in a
transaction using stop-on-error behavior. The writer preflights the deployed
columns/types, benchmark unique index/cascading foreign key, and writer table
and sequence permissions. A missing benchmark table is a deployment error.
Skipping that event family would lose its history when the common checkpoint
advances.

Logs report source start/end, records, bytes, accepted attempts, skipped rows and
elapsed time. Accepted attempts include benchmark parents suppressed by
`ON CONFLICT`; they are not necessarily physical inserted-row counts. Rejected
rows use bounded diagnostic samples. Inspect the source for complete payloads.

## Tests

`tests/test_ingest.py` covers parser/legacy behavior with fakes.
`tests/test_ingest_integration.py` uses an explicitly isolated PostgreSQL database
named `ths126_test` on port 55426 and recreates its `helm` schema. It is skipped
unless `THS126_TEST_DSN` is set. It builds the `helm` tables from the tracked `sql/` files
(002, 003_lounge, 005, 006, in order; HELM-428), so no separate schema dump is needed. Never target production. Run only one integration
suite against that isolated schema at a time.

## Recovery and limits

On a systemic failure, repair the cause and let the next invocation reread the
committed checkpoint. A lost commit acknowledgement is resolved the same way.
Do not reset the checkpoint or replay from a guessed local offset.

Truncation below the checkpoint and replacement detected during reading stop
progress. Cross-run replacement by a file already larger than the checkpoint
is not detected. Normal events have no source-event deduplication key. Full
rotation identity and durable rejected-record storage remain separate work.
Existing benchmark retention/child replacement can affect prior rows beyond the
new-input bounds. There is no guaranteed total invocation duration or automatic
unbounded catch-up loop.

If rolling back the writer, preserve committed data and the additive benchmark
tables. Do not resume the old writer's timer: its catch-all fallback retains the
known systemic-error amplification defect.
