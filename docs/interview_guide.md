# Interview guide: Freight Performance & Demand Analytics

Numbers below come from the seed-42 run in `docs/results/` and from local test runs. If you change the
seed or config, regenerate (`make demo`) and update this file from the new reports.

## 60-second overview

"I built a reproducible freight analytics pipeline end to end, on synthetic data I generated so every quality
issue was known in advance. A seeded simulator produces 50,000 shipments over two years across 20 lanes and 8
carriers, plus 67,000 tender attempts, and writes a raw extract with controlled errors: duplicates, missing
fields, bad timestamps, invalid costs and orphan records. The ETL lands raw rows in staging, validates them
for uniqueness, required fields, referential integrity, chronology and numeric ranges, quarantines failures
with reason codes, and upserts clean rows into constrained tables in one transaction. Reruns are idempotent.
SQL models build reporting marts with KPI eligibility flags, and five KPIs (volume, on-time rate, transit
time, distance-weighted cost per mile and per-attempt tender acceptance) feed a Streamlit dashboard. For
demand I forecast weekly bookings per lane and compared ridge regression with a seasonal-naive baseline using
chronological, leakage-checked validation. Ridge was about 10% better on MAE overall but lost on 6 of 20
lanes, and I report that. It runs on SQLite or PostgreSQL with identical results, and 37 tests cover the
KPIs, validation, rerun safety and temporal alignment."

## Architecture walkthrough (5 minutes, follow docs/architecture.md)

1. **Source contract.** Four CSVs with fixed columns, all read as strings (`etl.read_raw`, `dtype=str`).
   Nothing is type-guessed, so `"abc"` in a cost column is caught by validation instead of becoming NaN on read.
2. **Staging.** Raw strings land in `stg_*` with `run_id`, `source_file` and `source_row_number`, so every
   quarantined row can be traced to a file line.
3. **Validation** (`validation.py`). Exact duplicates are dropped first. Row rules collect *all* failing reason
   codes per row (vectorised masks). Key-level resolution then keeps the latest `updated_at` per shipment and
   quarantines same-timestamp conflicts. Tender attempts are checked against valid shipments, and a failure
   caused by a quarantined parent (`parent_shipment_rejected`) is labelled differently from a true orphan.
4. **Load.** One transaction: dimension upserts, shipment upserts with a `WHERE excluded.updated_at >
   current.updated_at` guard, tender upserts, quarantine rows, DQ summary, watermark. The run log is written in
   separate transactions so failures are recorded.
5. **Marts.** Six SQL files (`sql/models/`). `rpt_shipments` computes eligibility flags once. Weekly marts
   store numerators and denominators. `rpt_weekly_demand` is a complete lane x week grid with explicit zeros.
6. **Serving.** `kpis.py` applies each KPI's date basis and sums components. The dashboard, generated reports
   and DAX all follow the same definitions.
7. **Forecasting.** Grid, then shifted features, then rolling-origin CV for alpha, then a frozen model evaluated
   sequentially on the final 12 weeks against a seasonal-naive baseline.
8. **Verification.** Hand-calculated fixture tests, idempotency and rollback tests, leakage perturbation
   tests, an end-to-end smoke run (SQLite in CI and a PostgreSQL service job), and a manifest reconciliation
   showing every injected error was caught.

## Twenty technical questions and answers

**1. How do you make ingestion idempotent?**
Clean tables use natural primary keys and `INSERT ... ON CONFLICT DO UPDATE` (`db.upsert`). Shipments only
update when the incoming `updated_at` is strictly newer. Rerunning the 50k extract reported `inserted = 0,
updated = 0` for every table, and `test_rerun_same_input_is_idempotent` asserts it.

**2. Why not just drop and reload the clean tables each run?**
That works for a full snapshot, but it breaks incremental loads and loses rows that exist only in earlier
extracts. It also creates a window where readers see empty tables. Upserts work for both full and
incremental extracts. Marts *are* rebuilt each run, inside a transaction, because they are cheap and derived.

**3. What happens if the job dies halfway?**
Validation and all clean-table writes share one transaction (`engine.begin()`), so a failure rolls everything
back. The run-log row is written separately and marked `FAILED` with the error.
`test_failure_rolls_back_the_whole_batch` injects an exception during tender validation and confirms no
shipments were persisted.

**4. How do you tell duplicates from legitimate updates?**
Three cases: identical rows on every source column are exact duplicates and get dropped and counted. Same key
with a newer `updated_at` is a newer version: keep it and count the older one as superseded. Same key, same
`updated_at`, different content is a conflict: quarantine all versions, because there is no safe winner.

