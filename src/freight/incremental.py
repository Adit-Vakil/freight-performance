"""Watermark-based incremental ingestion demo on a temporary SQLite database.

Scenario (small synthetic world, separate DB under outputs/incremental_demo/):
  extract 1  source state at time T1: shipments already updated by T1; shipments delivered after T1 but picked
             up before T1 appear as IN_TRANSIT.
  extract 2  source state at the final snapshot (new shipments + in-transit ones now COMPLETED + untouched
             rows) PLUS one late-arriving record whose updated_at is back-dated before the watermark.
Steps: incremental(1) -> incremental(2) -> incremental(2) again -> full reload(2).
What it shows: updates flow through as upserts; reruns are no-ops; and the watermark's known blind spot: a
record that arrives late with an old updated_at is skipped until a full reload / backfill.
"""

from __future__ import annotations

import json
import shutil

import pandas as pd

from freight.config import Config, load_config
from freight.db import make_engine, read_sql_df
from freight.etl import run_ingestion
from freight.generate import _to_raw_strings, generate_clean
from freight.schema import RAW_COLUMNS


def _write_extract(folder, data, shipments, tenders) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    _to_raw_strings(data.lanes).to_csv(folder / "lanes.csv", index=False)
    _to_raw_strings(data.carriers).to_csv(folder / "carriers.csv", index=False)
    _to_raw_strings(shipments).to_csv(folder / "shipments.csv", index=False, columns=RAW_COLUMNS["shipments"])
    _to_raw_strings(tenders).to_csv(folder / "tender_attempts.csv", index=False, columns=RAW_COLUMNS["tender_attempts"])


def build_demo_extracts(cfg: Config, base) -> tuple:
    data = generate_clean(cfg)
    s, t = data.shipments.copy(), data.tenders.copy()
    t1 = pd.Timestamp(cfg.end_date) - pd.Timedelta(days=30)

    # extract 1: state as of T1
    e1 = s[s["booked_at"] <= t1].copy()
    late_delivery = (e1["status"] == "COMPLETED") & (e1["actual_delivery_at"] > t1) & (e1["actual_pickup_at"] <= t1)
    e1.loc[late_delivery, "status"] = "IN_TRANSIT"
    e1.loc[late_delivery, "actual_delivery_at"] = pd.NaT
    e1.loc[late_delivery, "updated_at"] = e1.loc[late_delivery, "actual_pickup_at"] + pd.Timedelta(minutes=30)
    e1 = e1[(e1["updated_at"] <= t1) | late_delivery]
    t_e1 = t[t["shipment_id"].isin(e1["shipment_id"]) & (t["offered_at"] <= t1)]

    # extract 2: final state + one late-arriving record back-dated before T1
    template = s[(s["status"] == "COMPLETED") & (s["booked_at"] < t1 - pd.Timedelta(days=10))].iloc[0].copy()
    late = template.copy()
    late["shipment_id"] = "SHP_LATE_001"
    late_tender = t[t["shipment_id"] == template["shipment_id"]].copy()
    late_tender["shipment_id"] = "SHP_LATE_001"
    late_tender["tender_id"] = [f"TND_LATE_{i:03d}" for i in range(1, len(late_tender) + 1)]
    e2 = pd.concat([s, late.to_frame().T]).astype(s.dtypes.to_dict())
    t_e2 = pd.concat([t, late_tender])

    _write_extract(base / "extract_1", data, e1, t_e1)
    _write_extract(base / "extract_2", data, e2, t_e2)
    return data, int(late_delivery.sum()), t1


def run_demo(cfg: Config | None = None, logger=None) -> dict:
    base_cfg = cfg or load_config()
    out = base_cfg.path("output_dir") / "incremental_demo"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    demo_cfg = load_config(overrides=[f"seed={base_cfg.seed}", "n_shipments=2000",
                                      f"database_url=sqlite:///{out / 'demo.db'}",
                                      f"paths.output_dir={out}"])
    _, n_in_transit_at_t1, t1 = build_demo_extracts(demo_cfg, out)
    engine = make_engine(f"sqlite:///{out / 'demo.db'}")

    steps = []

    def step(label, folder, incremental):
        s = run_ingestion(engine, demo_cfg, raw_dir=out / folder, logger=logger, incremental=incremental)
        ship = s["tables"]["shipments"]
        late = read_sql_df(engine, "SELECT COUNT(*) AS n FROM fct_shipment WHERE shipment_id = 'SHP_LATE_001'")["n"][0]
        transit = read_sql_df(engine, "SELECT COUNT(*) AS n FROM fct_shipment WHERE status = 'IN_TRANSIT'")["n"][0]
        steps.append({
            "step": label, "mode": "incremental" if incremental else "full", "received": ship["received"],
            "skipped_by_watermark": ship["skipped_by_watermark"], "inserted": ship["inserted"],
            "updated": ship["updated"], "unchanged": ship["unchanged"], "rejected": ship["rejected"],
            "watermark_after": s.get("watermark", "(unchanged)"),
            "late_record_loaded": bool(late), "in_transit_rows_in_db": int(transit),
            "tender_rejects": s["reject_reasons"].get("tender_attempts", {}),
        })

    step("1. initial incremental load of extract 1 (no watermark yet)", "extract_1", True)
    step("2. incremental load of extract 2", "extract_2", True)
    step("3. rerun incremental load of extract 2", "extract_2", True)
    step("4. full reload of extract 2 (backfill remedy)", "extract_2", False)

    result = {"t1": str(t1), "in_transit_at_t1": n_in_transit_at_t1, "steps": steps}
    (out / "summary.json").write_text(json.dumps(result, indent=2, default=str))
    print(pd.DataFrame(steps).drop(columns=["tender_rejects"]).to_string(index=False))
    for st in steps:
        if st["tender_rejects"]:
            print(f"{st['step']}: tender rejects {st['tender_rejects']}")
    return result
