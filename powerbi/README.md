# Power BI connection guide

No `.pbix` file is included. Power BI Desktop was not available in the build environment, so no report
was created or verified. This folder contains the instructions and DAX measures needed to build one on the
same marts the Streamlit dashboard uses.

## Option A: PostgreSQL (recommended)

1. `make up && make demo-postgres`. This loads the marts into the Docker PostgreSQL on `localhost:5432`.
2. Power BI Desktop > **Get data** > **PostgreSQL database**.
   - Server: `localhost:5432`, Database: `freight`
   - Data connectivity mode: **Import** (the data is small; DirectQuery also works)
   - Credentials: **Database**, user `freight`, password from your local `.env` (`POSTGRES_PASSWORD`)
   - Power BI Desktop ships with the Npgsql provider. If prompted, install it and restart.
3. Select these tables: `rpt_shipments`, `rpt_tender_attempts`, `rpt_lane_weekly`, `rpt_carrier_performance`,
   `rpt_tender_acceptance`, `rpt_weekly_demand`, `fct_demand_forecast`, `forecast_metrics`, `dim_lane`,
   `dim_carrier`, `dim_week`, `etl_run_log`, `etl_dq_summary`.

## Option B: CSV exports (no database driver)

`python -m freight export-marts` writes every mart to `outputs/marts/*.csv`. Use **Get data > Text/CSV** and
set the `*_at`, `*_date` and `*_week` columns to Date/Time or Date in Power Query.

## Option C: SQLite

Possible through a third-party SQLite ODBC driver plus **Get data > ODBC**. This route was not tested. Prefer A or B.

## Model (star schema)

| Relationship | Cardinality | Notes |
|---|---|---|
| `dim_lane[lane_id]` -> `rpt_shipments[lane_id]` | 1:* | also to `rpt_tender_attempts`, `rpt_lane_weekly`, `rpt_weekly_demand`, `fct_demand_forecast` |
| `dim_carrier[carrier_id]` -> `rpt_shipments[carrier_id]` | 1:* | also to `rpt_tender_attempts`, `rpt_carrier_performance` |
| Date table `Calendar[Date]` -> `rpt_shipments[booked_date]` | 1:* | **active**: volume |
| `Calendar[Date]` -> `rpt_shipments[delivered_date]` | 1:* | **inactive**: activated with `USERELATIONSHIP` in delivery-based measures |
| `Calendar[Date]` -> `rpt_tender_attempts[offered_date]` | 1:* | active: tender acceptance |

Create the date table with `Calendar = CALENDAR(DATE(2024,1,1), DATE(2026,1,31))` and mark it as a date table.
The inactive delivery relationship keeps each KPI on its own date basis under a single date slicer, the
same rule the Streamlit dashboard follows.

## Measures

See [dax_measures.txt](dax_measures.txt). Ratios are always sum(numerator) / sum(denominator) using
`DIVIDE` (blank when the denominator is 0). Never average the weekly rate columns.

## Report pages (suggested)

1. **Overview:** five KPI cards with eligible-record counts, weekly volume, weekly on-time rate.
2. **Lanes & carriers:** bar charts per lane and carrier, with a field parameter to switch the KPI.
3. **Delays & cost:** delivery-delay histogram (bin `delivery_delay_hours`), cost vs distance scatter.
4. **Forecast:** `rpt_weekly_demand` actuals with `fct_demand_forecast` ridge and seasonal-naive lines, and
   the `split = "test"` weeks highlighted.
5. **Data quality:** latest `etl_dq_summary`, `etl_run_log` freshness.

Put a visible text box on every page: "Synthetic data generated for a portfolio project."
