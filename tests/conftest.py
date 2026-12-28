"""Shared fixtures: a tiny hand-built raw extract whose KPI values are calculated by hand in test_kpis.py."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from freight.config import load_config
from freight.db import make_engine
from freight.schema import RAW_COLUMNS

# Hand fixture (all times UTC). Lanes: L1 = 100 mi, L2 = 400 mi.
LANES = [
    {"lane_id": "L1", "origin_city": "A", "origin_state": "AA", "destination_city": "B", "destination_state": "BB",
     "distance_miles": "100"},
    {"lane_id": "L2", "origin_city": "C", "origin_state": "CC", "destination_city": "D", "destination_state": "DD",
     "distance_miles": "400"},
]
CARRIERS = [
    {"carrier_id": "C1", "carrier_name": "One", "carrier_type": "asset"},
    {"carrier_id": "C2", "carrier_name": "Two", "carrier_type": "brokerage"},
]


def _s(sid, lane, carrier, booked, pp, pd_, ap, ad, status, cost, updated):
    return {"shipment_id": sid, "lane_id": lane, "carrier_id": carrier, "booked_at": booked,
            "promised_pickup_at": pp, "promised_delivery_at": pd_, "actual_pickup_at": ap,
            "actual_delivery_at": ad, "status": status, "cost_usd": cost, "weight_lbs": "20000",
            "updated_at": updated}


SHIPMENTS = [
    # on time (19:00 <= 20:00), transit 10 h, cost 300 on 100 mi
    _s("S1", "L1", "C1", "2024-01-01 08:00:00", "2024-01-02 08:00:00", "2024-01-02 20:00:00",
       "2024-01-02 09:00:00", "2024-01-02 19:00:00", "COMPLETED", "300", "2024-01-02 19:30:00"),
    # late (22:00 > 20:00), transit 10 h, cost 500 on 100 mi
    _s("S2", "L1", "C2", "2024-01-01 09:00:00", "2024-01-02 08:00:00", "2024-01-02 20:00:00",
       "2024-01-02 12:00:00", "2024-01-02 22:00:00", "COMPLETED", "500", "2024-01-02 22:30:00"),
    # delivered exactly at the promise -> on time; transit 24 h; cost 1000 on 400 mi
    _s("S3", "L2", "C1", "2024-01-02 08:00:00", "2024-01-03 08:00:00", "2024-01-04 08:00:00",
       "2024-01-03 08:00:00", "2024-01-04 08:00:00", "COMPLETED", "1000", "2024-01-04 09:00:00"),
    # in transit: counts for volume only
    _s("S4", "L2", "C2", "2024-01-03 08:00:00", "2024-01-04 08:00:00", "2024-01-05 08:00:00",
       "2024-01-04 10:00:00", "", "IN_TRANSIT", "900", "2024-01-04 10:30:00"),
    # cancelled (tender withdrawn): excluded everywhere
    _s("S5", "L1", "", "2024-01-03 09:00:00", "2024-01-04 08:00:00", "2024-01-04 20:00:00",
       "", "", "CANCELLED", "", "2024-01-03 12:00:00"),
    # booked, no carrier yet: counts for volume only
    _s("S6", "L1", "", "2024-01-04 09:00:00", "2024-01-06 08:00:00", "2024-01-06 20:00:00",
       "", "", "BOOKED", "", "2024-01-04 09:00:00"),
]


def _t(tid, sid, carrier, n, offered, status):
    return {"tender_id": tid, "shipment_id": sid, "carrier_id": carrier, "attempt_number": str(n),
            "offered_at": offered, "status": status}


TENDERS = [
    _t("T1", "S1", "C2", 1, "2024-01-01 09:00:00", "REJECTED"),
    _t("T2", "S1", "C1", 2, "2024-01-01 11:00:00", "ACCEPTED"),
    _t("T3", "S2", "C2", 1, "2024-01-01 10:00:00", "ACCEPTED"),
    _t("T4", "S3", "C2", 1, "2024-01-02 09:00:00", "EXPIRED"),
    _t("T5", "S3", "C1", 2, "2024-01-02 13:00:00", "ACCEPTED"),
    _t("T6", "S4", "C2", 1, "2024-01-03 09:00:00", "ACCEPTED"),
    _t("T7", "S5", "C1", 1, "2024-01-03 10:00:00", "WITHDRAWN"),
    _t("T8", "S6", "C2", 1, "2024-01-04 10:00:00", "REJECTED"),
]


def write_extract(folder: Path, shipments=None, tenders=None, lanes=None, carriers=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, rows in [("lanes", lanes or LANES), ("carriers", carriers or CARRIERS),
                       ("shipments", SHIPMENTS if shipments is None else shipments),
                       ("tender_attempts", TENDERS if tenders is None else tenders)]:
        with open(folder / f"{name}.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=RAW_COLUMNS[name])
            w.writeheader()
            w.writerows(rows)
    return folder


@pytest.fixture
def fixture_cfg(tmp_path):
    return load_config(overrides=[
        "start_date=2024-01-01", "end_date=2024-01-28", "snapshot_lag_days=1",
        f"database_url=sqlite:///{tmp_path / 'test.db'}", f"paths.raw_dir={tmp_path / 'raw'}",
        f"paths.output_dir={tmp_path / 'out'}", f"paths.log_dir={tmp_path / 'logs'}",
    ])


@pytest.fixture
def fixture_engine(fixture_cfg):
    return make_engine(fixture_cfg.database_url)


@pytest.fixture
def loaded(fixture_cfg, fixture_engine, tmp_path):
    """Fixture extract ingested and marts built; returns (cfg, engine, summary)."""
    from freight.etl import run_ingestion
    from freight.marts import build_marts

    raw = write_extract(tmp_path / "raw")
    summary = run_ingestion(fixture_engine, fixture_cfg, raw_dir=raw)
    build_marts(fixture_engine)
    return fixture_cfg, fixture_engine, summary
