# Pipeline operations guide

This project runs as a local batch job. This guide describes how it would be operated on a schedule. The
pieces marked **implemented** exist in the code. The rest are recommendations and were not deployed.

## Run order

```
generate (demo only) -> ingest -> build-marts -> forecast -> report
```

`python -m freight run-all` runs everything. In a real deployment `generate` is replaced by the arrival of a
source extract, and each step becomes its own task, so a failure can be retried without repeating
upstream work.

## Scheduling example

Daily at 06:15 UTC with cron (illustrative):

```cron
15 6 * * *  cd /opt/freight && DATABASE_URL=... .venv/bin/python -m freight ingest --raw-dir /landing/$(date -u +\%F) \
            && .venv/bin/python -m freight build-marts && .venv/bin/python -m freight report >> logs/cron.log 2>&1
0 7 * * 1   cd /opt/freight && DATABASE_URL=... .venv/bin/python -m freight forecast >> logs/cron.log 2>&1   # weekly, Monday
```

The weekly forecast runs Monday morning, after the previous Monday-Sunday week has closed. That is exactly
the forecast origin the model was evaluated at. In an orchestrator (Airflow, Dagster, Prefect) the same
steps become tasks `ingest -> build_marts -> [report, forecast]`, with a sensor that waits for the extract file.

## Idempotency and reruns (implemented)

- Clean tables are keyed by natural keys and written with `INSERT ... ON CONFLICT DO UPDATE`.
- A shipment is overwritten only when the incoming `updated_at` is **strictly newer**. Replaying an old
  extract therefore never rolls a record back (`test_late_update_applies_and_stale_replay_cannot_roll_back`).
- Rerunning the same extract gives `inserted = 0, updated = 0` for every table
  (`test_rerun_same_input_is_idempotent`; verified on the full 50k extract).
- Marts are dropped and rebuilt in one transaction, so readers never see a half-built mart (PostgreSQL;
  SQLite holds a database-level write lock instead).
- Each run appends its own quarantine rows and DQ summary under a new `run_id`. Clean data is not duplicated.

**Rerun rule:** after any failure, rerun the same command with the same input. Nothing needs manual cleanup.

## Retries (implemented in part)

- **Implemented:** `db.wait_for_db` retries the first connection with exponential backoff (5 attempts:
  1, 2, 4, 8 s), which covers a database container still starting up.
- **Implemented:** ingestion failures are atomic. The batch rolls back, `etl_run_log.status = FAILED` and the
  error message are recorded, and the CLI exits non-zero so the scheduler can see the failure.
- **Recommended:** retry the task 2-3 times with backoff only for transient errors (connection resets,
  lock timeouts). Do not auto-retry validation-heavy failures such as a missing column. Those need a person.

## Backfills

| Situation | Command |
|---|---|
| Reload one historical extract | `python -m freight ingest --raw-dir data/raw/<extract>` then `build-marts` |
| Rebuild everything from raw | `python -m freight reset-db` then `ingest` each extract in chronological order, then `build-marts` |
| Mart logic changed (SQL edit) | `python -m freight build-marts` (clean tables untouched) |
| Records missed by the incremental watermark | full (non-incremental) `ingest` of the affected extracts; safe because upserts are idempotent |

Load extracts **oldest first**. Loading them out of order is still safe for shipments, because the
`updated_at` guard keeps the newest version. It does make the run log harder to read.

## Incremental loads and their limits

`python -m freight ingest --incremental` processes only shipment rows with `updated_at > watermark`, where the
watermark is the max accepted `updated_at` from the previous incremental run (`etl_watermark`). Tender attempts
are filtered to tender ids not yet in the clean table. Run `python -m freight incremental-demo` to see it end
to end on a temporary database.

Limitations, each demonstrated by the demo and the tests:

1. **Late-arriving records with old timestamps are skipped.** If the source posts a record late but stamps it
   with its original business time (clock skew, replayed queue, backdated correction), `updated_at <= watermark`
   and the record is never picked up. Its tender attempts are then quarantined as `unknown_shipment_id`.
2. **Boundary ties.** A row whose `updated_at` equals the watermark but was not in the previous extract is
   skipped by the strict `>` comparison.
3. **Hard deletes are invisible.** A watermark only sees rows that still exist.
4. **Corrections that do not bump `updated_at`** are ignored, by design of the newer-wins rule.

Mitigations:
- `incremental.lookback_hours` (implemented, default 0) re-reads a safety window before the watermark. That
  is safe because re-processing an unchanged row is a no-op (`test_incremental_lookback_window_recovers_boundary_rows`).
- A periodic full reload (for example weekly) reconciles anything the watermark missed.
- Change data capture or a source-side monotonic sequence number instead of a business timestamp.
- A reconciliation check that compares source row counts per day with the clean table.

## Monitoring and freshness

What exists now:
- **Structured logs** (`logs/pipeline.jsonl`). One JSON object per event, with `ts`, `level`, `run_id`, `event`
  (`run_started`, `staging_loaded`, `watermark_filter`, `table_loaded`, `run_finished`, `run_failed`,
  `marts_built`, `forecast_done`) and row counts.
- **etl_run_log** for status, start and finish times, and failure messages.
- **etl_dq_summary** for received, accepted, rejected, deduplicated, inserted, updated and unchanged counts per table per run.
- **Dashboard "Data quality & freshness" tab**: last successful run and its age, source snapshot, latest
  record `updated_at`, failed-run count, DQ table and quarantine reasons.

Suggested alert rules (not implemented):

| Check | Threshold (example) |
|---|---|
| Freshness: hours since last SUCCESS run | > 26 h for a daily job |
| Freshness: max(`updated_at`) lag behind run time | > 48 h |
| Rejection rate per table | > 2% of received, or > 3x the trailing 7-run median |
| Volume anomaly | received rows outside +-40% of the trailing median for that weekday |
| Run failures | any FAILED run |
| Forecast drift | rolling 4-week WAPE > 1.5x the evaluated test WAPE |

Each of these is a SQL query against `etl_run_log` / `etl_dq_summary` / `forecast_metrics`, so a scheduler
can run it after the pipeline and page on failure.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `ERROR: FileNotFoundError: raw file missing` | wrong `--raw-dir` or the extract has not landed | check the path; run `generate` for the demo |
| `ValueError: ... missing columns` | source schema changed | update `schema.RAW_COLUMNS` + validation together; do not load partially |
| Dashboard: "Could not connect to the database" | Postgres down or wrong `DATABASE_URL` | `make up`; check `.env`; `docker compose ps` |
| Dashboard: "reporting tables are missing" | pipeline not run against this database | `make demo` or `make demo-postgres` |
| Rejection count jumps | upstream data issue or rule change | `SELECT reasons, COUNT(*) FROM quarantine WHERE run_id = '<id>' GROUP BY 1` and inspect `raw_payload` |
| Many `parent_shipment_rejected` tender rejects | shipments quarantined upstream (cascade) | fix the shipment issue; tenders load on the next run |
| `unknown_shipment_id` after an incremental run | watermark skipped a late-arriving shipment | full reload of that extract, or raise `incremental.lookback_hours` |
| Run stuck in RUNNING | process killed mid-run (no final update) | the batch transaction rolled back; rerun. Optionally mark it FAILED by hand |
| `database is locked` (SQLite) | dashboard and pipeline writing concurrently | use PostgreSQL for concurrent use, or rerun |

## Secrets

`.env` is git-ignored. `.env.example` contains local-only demo credentials. CI uses its own throwaway
service password. In production, credentials would come from the scheduler's secret store as `DATABASE_URL`,
never from files in the repo.
