"""Synthetic generator: exact counts, determinism, coherence, error manifest."""

import pandas as pd
import pytest

from freight.config import load_config
from freight.generate import generate_clean, write_raw_extract


@pytest.fixture(scope="module")
def cfg():
    return load_config("config/smoke.yaml")


@pytest.fixture(scope="module")
def world(cfg):
    return generate_clean(cfg)


def test_exact_count_and_determinism(cfg, world):
    assert len(world.shipments) == cfg.n_shipments
    assert world.shipments["shipment_id"].is_unique and world.tenders["tender_id"].is_unique
    again = generate_clean(cfg)
    pd.testing.assert_frame_equal(world.shipments, again.shipments)


def test_coherence(cfg, world):
    s = world.shipments
    assert len(world.lanes) == 20
    assert s["booked_at"].dt.date.between(cfg.start_date, cfg.end_date).all()
    done = s[s["status"] == "COMPLETED"]
    assert (done["actual_delivery_at"] >= done["actual_pickup_at"]).all()
    assert (s["promised_pickup_at"] >= s["booked_at"]).all()
    assert s.loc[s["status"] == "IN_TRANSIT", "actual_delivery_at"].isna().all()
    assert s.loc[s["status"].isin(["CANCELLED", "BOOKED"]), "actual_pickup_at"].isna().all()
    assert (s["updated_at"] <= pd.Timestamp(cfg.snapshot_at)).all()
    acc = world.tenders[world.tenders["status"] == "ACCEPTED"].set_index("shipment_id")["carrier_id"]
    with_carrier = s.dropna(subset=["carrier_id"]).set_index("shipment_id")["carrier_id"]
    assert (acc.reindex(with_carrier.index) == with_carrier).all()


def test_raw_extract_and_manifest(cfg, tmp_path):
    summary = write_raw_extract(cfg, tmp_path)
    man = pd.read_csv(tmp_path / "_verification" / "error_manifest.csv")
    raw = pd.read_csv(tmp_path / "shipments.csv", dtype=str, keep_default_na=False)
    dups = (man["table_name"].eq("shipments") & man["error_type"].eq("exact_duplicate")).sum()
    assert len(raw) == cfg.n_shipments + dups == summary["raw_shipment_rows"]
    row_errors = man[(man["table_name"] == "shipments") & (man["error_type"] != "exact_duplicate")]
    assert row_errors["record_key"].is_unique  # one injected error per corrupted row
    assert "error_manifest" not in " ".join(p.name for p in tmp_path.glob("*.csv"))
