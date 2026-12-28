"""Explicit table definitions (SQLAlchemy Core) shared by SQLite and PostgreSQL.

Layers:
  stg_*            raw strings exactly as received, plus run_id / source file / source row number
  quarantine       rejected rows with human-readable reasons and the raw payload
  dim_*, fct_*     clean, typed, constrained tables (primary keys, foreign keys, indexes)
  etl_*            run log, data-quality summary, incremental watermarks
  fct_demand_forecast / forecast_metrics   forecasting outputs for the dashboard
Reporting marts (rpt_*) are built from SQL files in sql/models/ by marts.py.
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
)

metadata = MetaData()

SHIPMENT_STATUSES = ("BOOKED", "IN_TRANSIT", "COMPLETED", "CANCELLED")
TENDER_STATUSES = ("ACCEPTED", "REJECTED", "EXPIRED", "WITHDRAWN")
ELIGIBLE_TENDER_STATUSES = ("ACCEPTED", "REJECTED", "EXPIRED")

# Column order of the raw CSV extracts (the "source system" contract).
RAW_COLUMNS = {
    "lanes": ["lane_id", "origin_city", "origin_state", "destination_city", "destination_state", "distance_miles"],
    "carriers": ["carrier_id", "carrier_name", "carrier_type"],
    "shipments": [
        "shipment_id", "lane_id", "carrier_id", "booked_at", "promised_pickup_at", "promised_delivery_at",
        "actual_pickup_at", "actual_delivery_at", "status", "cost_usd", "weight_lbs", "updated_at",
    ],
    "tender_attempts": ["tender_id", "shipment_id", "carrier_id", "attempt_number", "offered_at", "status"],
}


def _staging_table(name: str, columns: list[str]) -> Table:
    return Table(
        f"stg_{name}",
        metadata,
        Column("run_id", String(40), primary_key=True),
        Column("source_row_number", Integer, primary_key=True),
        Column("source_file", Text, nullable=False),
        *[Column(c, Text) for c in columns],
    )


stg_tables = {name: _staging_table(name, cols) for name, cols in RAW_COLUMNS.items()}

dim_lane = Table(
    "dim_lane",
    metadata,
    Column("lane_id", String(10), primary_key=True),
    Column("origin_city", String(60), nullable=False),
    Column("origin_state", String(2), nullable=False),
    Column("destination_city", String(60), nullable=False),
    Column("destination_state", String(2), nullable=False),
    Column("distance_miles", Float, nullable=False),
)

dim_carrier = Table(
    "dim_carrier",
    metadata,
    Column("carrier_id", String(10), primary_key=True),
    Column("carrier_name", String(80), nullable=False),
    Column("carrier_type", String(20), nullable=False),
)

dim_week = Table(
    "dim_week",
    metadata,
    Column("week_start", Date, primary_key=True),  # Monday
    Column("week_end", Date, nullable=False),  # Sunday
    Column("iso_year", Integer, nullable=False),
    Column("iso_week", Integer, nullable=False),
    Column("in_booking_window", SmallInteger, nullable=False),  # any day inside [start_date, end_date]
    Column("is_complete_week", SmallInteger, nullable=False),  # all 7 days inside the booking window
)

fct_shipment = Table(
    "fct_shipment",
    metadata,
    Column("shipment_id", String(20), primary_key=True),
    Column("lane_id", String(10), ForeignKey("dim_lane.lane_id"), nullable=False),
    Column("carrier_id", String(10), ForeignKey("dim_carrier.carrier_id"), nullable=True),
    Column("booked_at", DateTime, nullable=False),
    Column("promised_pickup_at", DateTime, nullable=False),
    Column("promised_delivery_at", DateTime, nullable=False),
    Column("actual_pickup_at", DateTime, nullable=True),
    Column("actual_delivery_at", DateTime, nullable=True),
    Column("status", String(12), nullable=False),
    Column("cost_usd", Numeric(12, 2, asdecimal=False), nullable=True),
    Column("weight_lbs", Float, nullable=True),
    Column("updated_at", DateTime, nullable=False),
    Column("source_run_id", String(40), nullable=False),
    Column("loaded_at", DateTime, nullable=False),
    Index("ix_fct_shipment_lane_booked", "lane_id", "booked_at"),
    Index("ix_fct_shipment_carrier", "carrier_id"),
    Index("ix_fct_shipment_status", "status"),
    Index("ix_fct_shipment_updated", "updated_at"),
    Index("ix_fct_shipment_delivered", "actual_delivery_at"),
)

fct_tender_attempt = Table(
    "fct_tender_attempt",
    metadata,
    Column("tender_id", String(24), primary_key=True),
    Column("shipment_id", String(20), ForeignKey("fct_shipment.shipment_id"), nullable=False),
    Column("carrier_id", String(10), ForeignKey("dim_carrier.carrier_id"), nullable=False),
    Column("attempt_number", Integer, nullable=False),
    Column("offered_at", DateTime, nullable=False),
    Column("status", String(12), nullable=False),
    Column("source_run_id", String(40), nullable=False),
    Column("loaded_at", DateTime, nullable=False),
    UniqueConstraint("shipment_id", "attempt_number", name="uq_tender_shipment_attempt"),
    Index("ix_fct_tender_carrier_offered", "carrier_id", "offered_at"),
)

quarantine = Table(
    "quarantine",
    metadata,
    Column("quarantine_id", Integer, primary_key=True, autoincrement=True),
    Column("run_id", String(40), nullable=False),
    Column("table_name", String(40), nullable=False),
    Column("record_key", Text, nullable=True),
    Column("source_row_number", Integer, nullable=True),
    Column("reasons", Text, nullable=False),  # semicolon-separated reason codes
    Column("raw_payload", Text, nullable=False),  # JSON of the raw row
    Column("quarantined_at", DateTime, nullable=False),
    Index("ix_quarantine_run_table", "run_id", "table_name"),
)

etl_run_log = Table(
    "etl_run_log",
    metadata,
    Column("run_id", String(40), primary_key=True),
    Column("pipeline", String(40), nullable=False),
    Column("source", Text, nullable=True),
    Column("started_at", DateTime, nullable=False),
    Column("finished_at", DateTime, nullable=True),
    Column("status", String(12), nullable=False),  # RUNNING / SUCCESS / FAILED
    Column("message", Text, nullable=True),
)

etl_dq_summary = Table(
    "etl_dq_summary",
    metadata,
    Column("run_id", String(40), ForeignKey("etl_run_log.run_id"), primary_key=True),
    Column("table_name", String(40), primary_key=True),
    Column("received", Integer, nullable=False),
    Column("exact_duplicates", Integer, nullable=False),
    Column("superseded", Integer, nullable=False),
    Column("rejected", Integer, nullable=False),
    Column("accepted", Integer, nullable=False),
    Column("inserted", Integer, nullable=False),
    Column("updated", Integer, nullable=False),
    Column("unchanged", Integer, nullable=False),
    Column("skipped_by_watermark", Integer, nullable=False, default=0),
)

etl_watermark = Table(
    "etl_watermark",
    metadata,
    Column("pipeline", String(40), primary_key=True),
    Column("watermark_value", DateTime, nullable=False),
    Column("run_id", String(40), nullable=False),
    Column("updated_at", DateTime, nullable=False),
)

fct_demand_forecast = Table(
    "fct_demand_forecast",
    metadata,
    Column("lane_id", String(10), ForeignKey("dim_lane.lane_id"), primary_key=True),
    Column("week_start", Date, primary_key=True),
    Column("split", String(10), primary_key=True),  # 'cv' (rolling-origin validation) or 'test'
    Column("forecast_origin", Date, nullable=False),  # last fully observed week before the target week
    Column("actual", Float, nullable=False),
    Column("seasonal_naive", Float, nullable=True),
    Column("ridge", Float, nullable=True),
    Column("forecast_run_id", String(40), nullable=False),
)

forecast_metrics = Table(
    "forecast_metrics",
    metadata,
    Column("forecast_run_id", String(40), primary_key=True),
    Column("scope", String(20), primary_key=True),  # 'overall' or a lane_id
    Column("model", String(20), primary_key=True),
    Column("n_forecasts", Integer, nullable=False),
    Column("mae", Float, nullable=True),
    Column("rmse", Float, nullable=True),
    Column("wape", Float, nullable=True),
)

CLEAN_TABLES = [dim_lane, dim_carrier, dim_week, fct_shipment, fct_tender_attempt]
