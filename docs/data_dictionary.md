# Data dictionary: raw, staging, clean and operational tables

All timestamps are naive UTC. Reporting marts are documented separately in
[reporting_data_dictionary.md](reporting_data_dictionary.md). Table definitions live in `src/freight/schema.py`.

## Raw extract (`data/raw/<extract>/`)

CSV files with a header row. Every value is read as a string with no type guessing, and an empty cell means
missing. Timestamps use `YYYY-MM-DD HH:MM:SS`.

| File | Columns |
|---|---|
| `lanes.csv` | lane_id, origin_city, origin_state, destination_city, destination_state, distance_miles |
| `carriers.csv` | carrier_id, carrier_name, carrier_type |
| `shipments.csv` | shipment_id, lane_id, carrier_id, booked_at, promised_pickup_at, promised_delivery_at, actual_pickup_at, actual_delivery_at, status, cost_usd, weight_lbs, updated_at |
| `tender_attempts.csv` | tender_id, shipment_id, carrier_id, attempt_number, offered_at, status |
| `_verification/error_manifest.csv` | table_name, record_key, error_type, column, original_value, injected_value. **Verification only; never ingested or used as model input** |
| `_verification/generation_summary.json` | seed, dates, generated and raw row counts, injected error counts |

### Generator semantics (what "coherent" means here)

- **Demand:** exactly `n_shipments` bookings, allocated over lane-days in proportion to an intensity built from
  lane weight x lane seasonality profile (retail Q4 peak, construction summer peak, three produce profiles,
  steady) x weekday factor x holiday dips x lane trend x lognormal lane-week shocks. One lane (LN10) has a short
  produce season and real zero-demand weeks.
- **Tendering:** each lane has a routing guide (ordered carriers). Attempts continue until a carrier accepts,
  up to 5. Acceptance probability depends on the carrier and the lane, and drops in tight-capacity periods
  (Nov-Dec, produce peaks). 1% of shipments are withdrawn by the shipper during the first attempt.
- **Times:** promised pickup is 1-3 days after acceptance. Promised transit is distance / 500 mi per day plus
  6 h, rounded up to 12-hour blocks. Actual pickup = promise + carrier-specific delay. Actual transit depends on
  carrier speed, winter weather on northern lanes and occasional breakdowns. Delivery always follows pickup.
- **Snapshot:** the extract is taken at `end_date + snapshot_lag_days` (2026-01-01 00:00). Status is the state
  at that moment.
- **Cost:** distance x lane market rate x carrier multiplier x season x noise, with a $350 minimum, plus
  detention when pickup ran more than 2 h late.
- **Injected errors (raw only):** missing required fields, unparseable timestamps, delivery before pickup,
  invalid costs (negative, zero, non-numeric, above maximum), unknown lane, exact duplicate rows, orphan
  tender attempts and invalid tender statuses. Each corrupted row gets exactly one injected error, and
  duplicates are copied from uncorrupted rows. Late deliveries, long transits and rejected tenders are
  ordinary operational variation, not errors.

## Staging (`stg_*`)

One table per raw file, with every raw column as `TEXT`, plus:

| Column | Meaning |
|---|---|
| run_id (PK part) | ingestion run that staged the row |
| source_row_number (PK part) | line number in the source file (header = 1) |
| source_file | path of the raw file |

Staging is replaced on every run (it is a landing zone, not history). Rejected rows persist in `quarantine`.

## Clean tables

### dim_lane
| Column | Type | Notes |
|---|---|---|
| lane_id | VARCHAR(10) **PK** | e.g. `LN01` |
| origin_city, origin_state, destination_city, destination_state | VARCHAR | |
| distance_miles | FLOAT NOT NULL | > 0 (validated); approximate highway miles |

### dim_carrier
| Column | Type | Notes |
|---|---|---|
| carrier_id | VARCHAR(10) **PK** | `C01`..`C08` |
| carrier_name | VARCHAR | fictional, suffixed "(synthetic)" |
| carrier_type | VARCHAR | `asset` or `brokerage` |

### dim_week
| Column | Type | Notes |
|---|---|---|
| week_start | DATE **PK** | Monday |
| week_end | DATE | Sunday |
| iso_year, iso_week | INT | |
| in_booking_window | SMALLINT | 1 if any day lies in [start_date, end_date] |
| is_complete_week | SMALLINT | 1 if all 7 days lie in the booking window (the forecaster uses only these) |

