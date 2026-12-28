"""Build reporting marts (rpt_*) from the SQL model files, in order, inside one transaction."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
from sqlalchemy import Engine, text

from freight import db

MODELS_DIR = Path(__file__).parent / "sql" / "models"
MART_INDEXES = {
    "rpt_shipments": [("booked_date",), ("delivered_date",), ("lane_id",), ("carrier_id",)],
    "rpt_tender_attempts": [("offered_date",), ("carrier_id",)],
    "rpt_lane_weekly": [("lane_id", "week_start")],
    "rpt_carrier_performance": [("carrier_id", "week_start")],
    "rpt_weekly_demand": [("lane_id", "week_start")],
}


def model_files() -> list[Path]:
    return sorted(MODELS_DIR.glob("*.sql"))


def mart_name(path: Path) -> str:
    return path.stem.split("_", 1)[1]  # 01_rpt_shipments -> rpt_shipments


def build_marts(engine: Engine, logger=None) -> dict[str, int]:
    """Drop and rebuild every mart. Returns row counts. Rolls back entirely on any failure."""
    counts = {}
    with engine.begin() as conn:
        name_dialect = db.dialect(conn)
        for path in model_files():
            name = mart_name(path)
            sql = db.render_sql(path.read_text(), name_dialect)
            conn.execute(text(f"DROP TABLE IF EXISTS {name}"))
            conn.execute(text(f"CREATE TABLE {name} AS {sql}"))
            for cols in MART_INDEXES.get(name, []):
                conn.execute(text(f"CREATE INDEX ix_{name}_{'_'.join(cols)} ON {name} ({', '.join(cols)})"))
            counts[name] = conn.execute(text(f"SELECT COUNT(*) FROM {name}")).scalar_one()
    if logger:
        logger.info("marts built", extra={"event": "marts_built", "row_counts": counts})
    return counts


def read_mart(engine_or_conn, name: str, where: str = "", params: dict | None = None) -> pd.DataFrame:
    """Read a mart with dates parsed and numeric columns as floats (PostgreSQL returns Decimal)."""
    if not name.replace("_", "").isalnum():
        raise ValueError("invalid mart name")
    return db.read_sql_df(engine_or_conn, f"SELECT * FROM {name} {where}", params)


def export_marts(engine: Engine, out_dir: Path) -> list[Path]:
    """Write every mart to CSV (e.g. for Power BI without a database driver)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for path in model_files():
        name = mart_name(path)
        target = out_dir / f"{name}.csv"
        read_mart(engine, name).to_csv(target, index=False)
        paths.append(target)
    return paths
