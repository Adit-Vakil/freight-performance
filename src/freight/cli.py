"""Command-line entry point: `python -m freight <command>` (or the `freight` console script)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pandas as pd
from sqlalchemy import delete

from freight import db
from freight.config import load_config
from freight.logging_utils import get_logger, new_run_id


def _engine(cfg, logger):
    engine = db.make_engine(cfg.database_url)
    db.wait_for_db(engine, logger=logger)
    return engine


def cmd_generate(cfg, args, logger) -> dict:
    from freight.generate import write_raw_extract

    out = Path(args.raw_dir) if getattr(args, "raw_dir", None) else None
    summary = write_raw_extract(cfg, out)
    logger.info("raw extract generated", extra={"event": "generated", **{k: summary[k] for k in (
        "unique_shipments_generated", "raw_shipment_rows", "tender_attempts_generated", "raw_tender_rows")}})
    return summary


def cmd_ingest(cfg, args, logger) -> dict:
    from freight.etl import dq_summary_frame, run_ingestion

    engine = _engine(cfg, logger)
    raw_dir = Path(args.raw_dir) if getattr(args, "raw_dir", None) else None
    summary = run_ingestion(engine, cfg, raw_dir=raw_dir, logger=logger, incremental=getattr(args, "incremental", False))
    print(dq_summary_frame(summary).to_string(index=False))
    return summary


def cmd_build_marts(cfg, args, logger) -> dict:
    from freight.marts import build_marts

    counts = build_marts(_engine(cfg, logger), logger=logger)
    print(json.dumps(counts, indent=2))
    return counts


def cmd_forecast(cfg, args, logger) -> dict:
    from freight.etl import to_records
    from freight.forecast import run_forecast, save_outputs
    from freight.marts import read_mart
    from freight.schema import fct_demand_forecast, forecast_metrics

    engine = _engine(cfg, logger)
    fc = cfg.forecast
    run_id = new_run_id()
    demand = read_mart(engine, "rpt_weekly_demand")
    result = run_forecast(demand, target=fc.get("target", "booked_shipments_all"), test_weeks=int(fc["test_weeks"]),
                          cv_folds=int(fc["cv_folds"]), cv_fold_weeks=int(fc["cv_fold_weeks"]),
                          alphas=tuple(float(a) for a in fc["alphas"]))
    paths = save_outputs(result, cfg.path("output_dir") / "forecast", run_id)
    preds = result.predictions.assign(forecast_run_id=run_id)
    preds["week_start"] = preds["week_start"].dt.date
    preds["forecast_origin"] = preds["forecast_origin"].dt.date
    test_metrics = [
        {"forecast_run_id": run_id, "scope": "overall", **{k: r[k] for k in ("model", "n_forecasts", "mae", "rmse", "wape")}}
        for r in result.metrics_overall[result.metrics_overall["split"] == "test"].to_dict("records")
    ] + [
        {"forecast_run_id": run_id, "scope": r["lane_id"], **{k: r[k] for k in ("model", "n_forecasts", "mae", "rmse", "wape")}}
        for r in result.metrics_by_lane[result.metrics_by_lane["split"] == "test"].to_dict("records")
    ]
    with engine.begin() as conn:  # replace the previous forecast atomically
        conn.execute(delete(fct_demand_forecast))
        conn.execute(delete(forecast_metrics))
        db.insert_rows(conn, fct_demand_forecast, to_records(preds))
        db.insert_rows(conn, forecast_metrics, to_records(pd.DataFrame(test_metrics)))
    test = result.metrics_overall[result.metrics_overall["split"] == "test"]
    print(test.to_string(index=False))
    logger.info("forecast complete", extra={"event": "forecast_done", "forecast_run_id": run_id,
                                            "best_alpha": result.best_alpha, "outputs": [str(p) for p in paths]})
    return {"forecast_run_id": run_id, "best_alpha": result.best_alpha}


def cmd_report(cfg, args, logger) -> dict:
    from freight.report import write_reports

    paths = write_reports(_engine(cfg, logger), cfg, Path(args.out_dir) if getattr(args, "out_dir", None) else None)
    for p in paths:
        print(p)
    return {"reports": [str(p) for p in paths]}


def cmd_export_marts(cfg, args, logger) -> dict:
    from freight.marts import export_marts

    paths = export_marts(_engine(cfg, logger), cfg.path("output_dir") / "marts")
    for p in paths:
        print(p)
    return {"exports": [str(p) for p in paths]}


def cmd_incremental_demo(cfg, args, logger) -> dict:
    from freight.incremental import run_demo

    return run_demo(cfg, logger)


def cmd_reset_db(cfg, args, logger) -> dict:
    from sqlalchemy import text

    from freight.marts import mart_name, model_files
    from freight.schema import metadata

    engine = _engine(cfg, logger)
    with engine.begin() as conn:
        for p in model_files():
            conn.execute(text(f"DROP TABLE IF EXISTS {mart_name(p)}"))
    metadata.drop_all(engine)
    logger.info("database reset", extra={"event": "db_reset"})
    return {"reset": True}


def cmd_run_all(cfg, args, logger) -> dict:
    t0 = time.perf_counter()
    if not getattr(args, "skip_generate", False):
        cmd_generate(cfg, args, logger)
    out = {"ingest": cmd_ingest(cfg, args, logger)}
    out["marts"] = cmd_build_marts(cfg, args, logger)
    out["forecast"] = cmd_forecast(cfg, args, logger)
    out["report"] = cmd_report(cfg, args, logger)
    logger.info("pipeline complete", extra={"event": "run_all_done", "duration_s": round(time.perf_counter() - t0, 1)})
    return out


COMMANDS = {
    "generate": (cmd_generate, "generate the synthetic raw CSV extract (+ verification manifest)"),
    "ingest": (cmd_ingest, "raw -> staging -> validation/quarantine -> clean tables"),
    "build-marts": (cmd_build_marts, "rebuild rpt_* reporting marts from sql/models"),
    "forecast": (cmd_forecast, "seasonal-naive vs ridge weekly demand forecast + evaluation"),
    "report": (cmd_report, "write data-quality, business-findings and forecast-results markdown from outputs"),
    "export-marts": (cmd_export_marts, "export marts to CSV (Power BI without a DB driver)"),
    "incremental-demo": (cmd_incremental_demo, "watermark-based incremental ingestion demo (temporary SQLite DB)"),
    "reset-db": (cmd_reset_db, "drop all managed tables and marts"),
    "run-all": (cmd_run_all, "generate + ingest + build-marts + forecast + report"),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="freight", description=__doc__)
    parser.add_argument("--config", help="overlay YAML merged over config/default.yaml (e.g. config/smoke.yaml)")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="override a config value, dotted keys allowed (repeatable)")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (_, help_text) in COMMANDS.items():
        p = sub.add_parser(name, help=help_text)
        if name in ("generate", "ingest", "run-all"):
            p.add_argument("--raw-dir", help="raw extract folder (default: paths.raw_dir)")
        if name == "ingest":
            p.add_argument("--incremental", action="store_true", help="only process shipments newer than the watermark")
        if name == "run-all":
            p.add_argument("--skip-generate", action="store_true", help="reuse the existing raw extract")
        if name == "report":
            p.add_argument("--out-dir", help="where to write the markdown reports (default: paths.report_dir)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config, args.set)
    logger = get_logger(cfg.path("log_dir"))
    try:
        COMMANDS[args.command][0](cfg, args, logger)
    except Exception as exc:  # noqa: BLE001 - top-level: log and return non-zero
        logger.error("command failed", extra={"event": "command_failed", "command": args.command, "error": str(exc)})
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0