### fct_shipment
| Column | Type | Rule |
|---|---|---|
| shipment_id | VARCHAR(20) **PK** | unique after key resolution |
| lane_id | **FK** dim_lane, NOT NULL | must exist |
| carrier_id | **FK** dim_carrier, NULL | required for IN_TRANSIT and COMPLETED; null when no carrier accepted |
| booked_at | TIMESTAMP NOT NULL | |
| promised_pickup_at | TIMESTAMP NOT NULL | >= booked_at |
| promised_delivery_at | TIMESTAMP NOT NULL | > promised_pickup_at |
| actual_pickup_at | TIMESTAMP NULL | required for IN_TRANSIT / COMPLETED; must be empty for BOOKED / CANCELLED; >= booked_at |
| actual_delivery_at | TIMESTAMP NULL | required for COMPLETED; must be empty otherwise; >= actual_pickup_at |
| status | VARCHAR NOT NULL | BOOKED, IN_TRANSIT, COMPLETED, CANCELLED |
| cost_usd | NUMERIC(12,2) NULL | required for IN_TRANSIT / COMPLETED (quoted cost); 0 < cost <= 25,000 |
| weight_lbs | FLOAT | 0 < weight <= 48,000 |
| updated_at | TIMESTAMP NOT NULL | source last-modified time; version and watermark column; >= booked_at |
| source_run_id, loaded_at | | lineage |

Indexes: (lane_id, booked_at), carrier_id, status, updated_at, actual_delivery_at.

### fct_tender_attempt
| Column | Type | Rule |
|---|---|---|
| tender_id | VARCHAR(24) **PK** | |
| shipment_id | **FK** fct_shipment | parent must be a valid shipment (this batch or already clean) |
| carrier_id | **FK** dim_carrier | |
| attempt_number | INT | >= 1; **UNIQUE (shipment_id, attempt_number)** |
| offered_at | TIMESTAMP | >= parent booked_at |
| status | VARCHAR | ACCEPTED, REJECTED, EXPIRED, WITHDRAWN |
| source_run_id, loaded_at | | lineage |

Index: (carrier_id, offered_at).

### Shipment status lifecycle

| Status | Picked up | Delivered | Carrier | Cost | KPI treatment |
|---|---|---|---|---|---|
| BOOKED | no | no | optional | quoted if carrier accepted | volume only |
| IN_TRANSIT | yes | no | yes | quoted | volume only; excluded from OTD/transit/CPM until delivered |
| COMPLETED | yes | yes | yes | yes | all KPIs |
| CANCELLED | no | no | optional (null if never accepted) | null | excluded from all shipment KPIs |

**Why IN_TRANSIT is valid, not rejected:** missing delivery data is expected for a shipment still on the
road. Treating it as an error would discard real volume. Treating it as late or as zero transit would bias
the KPIs. It is loaded as-is. When a later extract carries the delivered version with a newer `updated_at`,
the upsert replaces the row and the shipment enters the delivery-based KPIs on its delivery date.

## Quarantine

| Column | Meaning |
|---|---|
| quarantine_id | surrogate PK |
| run_id | ingestion run |
| table_name | lanes / carriers / shipments / tender_attempts |
| record_key | natural key from the raw row (may be blank if that was the defect) |
| source_row_number | line in the raw file |
| reasons | `;`-separated reason codes, e.g. `missing_required:lane_id;unknown_carrier_id` |
| raw_payload | JSON of the raw row |
| quarantined_at | timestamp |

Reason codes: `missing_required:<col>`, `invalid_timestamp:<col>`, `invalid_status`,
`invalid_cost:{not_numeric,non_positive,above_max}`, `invalid_weight:{not_numeric,out_of_range}`,
`chronology:{promised_pickup_before_booking,promised_delivery_not_after_pickup,pickup_before_booking,
delivery_before_pickup,updated_before_booking,offered_before_booking}`,
`status_conflict:{in_transit_has_delivery,not_picked_up_has_actuals}`, `unknown_lane_id`,
`unknown_carrier_id`, `unknown_shipment_id`, `parent_shipment_rejected`, `duplicate_shipment_attempt`,
`invalid_attempt_number`, `invalid_distance`, `duplicate_key`, `conflicting_duplicate_key`.

## Operational tables

| Table | Grain | Columns |
|---|---|---|
| etl_run_log | run_id | pipeline (`ingest_full` / `ingest_incremental`), source, started_at, finished_at, status (RUNNING / SUCCESS / FAILED), message |
| etl_dq_summary | run_id x table_name | received, exact_duplicates, superseded, rejected, accepted, inserted, updated, unchanged, skipped_by_watermark |
| etl_watermark | pipeline | watermark_value (max accepted `updated_at`), run_id, updated_at |
| fct_demand_forecast | lane x week x split | forecast_origin, actual, seasonal_naive, ridge, forecast_run_id (split = `cv` or `test`) |
| forecast_metrics | run x scope x model | n_forecasts, mae, rmse, wape (test period; scope = `overall` or a lane) |

DQ identity: `received = exact_duplicates + superseded + rejected + accepted + skipped_by_watermark`.
