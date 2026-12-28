"""Rerun safety, late updates, quarantine persistence, FK enforcement and transaction rollback."""

import pandas as pd
import pytest
from sqlalchemy import text

from conftest import SHIPMENTS, TENDERS, write_extract
from freight import etl
from freight.db import read_sql_df
from freight.etl import run_ingestion


def counts(engine):
    with engine.connect() as c:
        return {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one()
                for t in ("fct_shipment", "fct_tender_attempt", "dim_lane", "dim_carrier")}


def test_rerun_same_input_is_idempotent(fixture_cfg, fixture_engine, tmp_path):
    raw = write_extract(tmp_path / "raw")
    first = run_ingestion(fixture_engine, fixture_cfg, raw_dir=raw)
    before = counts(fixture_engine)
    second = run_ingestion(fixture_engine, fixture_cfg, raw_dir=raw)
    assert counts(fixture_engine) == before == {"fct_shipment": 6, "fct_tender_attempt": 8, "dim_lane": 2,
                                                "dim_carrier": 2}
    assert first["tables"]["shipments"]["inserted"] == 6
    for t in ("shipments", "tender_attempts", "lanes", "carriers"):
        assert second["tables"][t]["inserted"] == 0 and second["tables"][t]["updated"] == 0
    runs = read_sql_df(fixture_engine, "SELECT status FROM etl_run_log")
    assert runs["status"].tolist() == ["SUCCESS", "SUCCESS"]


def test_duplicate_rows_in_one_file_do_not_duplicate_records(fixture_cfg, fixture_engine, tmp_path):
    raw = write_extract(tmp_path / "raw", shipments=SHIPMENTS + SHIPMENTS[:2], tenders=TENDERS + TENDERS[:3])
    s = run_ingestion(fixture_engine, fixture_cfg, raw_dir=raw)
    assert s["tables"]["shipments"]["exact_duplicates"] == 2
    assert s["tables"]["tender_attempts"]["exact_duplicates"] == 3
    assert counts(fixture_engine)["fct_shipment"] == 6


def test_late_update_applies_and_stale_replay_cannot_roll_back(fixture_cfg, fixture_engine, tmp_path):
    run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "v1"))
    delivered = [dict(r) for r in SHIPMENTS]
    delivered[3] = {**delivered[3], "status": "COMPLETED", "actual_delivery_at": "2024-01-05 07:00:00",
                    "updated_at": "2024-01-05 07:30:00"}
    s2 = run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "v2", shipments=delivered))
    assert s2["tables"]["shipments"]["updated"] == 1 and s2["tables"]["shipments"]["inserted"] == 0
    status = lambda: read_sql_df(fixture_engine, "SELECT status FROM fct_shipment WHERE shipment_id='S4'")["status"][0]  # noqa: E731
    assert status() == "COMPLETED"
    s3 = run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "v1b"))  # old extract replayed
    assert s3["tables"]["shipments"]["updated"] == 0
    assert status() == "COMPLETED"


def test_rejected_rows_are_quarantined_with_reasons(fixture_cfg, fixture_engine, tmp_path):
    bad = SHIPMENTS + [{**SHIPMENTS[0], "shipment_id": "BAD1", "cost_usd": "-1"}]
    tenders = TENDERS + [{**TENDERS[0], "tender_id": "TB1", "shipment_id": "BAD1"}]
    s = run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "raw", shipments=bad,
                                                                        tenders=tenders))
    q = read_sql_df(fixture_engine, "SELECT table_name, record_key, reasons, source_row_number FROM quarantine")
    assert set(zip(q["record_key"], q["reasons"], strict=True)) == {
        ("BAD1", "invalid_cost:non_positive"), ("TB1", "parent_shipment_rejected")}
    assert q.loc[q["record_key"] == "BAD1", "source_row_number"].iloc[0] == 8  # header + 6 rows + 1
    assert s["tables"]["shipments"]["rejected"] == 1
    dq = read_sql_df(fixture_engine, "SELECT * FROM etl_dq_summary")
    assert set(dq["table_name"]) == {"lanes", "carriers", "shipments", "tender_attempts"}


def test_failure_rolls_back_the_whole_batch(fixture_cfg, fixture_engine, tmp_path, monkeypatch):
    raw = write_extract(tmp_path / "raw")

    def boom(*a, **k):
        raise RuntimeError("simulated failure during tender validation")

    monkeypatch.setattr(etl, "validate_tenders", boom)
    with pytest.raises(RuntimeError):
        run_ingestion(fixture_engine, fixture_cfg, raw_dir=raw)
    assert counts(fixture_engine)["fct_shipment"] == 0  # shipments were upserted, then rolled back
    log = read_sql_df(fixture_engine, "SELECT status, message FROM etl_run_log")
    assert log["status"].tolist() == ["FAILED"] and "simulated failure" in log["message"][0]


def test_foreign_keys_are_enforced(loaded):
    _, engine, _ = loaded
    with pytest.raises(Exception), engine.begin() as c:  # noqa: B017 - driver-specific IntegrityError
        c.execute(text("INSERT INTO fct_tender_attempt VALUES ('TZ','NOPE','C1',1,'2024-01-01 00:00:00',"
                       "'ACCEPTED','r','2024-01-01 00:00:00')"))


def test_incremental_watermark_skips_old_rows_and_misses_backdated_late_arrivals(fixture_cfg, fixture_engine,
                                                                                tmp_path):
    first = SHIPMENTS[:3]
    run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "e1", shipments=first,
                                                                     tenders=TENDERS[:5]), incremental=True)
    wm = read_sql_df(fixture_engine, "SELECT watermark_value FROM etl_watermark")["watermark_value"][0]
    assert wm == pd.Timestamp("2024-01-04 09:00:00")  # max updated_at loaded
    backdated = {**SHIPMENTS[0], "shipment_id": "LATE", "updated_at": "2024-01-02 00:00:00"}
    s = run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(
        tmp_path / "e2", shipments=SHIPMENTS + [backdated], tenders=TENDERS), incremental=True)
    sh = s["tables"]["shipments"]
    # S1-S3 unchanged; S5 (updated Jan 3) and S6 (updated exactly AT the watermark) were never loaded but are
    # not newer than the watermark; LATE is back-dated. Only S4 (updated after the watermark) is processed.
    assert sh["skipped_by_watermark"] == 6
    assert sh["inserted"] == 1
    keys = set(read_sql_df(fixture_engine, "SELECT shipment_id FROM fct_shipment")["shipment_id"])
    assert keys == {"S1", "S2", "S3", "S4"}
    full = run_ingestion(fixture_engine, fixture_cfg, raw_dir=tmp_path / "e2")  # backfill / full reload
    assert full["tables"]["shipments"]["inserted"] == 3  # S5, S6, LATE recovered by the full reload
    assert "LATE" in set(read_sql_df(fixture_engine, "SELECT shipment_id FROM fct_shipment")["shipment_id"])


def test_incremental_lookback_window_recovers_boundary_rows(fixture_cfg, fixture_engine, tmp_path):
    fixture_cfg.raw["incremental"] = {"lookback_hours": 48}
    run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "e1", shipments=SHIPMENTS[:3],
                                                                     tenders=TENDERS[:5]), incremental=True)
    s = run_ingestion(fixture_engine, fixture_cfg, raw_dir=write_extract(tmp_path / "e2"), incremental=True)
    sh = s["tables"]["shipments"]
    assert sh["inserted"] == 3  # S4, S5, S6 now inside watermark - 48h
    assert sh["unchanged"] >= 1  # re-read rows are harmless because the upsert is idempotent
