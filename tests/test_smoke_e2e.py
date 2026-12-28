"""End-to-end smoke run through the CLI on the small config (SQLite), plus an optional PostgreSQL run."""

import json
import os

import pandas as pd
import pytest

from freight.cli import main


def _args(tmp_path, db_url):
    return ["--config", "config/smoke.yaml",
            "--set", f"database_url={db_url}", "--set", f"paths.raw_dir={tmp_path / 'raw'}",
            "--set", f"paths.output_dir={tmp_path / 'out'}", "--set", f"paths.log_dir={tmp_path / 'logs'}",
            "--set", f"paths.report_dir={tmp_path / 'reports'}"]


def _check_outputs(tmp_path):
    out = tmp_path / "out"
    for f in ["forecast/predictions.csv", "forecast/metrics_overall.csv", "forecast/metrics_by_lane.csv",
              "forecast/config.json", "forecast/actual_vs_forecast_total.png", "dq/dq_summary_latest.json"]:
        assert (out / f).exists(), f
    dq = json.loads((out / "dq" / "dq_summary_latest.json").read_text())
    ship = dq["tables"]["shipments"]
    assert ship["received"] == ship["exact_duplicates"] + ship["superseded"] + ship["rejected"] + ship["accepted"]
    man = pd.read_csv(tmp_path / "raw" / "_verification" / "error_manifest.csv")
    injected = ((man["table_name"] == "shipments") & (man["error_type"] != "exact_duplicate")).sum()
    assert ship["rejected"] == injected  # every injected row error caught, no false positives
    assert ship["exact_duplicates"] == ((man["table_name"] == "shipments") & (man["error_type"] == "exact_duplicate")).sum()
    report = (tmp_path / "reports" / "forecast_results.md").read_text()
    assert "Synthetic data" in report
    lines = (tmp_path / "logs" / "pipeline.jsonl").read_text().strip().splitlines()
    events = [json.loads(line).get("event") for line in lines]
    assert "run_finished" in events and all("ts" in json.loads(line) for line in lines)


def test_smoke_pipeline_sqlite(tmp_path):
    args = _args(tmp_path, f"sqlite:///{tmp_path / 'smoke.db'}")
    assert main([*args, "run-all"]) == 0  # run-all writes reports to paths.report_dir (tmp)
    _check_outputs(tmp_path)
    assert main([*args, "ingest"]) == 0  # rerun on the same extract succeeds (idempotent)


@pytest.mark.postgres
@pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")
def test_smoke_pipeline_postgres(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    args = _args(tmp_path, os.environ["TEST_DATABASE_URL"])
    assert main([*args, "reset-db"]) == 0
    assert main([*args, "run-all"]) == 0
    _check_outputs(tmp_path)
    assert main([*args, "ingest"]) == 0
