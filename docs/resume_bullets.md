# Resume bullets

Every figure comes from a local, executed run (seed 42, `docs/results/`) or from the test suite. The data is
synthetic and the bullets say so. No business savings or production deployment is claimed.

- Built a reproducible Python/SQL ETL pipeline (pandas, SQLAlchemy, PostgreSQL with a SQLite fallback) that
  ingests 50,000 synthetic freight shipments and 68,000 tender records through staging, rule-based validation
  and quarantine into constrained tables using idempotent, transactional upserts. It caught all 1,907 injected
  errors and duplicates, and every quarantined shipment traced back to an injected error.
- Designed SQL reporting marts and five KPI definitions with explicit date bases and denominators (including
  distance-weighted cost per mile and per-attempt tender acceptance), served through a Streamlit/Plotly
  dashboard and verified by 37 pytest tests with hand-calculated fixtures, run in GitHub Actions CI against
  SQLite (Python 3.11 and 3.12) and a PostgreSQL service container.
- Forecast weekly lane-level shipment demand with leakage-checked features and rolling-origin validation.
  Ridge regression cut test MAE by 9.6% versus a seasonal-naive baseline (5.82 vs 6.44 over 240 one-week-ahead
  forecasts) while underperforming it on 6 of 20 lanes, which was documented in the results.

## Fact sources

| Claim | Source |
|---|---|
| 50,000 shipments; 68,082 raw tender rows | `data/raw/full/_verification/generation_summary.json`, `docs/results/data_quality_report.md` |
| 1,907 injected errors and duplicates caught (shipments: 600 row errors + 500 duplicates; tender attempts: 134 row errors + 673 duplicates) | DQ report manifest reconciliation |
| 37 tests; CI | `pytest` locally (36 portable + 1 PostgreSQL test run against Docker Postgres 16). GitHub Actions run 52351850873 (2026-12-28) passed all three jobs: SQLite on Python 3.11 and 3.12, and the PostgreSQL end-to-end smoke test |
| MAE 5.82 vs 6.44, 9.6%, 240 forecasts, 6 of 20 lanes | `docs/results/forecast_results.md` |