**5. Why is an in-transit shipment with no delivery timestamp not rejected?**
It is incomplete, not invalid. Validation is status-aware: COMPLETED requires both actual timestamps,
IN_TRANSIT requires pickup and forbids delivery, BOOKED and CANCELLED forbid actuals. In-transit rows count
toward volume and stay out of the delivery-based KPIs until a later extract replaces them.

**6. Walk me through the on-time rate definition.**
Numerator: completed shipments with actual delivery <= promised delivery. Denominator: completed shipments with
both actual timestamps in order and a promise. Dated by delivery date. Missing data makes a row ineligible,
not late. Delivering exactly at the promise counts as on time, and fixture S3 tests that boundary. Full
dataset: 42,153 / 47,356 = 89.0%.

**7. Why is cost per mile weighted?**
Averaging per-shipment ratios over-weights short hauls, whose fixed costs inflate cost per mile. The KPI is
sum(cost) / sum(miles). On the synthetic data the unweighted mean would be $2.90 against the correct $2.59,
about 12% higher. The hand fixture gives 3.00 weighted vs 3.50 unweighted, and the test asserts the KPI
returns 3.00.

**8. How do you count tender acceptance when a shipment is tendered several times?**
Each attempt is its own row in `fct_tender_attempt` with a `UNIQUE(shipment_id, attempt_number)` constraint.
The rate is accepted / eligible attempts, where eligible means ACCEPTED, REJECTED or EXPIRED, and WITHDRAWN
is excluded because the carrier never got a real chance. In the fixture: 4/7 per attempt vs 4/6 per shipment.
Full data: 73.9%, with an average of 1.35 attempts per tendered shipment.

**9. A user filters the dashboard to cancelled shipments. What does the on-time card show?**
`n/a` with 0 eligible records. Filters narrow the population before the KPI function runs; they never change
eligibility. Volume shows 0 because cancelled shipments are excluded by definition. This is tested in
`test_filters_narrow_population_without_changing_definitions` and was checked in the dashboard with
Streamlit's AppTest.

**10. How did you keep SQL portable between SQLite and PostgreSQL?**
ANSI SQL plus three macros (`week_start`, `to_date`, `hours_between`) expanded per dialect in `db.render_sql`.
Flags are 0/1 integers instead of booleans. The upsert uses SQLAlchemy's dialect-specific `insert`, which
has the same `ON CONFLICT` semantics on both. PostgreSQL `NUMERIC` arrives as `Decimal` and is converted on
read. I ran the full pipeline on both: KPIs, mart aggregates and forecast metrics were identical.

**11. How does the incremental load work, and where does it break?**
It processes shipment rows with `updated_at` greater than the stored watermark, then advances the watermark
to the max accepted `updated_at`. It misses records that arrive late with an old timestamp, ties at the
boundary, and hard deletes. The demo shows a back-dated record being skipped and then recovered by a full
reload. The configurable lookback window re-reads a safety margin, which is safe because the upsert is
idempotent.

**12. What does the data-quality summary contain?**
Per run and table: received, exact_duplicates, superseded, rejected, accepted, inserted, updated, unchanged,
skipped_by_watermark, with the identity received = duplicates + superseded + rejected + accepted + skipped.
Full run: 50,500 shipment rows gave 500 duplicates, 600 rejected and 49,400 accepted.

**13. How do you know validation is not rejecting good data?**
The generator writes a manifest of every injected error, and it keeps errors separate from operational
variation: each corrupted row gets exactly one error, and duplicates are copied from clean rows. The
generated DQ report reconciles them: 600 shipment errors injected, 600 rows quarantined, all 500 duplicates
removed. The pipeline never reads the manifest. A unit test also confirms that a very late delivery is not
flagged.

**14. Define the forecast precisely.**
One week ahead: predict bookings per lane for Monday-Sunday week t at the end of week t-1, using only
observations through t-1 plus calendar facts about week t. The target includes bookings later cancelled,
because cancellation is not known when demand arrives.

**15. How did you prevent leakage?**
All lags and rolling windows are computed after a per-lane `shift(1)`. Calendar features are deterministic.
Scaling and encoding sit inside the sklearn Pipeline, so they are fitted on each training fold only. Tests
check exact lag values against a y = week-index series and confirm that perturbing week t's actual leaves
week t's features unchanged.

