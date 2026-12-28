"""raw CSV -> staging -> validation / quarantine -> clean tables, with run logging and a DQ summary.

Transaction boundaries
  1. run log row inserted (RUNNING)                       - own transaction, survives failures
  2. staging tables replaced with this run's raw strings  - one transaction
  3. validation + clean upserts + quarantine + DQ summary + watermark - ONE transaction: either the whole
     batch lands or nothing does
  4. run log updated to SUCCESS / FAILED                  - own transaction

Idempotency: clean tables are keyed by natural primary keys and written with INSERT ... ON CONFLICT. A shipment
is only overwritten by a version with a strictly newer `updated_at`, so re-running the same extract inserts and
updates nothing.
"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import Engine, delete, select, update

from freight import db
from freight.config import Config
from freight.logging_utils import new_run_id
from freight.schema import (
    RAW_COLUMNS,
    dim_carrier,
    dim_lane,
    dim_week,
    etl_dq_summary,
    etl_run_log,
    etl_watermark,
    fct_shipment,
    fct_tender_attempt,
    metadata,
    quarantine,
    stg_tables,
)
from freight.validation import validate_carriers, validate_lanes, validate_shipments, validate_tenders

WATERMARK_PIPELINE = "shipments_updated_at"
RAW_FILES = {"lanes": "lanes.csv", "carriers": "carriers.csv", "shipments": "shipments.csv",
             "tender_attempts": "tender_attempts.csv"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def create_schema(engine: Engine) -> None:
    """Create all managed tables and indexes if missing (safe to call repeatedly)."""
    metadata.create_all(engine)


def to_records(df: pd.DataFrame) -> list[dict]:
    """DataFrame -> list of dicts with Python scalars and None for missing values (DB-driver safe)."""
    out = df.astype(object).where(df.notna(), None)
    records = out.to_dict(orient="records")
    for rec in records:
        for k, v in rec.items():
            if isinstance(v, pd.Timestamp):
                rec[k] = v.to_pydatetime()
            elif isinstance(v, np.generic):
                rec[k] = v.item()
    return records


def read_raw(raw_dir: Path) -> dict[str, pd.DataFrame]:
    """Read every raw file as strings; empty cells stay empty strings (no type guessing)."""
    frames = {}
    for name, fname in RAW_FILES.items():
        path = raw_dir / fname
        if not path.exists():
            raise FileNotFoundError(f"raw file missing: {path}")
        df = pd.read_csv(path, dtype=str, keep_default_na=False)
        missing = set(RAW_COLUMNS[name]) - set(df.columns)
        if missing:
            raise ValueError(f"{fname} is missing columns {sorted(missing)}")
        df["source_row_number"] = np.arange(2, len(df) + 2)  # line number in the file (header = 1)
        df["source_file"] = str(path)
        frames[name] = df
    return frames


def week_spine(start: date, end_inclusive: date, booking_start: date, booking_end: date) -> pd.DataFrame:
    """Monday-based calendar weeks covering [start, end_inclusive] with booking-window flags."""
    first = start - timedelta(days=start.weekday())
    weeks = pd.date_range(first, end_inclusive, freq="W-MON")
    rows = []
    for ws in weeks:
        ws_d = ws.date()
        we_d = ws_d + timedelta(days=6)
        iso = ws_d.isocalendar()
        rows.append({
            "week_start": ws_d, "week_end": we_d, "iso_year": iso[0], "iso_week": iso[1],
            "in_booking_window": int(we_d >= booking_start and ws_d <= booking_end),
            "is_complete_week": int(ws_d >= booking_start and we_d <= booking_end),
        })
    return pd.DataFrame(rows)


def _stage(conn, run_id: str, frames: dict[str, pd.DataFrame]) -> None:
    for name, df in frames.items():
        table = stg_tables[name]
        conn.execute(delete(table))  # staging is a transient landing zone: it holds the latest run only
        cols = ["source_row_number", "source_file", *RAW_COLUMNS[name]]
        recs = to_records(df[cols].assign(run_id=run_id))
        db.insert_rows(conn, table, recs)


def _read_stage(conn, run_id: str, name: str) -> pd.DataFrame:
    table = stg_tables[name]
    df = pd.read_sql(select(table).where(table.c.run_id == run_id).order_by(table.c.source_row_number), conn)
    return df.fillna("")


def _quarantine_records(run_id: str, table_name: str, rejected: pd.DataFrame, key_col: str, now: datetime):
    recs = []
    for _, row in rejected.iterrows():
        payload = {c: row[c] for c in RAW_COLUMNS[table_name] if c in row}
        recs.append({
            "run_id": run_id, "table_name": table_name, "record_key": row.get(key_col) or None,
            "source_row_number": int(row["source_row_number"]) if "source_row_number" in row else None,
            "reasons": row["reasons"], "raw_payload": json.dumps(payload), "quarantined_at": now,
        })
    return recs


def _change_counts(incoming: pd.DataFrame, existing: pd.DataFrame, key: str, version_col: str | None,
                   compare_cols: list[str]) -> dict:
    """Classify incoming clean rows as inserted / updated / unchanged relative to the clean table."""
    if incoming.empty:
        return {"inserted": 0, "updated": 0, "unchanged": 0}
    merged = incoming.merge(existing, on=key, how="left", suffixes=("", "__old"), indicator=True)
    is_new = merged["_merge"] == "left_only"
    if version_col:
        newer = merged[version_col] > merged[f"{version_col}__old"]
    else:
        newer = pd.Series(False, index=merged.index)
        for c in compare_cols:
            a, b = merged[c], merged[f"{c}__old"]
            newer |= ~((a == b) | (a.isna() & b.isna()))
    updated = ~is_new & newer
    return {"inserted": int(is_new.sum()), "updated": int(updated.sum()),
            "unchanged": int((~is_new & ~updated).sum())}


def run_ingestion(
    engine: Engine,
    cfg: Config,
    raw_dir: Path | None = None,
    logger=None,
    incremental: bool = False,
    run_id: str | None = None,
) -> dict:
    """Ingest one raw extract. Returns a summary dict (also persisted to etl_run_log / etl_dq_summary)."""
    run_id = run_id or new_run_id()
    raw_dir = raw_dir or cfg.path("raw_dir")
    pipeline = "ingest_incremental" if incremental else "ingest_full"
    t0 = time.perf_counter()
    log = (lambda msg, **kw: logger.info(msg, extra={"run_id": run_id, **kw})) if logger else (lambda *a, **k: None)

    db.wait_for_db(engine, logger=logger)
    create_schema(engine)
    with engine.begin() as conn:
        conn.execute(etl_run_log.insert().values(run_id=run_id, pipeline=pipeline, source=str(raw_dir),
                                                 started_at=utcnow(), status="RUNNING"))
    log("run started", event="run_started", pipeline=pipeline, source=str(raw_dir))

    try:
        frames = read_raw(raw_dir)
        with engine.begin() as conn:
            _stage(conn, run_id, frames)
        log("staging loaded", event="staging_loaded", rows={k: len(v) for k, v in frames.items()})

        summary: dict = {"run_id": run_id, "pipeline": pipeline, "tables": {}, "reject_reasons": {}}
        now = utcnow()
        with engine.begin() as conn:
            stg = {name: _read_stage(conn, run_id, name) for name in RAW_FILES}
            q_recs: list[dict] = []

            # dimensions
            lanes = validate_lanes(stg["lanes"])
            carriers = validate_carriers(stg["carriers"])
            for name, res, table, key in [("lanes", lanes, dim_lane, "lane_id"),
                                          ("carriers", carriers, dim_carrier, "carrier_id")]:
                existing = pd.read_sql(select(table), conn)
                counts = _change_counts(res.clean, existing, key, None, [c for c in res.clean.columns if c != key])
                db.upsert(conn, table, to_records(res.clean))
                q_recs += _quarantine_records(run_id, name, res.rejected, key, now)
                summary["tables"][name] = {**res.stats, **counts, "skipped_by_watermark": 0}

            weeks = week_spine(cfg.start_date, cfg.snapshot_at.date(), cfg.start_date, cfg.end_date)
            db.upsert(conn, dim_week, to_records(weeks))

            lane_ids = set(pd.read_sql(select(dim_lane.c.lane_id), conn)["lane_id"])
            carrier_ids = set(pd.read_sql(select(dim_carrier.c.carrier_id), conn)["carrier_id"])
            existing_ship = db.parse_dates(pd.read_sql(
                select(fct_shipment.c.shipment_id, fct_shipment.c.booked_at, fct_shipment.c.updated_at), conn))

            # incremental mode: only shipment rows changed after the stored watermark are processed
            ship_raw = stg["shipments"]
            skipped = 0
            watermark = None
            if incremental:
                wm = conn.execute(select(etl_watermark.c.watermark_value)
                                  .where(etl_watermark.c.pipeline == WATERMARK_PIPELINE)).scalar()
                watermark = pd.Timestamp(wm) if wm is not None else None
                if watermark is not None:
                    upd = pd.to_datetime(ship_raw["updated_at"], format="%Y-%m-%d %H:%M:%S", errors="coerce")
                    lookback = pd.Timedelta(hours=float(cfg.raw.get("incremental", {}).get("lookback_hours", 0)))
                    # unparseable rows still go to validation/quarantine; lookback re-reads a safety window
                    keep = upd.isna() | (upd > watermark - lookback)
                    skipped = int((~keep).sum())
                    ship_raw = ship_raw.loc[keep]
                log("watermark applied", event="watermark_filter", watermark=str(watermark), skipped=skipped)

            ships = validate_shipments(ship_raw, lane_ids, carrier_ids,
                                       max_cost_usd=float(cfg.validation.get("max_cost_usd", 25000)),
                                       max_weight_lbs=float(cfg.validation.get("max_weight_lbs", 48000)))
            ship_counts = _change_counts(ships.clean, existing_ship[["shipment_id", "updated_at"]],
                                         "shipment_id", "updated_at", [])
            ship_recs = to_records(ships.clean.assign(source_run_id=run_id, loaded_at=now))
            db.upsert(conn, fct_shipment, ship_recs, newer_than_column="updated_at")
            q_recs += _quarantine_records(run_id, "shipments", ships.rejected, "shipment_id", now)
            ships.stats["received"] += skipped  # received = every row in the file, including watermark-skipped
            summary["tables"]["shipments"] = {**ships.stats, **ship_counts, "skipped_by_watermark": skipped}

            # tender attempts: parent must be a valid shipment (this batch or already clean)
            booked = pd.concat([existing_ship.set_index("shipment_id")["booked_at"],
                                ships.clean.set_index("shipment_id")["booked_at"]])
            booked = booked[~booked.index.duplicated(keep="last")]
            existing_t = pd.read_sql(select(fct_tender_attempt.c.tender_id, fct_tender_attempt.c.shipment_id,
                                            fct_tender_attempt.c.carrier_id, fct_tender_attempt.c.attempt_number,
                                            fct_tender_attempt.c.offered_at, fct_tender_attempt.c.status), conn)
            existing_t = db.parse_dates(existing_t)
            attempt_keys = {(s, int(a)): t for s, a, t in zip(existing_t["shipment_id"], existing_t["attempt_number"],
                                                              existing_t["tender_id"], strict=True)}
            tend_raw = stg["tender_attempts"]
            if incremental:
                tend_raw = tend_raw[~tend_raw["tender_id"].isin(set(existing_t["tender_id"]))]
            rejected_ids = set(ships.rejected["shipment_id"]) - set(ships.clean["shipment_id"])
            tends = validate_tenders(tend_raw, carrier_ids, booked, rejected_ids, attempt_keys)
            t_counts = _change_counts(tends.clean, existing_t, "tender_id", None,
                                      ["shipment_id", "carrier_id", "attempt_number", "offered_at", "status"])
            db.upsert(conn, fct_tender_attempt, to_records(tends.clean.assign(source_run_id=run_id, loaded_at=now)))
            q_recs += _quarantine_records(run_id, "tender_attempts", tends.rejected, "tender_id", now)
            summary["tables"]["tender_attempts"] = {**tends.stats, **t_counts, "skipped_by_watermark": 0}

            db.insert_rows(conn, quarantine, q_recs)
            db.insert_rows(conn, etl_dq_summary, [{"run_id": run_id, "table_name": t, **v}
                                                  for t, v in summary["tables"].items()])
            if incremental and len(ships.clean):
                new_wm = max(ships.clean["updated_at"].max(), watermark or pd.Timestamp.min).to_pydatetime()
                db.upsert(conn, etl_watermark, [{"pipeline": WATERMARK_PIPELINE, "watermark_value": new_wm,
                                                 "run_id": run_id, "updated_at": now}])
                summary["watermark"] = str(new_wm)

            for table_name, res in [("lanes", lanes), ("carriers", carriers), ("shipments", ships),
                                    ("tender_attempts", tends)]:
                if len(res.rejected):
                    codes = res.rejected["reasons"].str.split(";").explode().value_counts()
                    summary["reject_reasons"][table_name] = {k: int(v) for k, v in codes.items()}
            for t, v in summary["tables"].items():
                log("table loaded", event="table_loaded", table=t, **v)

        with engine.begin() as conn:
            conn.execute(update(etl_run_log).where(etl_run_log.c.run_id == run_id)
                         .values(status="SUCCESS", finished_at=utcnow(), message=None))
        summary["duration_s"] = round(time.perf_counter() - t0, 2)
        summary["status"] = "SUCCESS"
        log("run finished", event="run_finished", status="SUCCESS", duration_s=summary["duration_s"])
        _write_dq_file(cfg, summary)
        return summary
    except Exception as exc:
        with engine.begin() as conn:
            conn.execute(update(etl_run_log).where(etl_run_log.c.run_id == run_id)
                         .values(status="FAILED", finished_at=utcnow(), message=f"{type(exc).__name__}: {exc}"[:2000]))
        if logger:
            logger.exception("run failed", extra={"run_id": run_id, "event": "run_failed"})
        raise


def _write_dq_file(cfg: Config, summary: dict) -> None:
    out = cfg.path("output_dir") / "dq"
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(summary, indent=2, default=str)
    (out / f"dq_summary_{summary['run_id']}.json").write_text(text)
    (out / "dq_summary_latest.json").write_text(text)


def dq_summary_frame(summary: dict) -> pd.DataFrame:
    """Tabular view of a run summary (received / accepted / rejected / deduplicated per table)."""
    rows = [{"table": t, **v} for t, v in summary["tables"].items()]
    return pd.DataFrame(rows)
