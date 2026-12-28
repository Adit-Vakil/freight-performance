# Architecture

## End-to-end flow

```mermaid
flowchart LR
    subgraph Source["Synthetic source (generate.py)"]
        G[Seeded simulator<br/>lanes, carriers,<br/>shipments, tenders] --> R[(Raw CSV extract<br/>data/raw/full)]
        G --> M[/_verification/<br/>error_manifest.csv/]
    end

    subgraph ETL["Ingestion (etl.py + validation.py)"]
        R --> S[(stg_* tables<br/>raw strings + run_id<br/>+ source row no.)]
        S --> V{Validation<br/>dedup, required,<br/>types, chronology,<br/>ranges, FK}
        V -- rejected --> Q[(quarantine<br/>reasons + raw JSON)]
        V -- accepted --> C[(dim_lane, dim_carrier,<br/>dim_week, fct_shipment,<br/>fct_tender_attempt)]
        V --> L[(etl_run_log<br/>etl_dq_summary<br/>etl_watermark)]
    end

    subgraph Marts["SQL marts (sql/models/*.sql)"]
        C --> RS[rpt_shipments]
        C --> RT[rpt_tender_attempts]
        RS --> LW[rpt_lane_weekly]
        RS --> CP[rpt_carrier_performance]
        RT --> CP
        RT --> TA[rpt_tender_acceptance]
        RS --> WD[rpt_weekly_demand]
    end

    subgraph Consumers
        RS & RT --> K[kpis.py<br/>5 KPI definitions]
        K --> D[Streamlit dashboard]
        WD --> F[forecast.py<br/>seasonal naive vs ridge]
        F --> FT[(fct_demand_forecast<br/>forecast_metrics)]
        F --> FO[/outputs/forecast/<br/>CSV, JSON, PNG/]
        FT --> D
        L --> D
        Marts --> PBI[Power BI<br/>via PostgreSQL or CSV]
        C & Marts & FO --> REP[/docs/results/*.md<br/>generated reports/]
    end

    M -. verification only .-> REP
```

The manifest arrow is dotted on purpose. Only the report's reconciliation section and the tests read the
manifest. Validation, marts and forecasting never see it.

## Layers and responsibilities

| Layer | Tables / files | Responsibility |
|---|---|---|
| Raw | `data/raw/<extract>/*.csv` | Source-system contract: fixed columns, strings, may contain errors |
| Staging | `stg_lanes`, `stg_carriers`, `stg_shipments`, `stg_tender_attempts` | Land raw strings unchanged, tagged with `run_id`, `source_file` and `source_row_number`. Transient: holds the latest run only |
| Validation | `validation.py` | Row rules plus key-level resolution (exact duplicates, superseded versions, conflicting versions) |
| Quarantine | `quarantine` | Every rejected row with reason codes and the raw payload, per run |
| Clean | `dim_*`, `fct_*` | Typed, constrained, one row per natural key; written by idempotent upserts |
| Ops metadata | `etl_run_log`, `etl_dq_summary`, `etl_watermark` | Run status and timings, received / accepted / rejected / deduplicated counts, incremental watermark |
| Marts | `rpt_*` | Reporting tables rebuilt from SQL files. KPI eligibility flags live here |
| Serving | `kpis.py`, dashboard, Power BI, reports | Aggregate numerators and denominators. Never redefine eligibility |

## Transaction boundaries (one ingestion run)

```mermaid
sequenceDiagram
    participant CLI
    participant DB
    CLI->>DB: T1 insert etl_run_log (RUNNING)
    CLI->>DB: T2 replace stg_* with this run's raw rows
    CLI->>DB: T3 BEGIN
    Note over CLI,DB: validate dims, shipments, tenders<br/>upsert clean rows (ON CONFLICT)<br/>insert quarantine + etl_dq_summary<br/>advance watermark (incremental)
    CLI->>DB: T3 COMMIT (or ROLLBACK on any error)
    CLI->>DB: T4 update etl_run_log (SUCCESS / FAILED + message)
```

The run-log row lives in its own transactions, so a failed batch still leaves a `FAILED` record with the
error message even though T3 rolled back. `tests/test_ingestion.py::test_failure_rolls_back_the_whole_batch`
verifies this.

## Database portability

| Concern | SQLite | PostgreSQL | Where |
|---|---|---|---|
| Upsert | `INSERT ... ON CONFLICT DO UPDATE WHERE` | same syntax | `db.upsert` (dialect-specific `insert` construct) |
| FK enforcement | `PRAGMA foreign_keys=ON` per connection | native | `db.make_engine` |
| Week start (Monday) | `date(x, 'weekday 0', '-6 days')` | `date_trunc('week', x)::date` | `{{ week_start() }}` macro |
| Hours between | `julianday` difference x 24 | `EXTRACT(EPOCH ...) / 3600` | `{{ hours_between() }}` macro |
| Date part | `date(x)` | `CAST(x AS DATE)` | `{{ to_date() }}` macro |
| Booleans | 0/1 integers everywhere | 0/1 integers | mart SQL |
| NUMERIC to float | n/a | `Decimal` converted on read | `db.parse_dates` |

All other mart SQL is ANSI. CI runs the end-to-end smoke test against a PostgreSQL 16 service container.