**16. Why complete the lane-week grid?**
Without zero rows, `shift(1)` on a sparse lane returns the previous week *that had data*, so "last week"
could be two months ago. The demand mart cross-joins lanes with weeks and fills 0, and the forecaster
re-checks this. LN10 has many real zero weeks.

**17. Explain your validation and test design.**
A 52-week warm-up for `lag_52`, 40 training weeks, and 12 held-out test weeks. Alpha is chosen with 4
expanding-window folds of 4 weeks inside training. The final model is fitted once and evaluated sequentially:
the observed demand of earlier test weeks enters later weeks' lag features, but the model is not refitted.

**18. What were the results, and did the model always win?**
Over 240 test forecasts: ridge MAE 5.82 vs 6.44 (9.6% lower), WAPE 23.9% vs 26.5%. Ridge lost on 6 of 20 lanes.
The worst case was LN10, which had 2 shipments in 12 weeks: last year's zeros were nearly perfect, while
pooled ridge predicts small positive counts. On synthetic data none of this shows real-world accuracy.

**19. Why WAPE instead of MAPE, and how do you handle zero demand?**
MAPE is undefined when actual demand is 0, and it explodes near zero. WAPE (sum of absolute errors / sum of
actuals) is volume-weighted and defined whenever total demand is positive. When a lane's total is 0, WAPE is
returned as None and displayed as `n/a`. `test_metrics_and_zero_denominator` covers this.

**20. How would you operate this on a schedule?**
Daily ingest, then marts, then report; weekly forecast on Monday, after the week closes, matching the
evaluated origin. Reruns are always safe. Database connections retry with exponential backoff, and failed
runs exit non-zero and are logged. Monitoring would query `etl_run_log` for freshness and failures and
`etl_dq_summary` for rejection-rate spikes. Details are in `docs/pipeline_operations.md`.

## Tradeoffs and current limitations

| Decision | Why | Cost |
|---|---|---|
| Validation in pandas | readable, testable, fast at about 120k rows | does not scale to hundreds of millions of rows; would move to SQL or Spark |
| Staging truncated each run | simple landing zone | no raw history in the DB (raw files are the history) |
| Read existing keys into memory for change counts | exact inserted / updated / unchanged reporting | O(table) memory; at scale, use `RETURNING` or a merge-stats query |
| Newer-`updated_at` wins | prevents stale replays from rolling records back | corrections that do not bump `updated_at` are ignored |
| Marts as tables, rebuilt fully | consistent, fast reads, simple | full rebuild cost grows with history; would become incremental models |
| One pooled ridge model | small data, shared seasonality | loses on idiosyncratic lanes (LN10, LN17) |
| Frozen model on the test period | clean evaluation | refit-per-origin not evaluated |
| SQLite fallback | zero-setup demo | single writer; concurrent dashboard + pipeline can lock |

Other limitations: synthetic data only. No real scheduler, alerting or secrets manager is deployed. No
prediction intervals. No `.pbix` file. The dashboard was checked with Streamlit's AppTest (renders with no
exceptions, filter behaviour), but not with browser screenshots.

## Transferring the architecture to sales/marketing reporting and lead analytics (investment manager)

| Freight concept | Sales / marketing analogue |
|---|---|
| Lanes, carriers (dimensions) | channels, regions, products / funds, sales coverage teams |
| Shipments with lifecycle status | leads / opportunities: NEW, QUALIFIED, MEETING, PROPOSAL, WON / LOST |
| Tender attempts (several per shipment) | touches per lead: emails, calls, events, with outcomes |
| Tender acceptance per attempt | response or conversion rate per touch, not per lead |
| On-time delivery vs promise | SLA compliance: lead follow-up within 24 h; RFP turnaround vs deadline |
| Cost per mile (weighted) | cost per acquired lead or per $ AUM raised: sum(spend) / sum(outcomes), never an average of campaign ratios |
| In-transit shipments | open opportunities: valid but excluded from win-rate denominators until closed |
| Quarantine + reasons | CRM hygiene: missing firm or contact, duplicate contacts across systems, invalid emails, orphaned activities |
| updated_at watermark | incremental CRM / marketing-automation extracts (Salesforce `SystemModstamp`), with the same late-update caveats |
| Weekly demand forecast | weekly inbound lead or subscription-flow forecast by channel, with a seasonal baseline |

Points worth raising in the interview: entity resolution (one institution appears as several CRM accounts)
matters more there than in freight; compliance constraints on marketing data (consent, retention) shape the
staging and quarantine design; attribution windows give each funnel KPI an explicit date basis (lead created
date vs close date), which is the same problem as booking date vs delivery date here.
