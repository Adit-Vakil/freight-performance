"""Synthetic freight data generator.

Produces a coherent *clean* world first (lanes, carriers, shipments, tender attempts), then writes a raw CSV
extract in which a controlled set of errors has been injected. Every injected error is recorded in
`_verification/error_manifest.csv`. The manifest exists only to verify the validation layer; nothing in the
ETL, marts or forecasting reads it.

All data is synthetic. City pairs and distances are approximate and carriers are fictional.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from freight.config import Config
from freight.schema import RAW_COLUMNS

TS_FMT = "%Y-%m-%d %H:%M:%S"
VERIFICATION_DIR = "_verification"

# lane_id, origin, origin_state, destination, destination_state, approx miles, demand weight, profile, northern
LANES = [
    ("LN01", "Chicago", "IL", "Dallas", "TX", 925, 1.8, "retail", True),
    ("LN02", "Los Angeles", "CA", "Phoenix", "AZ", 373, 2.0, "retail", False),
    ("LN03", "Atlanta", "GA", "Miami", "FL", 662, 1.5, "retail", False),
    ("LN04", "Newark", "NJ", "Boston", "MA", 225, 1.6, "retail", True),
    ("LN05", "Houston", "TX", "Memphis", "TN", 565, 1.2, "steady", False),
    ("LN06", "Seattle", "WA", "Portland", "OR", 174, 1.0, "steady", True),
    ("LN07", "Denver", "CO", "Salt Lake City", "UT", 520, 0.8, "construction", True),
    ("LN08", "Columbus", "OH", "Charlotte", "NC", 430, 1.0, "steady", True),
    ("LN09", "Fresno", "CA", "Chicago", "IL", 2100, 0.7, "produce_summer", False),
    ("LN10", "Salinas", "CA", "Denver", "CO", 1250, 0.45, "produce_peak", False),
    ("LN11", "Laredo", "TX", "Chicago", "IL", 1330, 1.3, "steady", True),
    ("LN12", "Savannah", "GA", "Atlanta", "GA", 250, 1.4, "retail", False),
    ("LN13", "Kansas City", "MO", "St. Louis", "MO", 250, 0.9, "steady", True),
    ("LN14", "Minneapolis", "MN", "Milwaukee", "WI", 337, 0.7, "construction", True),
    ("LN15", "Nashville", "TN", "Indianapolis", "IN", 288, 0.9, "steady", True),
    ("LN16", "Philadelphia", "PA", "Pittsburgh", "PA", 305, 1.0, "steady", True),
    ("LN17", "Yakima", "WA", "Los Angeles", "CA", 1100, 0.5, "produce_fall", True),
    ("LN18", "Detroit", "MI", "Cleveland", "OH", 170, 0.9, "steady", True),
    ("LN19", "Reno", "NV", "Sacramento", "CA", 132, 0.6, "construction", True),
    ("LN20", "Jacksonville", "FL", "Orlando", "FL", 141, 1.1, "retail", False),
]

# carrier_id, name, type, base tender acceptance, pickup delay mean h, pickup delay sd h, miles/day, cost multiplier
CARRIERS = [
    ("C01", "Carrier Alpha (synthetic)", "asset", 0.85, 1.0, 2.0, 540, 1.05),
    ("C02", "Carrier Bravo (synthetic)", "asset", 0.80, 1.5, 3.0, 520, 1.00),
    ("C03", "Carrier Charlie (synthetic)", "brokerage", 0.70, 3.0, 5.0, 495, 0.92),
    ("C04", "Carrier Delta (synthetic)", "asset", 0.88, 0.5, 1.5, 560, 1.12),
    ("C05", "Carrier Echo (synthetic)", "brokerage", 0.65, 4.0, 6.0, 470, 0.88),
    ("C06", "Carrier Foxtrot (synthetic)", "asset", 0.78, 2.0, 3.0, 510, 0.98),
    ("C07", "Carrier Golf (synthetic)", "brokerage", 0.72, 2.5, 4.0, 500, 0.95),
    ("C08", "Carrier Hotel (synthetic)", "asset", 0.82, 1.0, 2.0, 530, 1.03),
]

WEEKDAY_FACTOR = np.array([1.15, 1.10, 1.05, 1.00, 0.95, 0.35, 0.20])  # Mon..Sun
MAX_TENDER_ATTEMPTS = 5


@dataclass
class GeneratedData:
    lanes: pd.DataFrame
    carriers: pd.DataFrame
    shipments: pd.DataFrame  # clean, typed
    tenders: pd.DataFrame  # clean, typed


# --------------------------------------------------------------------------- demand
def seasonal_factor(profile: str, doy: np.ndarray) -> np.ndarray:
    """Multiplicative seasonality by day of year for a lane profile."""
    two_pi = 2 * np.pi
    if profile == "retail":  # Q4 peak season
        return 1.0 + 0.45 * np.exp(-(((doy - 322) / 28.0) ** 2)) + 0.08 * np.sin(two_pi * (doy - 80) / 365)
    if profile == "construction":  # summer high, winter low
        return 1.0 + 0.40 * np.sin(two_pi * (doy - 100) / 365)
    if profile == "produce_summer":
        return 0.35 + 1.5 * np.exp(-(((doy - 190) / 50.0) ** 2))
    if profile == "produce_peak":  # very concentrated season -> genuine zero-demand weeks off-season
        return 0.02 + 2.6 * np.exp(-(((doy - 175) / 32.0) ** 2))
    if profile == "produce_fall":
        return 0.25 + 1.8 * np.exp(-(((doy - 280) / 35.0) ** 2))
    return 1.0 + 0.06 * np.sin(two_pi * (doy - 120) / 365)  # steady


def _holiday_factor(days: pd.DatetimeIndex) -> np.ndarray:
    factor = np.ones(len(days))
    for year in sorted(set(days.year)):
        nov = pd.date_range(f"{year}-11-01", f"{year}-11-30")
        thanksgiving = nov[nov.weekday == 3][3]
        for d, f in [(thanksgiving, 0.25), (thanksgiving + timedelta(days=1), 0.5),
                     (pd.Timestamp(f"{year}-12-24"), 0.4), (pd.Timestamp(f"{year}-12-25"), 0.1),
                     (pd.Timestamp(f"{year}-12-31"), 0.6), (pd.Timestamp(f"{year}-01-01"), 0.2),
                     (pd.Timestamp(f"{year}-07-04"), 0.3)]:
            factor[days == d] *= f
    return factor


def daily_lane_intensity(start: date, end: date, rng: np.random.Generator) -> tuple[pd.DatetimeIndex, np.ndarray]:
    """Return days and a (n_lanes, n_days) intensity matrix (unnormalised)."""
    days = pd.date_range(start, end, freq="D")
    doy = days.dayofyear.to_numpy()
    years_elapsed = ((days - days[0]).days / 365.25).to_numpy()
    weekday = WEEKDAY_FACTOR[days.weekday]
    holiday = _holiday_factor(days)
    iso = days.isocalendar()
    week_key = (iso["year"].astype(int) * 100 + iso["week"].astype(int)).to_numpy()
    _, week_idx = np.unique(week_key, return_inverse=True)
    n_weeks = week_idx.max() + 1
    rows = []
    for _, _, _, _, _, _, weight, profile, _ in LANES:
        lane_trend = 1.0 + rng.uniform(-0.04, 0.10) * years_elapsed
        shock = rng.lognormal(0.0, 0.12, size=n_weeks)[week_idx]  # lane-week demand shock
        rows.append(weight * seasonal_factor(profile, doy) * weekday * holiday * lane_trend * shock)
    return days, np.vstack(rows)


# --------------------------------------------------------------------------- world simulation
def generate_clean(cfg: Config) -> GeneratedData:
    """Simulate the clean, internally consistent shipment world."""
    rng = np.random.default_rng(cfg.seed)
    lanes = pd.DataFrame(
        [lane[:6] for lane in LANES],
        columns=["lane_id", "origin_city", "origin_state", "destination_city", "destination_state", "distance_miles"],
    )
    carriers = pd.DataFrame([c[:3] for c in CARRIERS], columns=["carrier_id", "carrier_name", "carrier_type"])
    n_lanes, n_carriers = len(LANES), len(CARRIERS)

    # --- allocate exactly n_shipments over lane-days in proportion to intensity
    days, intensity = daily_lane_intensity(cfg.start_date, cfg.end_date, rng)
    probs = (intensity / intensity.sum()).ravel()
    counts = rng.multinomial(cfg.n_shipments, probs).reshape(intensity.shape)
    lane_idx, day_idx = np.nonzero(counts)
    reps = counts[lane_idx, day_idx]
    lane_idx = np.repeat(lane_idx, reps)
    day_idx = np.repeat(day_idx, reps)
    n = len(lane_idx)

    booked_at = days[day_idx] + pd.to_timedelta(rng.uniform(6, 20, n), unit="h")
    order = np.argsort(booked_at.values, kind="stable")
    lane_idx, booked_at = lane_idx[order], booked_at[order]
    shipment_id = np.array([f"SHP{i:07d}" for i in range(1, n + 1)])

    distance = np.array([LANES[i][5] for i in lane_idx], dtype=float)
    profile = np.array([LANES[i][7] for i in lane_idx])
    northern = np.array([LANES[i][8] for i in lane_idx])
    month = booked_at.month.to_numpy()
    doy = booked_at.dayofyear.to_numpy()
    peak_q4 = np.isin(month, [11, 12])
    produce_peak = np.char.startswith(profile.astype(str), "produce") & (
        seasonal_factor("produce_summer", doy) > 1.2
    )
    tight_capacity = peak_q4 | produce_peak

    # --- routing guide: per-lane ordered carrier preference
    guide = np.vstack([rng.permutation(n_carriers)[:MAX_TENDER_ATTEMPTS] for _ in range(n_lanes)])
    lane_accept_adj = rng.uniform(0.92, 1.04, n_lanes)
    c_accept = np.array([c[3] for c in CARRIERS])

    withdrawn = rng.random(n) < 0.01  # shipper withdraws during the first tender -> cancelled
    accepted_carrier = np.full(n, -1)
    accepted_at = pd.Series(pd.NaT, index=range(n), dtype="datetime64[ns]").to_numpy()
    offered = booked_at.values + pd.to_timedelta(rng.uniform(0.2, 2.0, n), unit="h").values
    open_mask = np.ones(n, dtype=bool)
    tender_rows = []
    for k in range(MAX_TENDER_ATTEMPTS):
        idx = np.nonzero(open_mask)[0]
        if len(idx) == 0:
            break
        if k > 0:
            offered[idx] = offered[idx] + pd.to_timedelta(rng.uniform(0.5, 4.0, len(idx)), unit="h").values
        carrier_k = guide[lane_idx[idx], k]
        p = c_accept[carrier_k] * lane_accept_adj[lane_idx[idx]] * np.where(tight_capacity[idx], 0.82, 1.0)
        u = rng.random(len(idx))
        status = np.where(u < p, "ACCEPTED", np.where(rng.random(len(idx)) < 0.7, "REJECTED", "EXPIRED"))
        if k == 0:
            status = np.where(withdrawn[idx], "WITHDRAWN", status)
        tender_rows.append(pd.DataFrame({
            "shipment_idx": idx, "attempt_number": k + 1, "carrier_idx": carrier_k,
            "offered_at": offered[idx], "status": status,
        }))
        acc = status == "ACCEPTED"
        accepted_carrier[idx[acc]] = carrier_k[acc]
        accepted_at[idx[acc]] = offered[idx[acc]]
        open_mask[idx[acc | (status == "WITHDRAWN")]] = False
    no_capacity = (accepted_carrier < 0) & ~withdrawn

    # --- promised times (appointment relative to acceptance, or to booking if never accepted)
    anchor = pd.Series(np.where(accepted_carrier >= 0, accepted_at, booked_at.values)).dt.normalize()
    lead_days = rng.integers(1, 4, n)
    promised_pickup = anchor + pd.to_timedelta(lead_days, unit="D") + pd.to_timedelta(rng.integers(8, 17, n), unit="h")
    # promised transit: planning speed of 500 miles/day plus 6h handling, rounded up to 12-hour blocks
    promised_transit_h = 12.0 * np.ceil((distance / 500.0 * 24.0 + 6.0) / 12.0)
    promised_delivery = promised_pickup + pd.to_timedelta(promised_transit_h, unit="h")

    # --- operations (only meaningful for shipments with a carrier)
    c = np.where(accepted_carrier >= 0, accepted_carrier, 0)
    c_delay_mu = np.array([x[4] for x in CARRIERS])[c]
    c_delay_sd = np.array([x[5] for x in CARRIERS])[c]
    c_speed = np.array([x[6] for x in CARRIERS])[c]
    c_cost = np.array([x[7] for x in CARRIERS])[c]
    pickup_delay_h = rng.normal(c_delay_mu, c_delay_sd) + (rng.random(n) < 0.05) * rng.exponential(8.0, n)
    pickup_delay_h = np.clip(pickup_delay_h, -2.0, 36.0)
    winter = np.isin(month, [12, 1, 2]) & northern
    transit_h = (
        distance / (c_speed * rng.normal(1.0, 0.08, n).clip(0.7, 1.3)) * 24.0
        + 2.0
        + winter * (rng.random(n) < 0.25) * rng.exponential(10.0, n)
        + (rng.random(n) < 0.03) * rng.exponential(18.0, n)
    )
    transit_h = np.maximum(transit_h, 1.5)
    actual_pickup = promised_pickup + pd.to_timedelta(pickup_delay_h, unit="h")
    actual_delivery = actual_pickup + pd.to_timedelta(transit_h, unit="h")

    # --- cost: lane market rate x carrier x season x noise, plus detention when pickup ran late
    lane_market = rng.uniform(0.9, 1.15, n_lanes)[lane_idx]
    rate_per_mile = (2.0 + 250.0 / (distance + 50.0)) * lane_market * c_cost
    season_mult = np.where(peak_q4, 1.06, 1.0) * np.where(produce_peak, 1.10, 1.0)
    cost = np.maximum(350.0, distance * rate_per_mile * season_mult * rng.lognormal(0.0, 0.05, n))
    detention = (pickup_delay_h > 2.0) & (rng.random(n) < 0.5)
    cost = np.round(cost + detention * rng.uniform(50, 250, n), 2)
    weight = np.round(np.clip(rng.normal(30000, 9000, n), 800, 45000), 0)

    # --- event times, then the state of every shipment as seen at the snapshot moment
    snapshot = pd.Timestamp(cfg.snapshot_at)
    all_tenders = pd.concat(tender_rows, ignore_index=True)
    first_offer = all_tenders.groupby("shipment_idx")["offered_at"].min().reindex(range(n)).to_numpy()
    last_offer = all_tenders.groupby("shipment_idx")["offered_at"].max().reindex(range(n)).to_numpy()
    shipper_cancel = (accepted_carrier >= 0) & (rng.random(n) < 0.025)
    cancel_time = np.full(n, np.datetime64("NaT"), dtype="datetime64[ns]")
    cancel_time[withdrawn] = (first_offer + pd.to_timedelta(rng.uniform(0.5, 3.0, n), unit="h").to_numpy())[withdrawn]
    cancel_time[no_capacity] = (last_offer + pd.to_timedelta(4.0, unit="h").to_numpy())[no_capacity]
    frac = rng.uniform(0.1, 0.9, n)
    sc_time = accepted_at + (promised_pickup.to_numpy() - accepted_at) * frac
    cancel_time[shipper_cancel] = sc_time[shipper_cancel]
    will_cancel = withdrawn | no_capacity | shipper_cancel
    S = snapshot.to_datetime64()
    pickup_np, delivery_np = actual_pickup.to_numpy(), actual_delivery.to_numpy()
    cancelled = will_cancel & (cancel_time <= S)
    completed = ~will_cancel & (delivery_np <= S)
    in_transit = ~will_cancel & ~completed & (pickup_np <= S)
    status = np.select([cancelled, completed, in_transit], ["CANCELLED", "COMPLETED", "IN_TRANSIT"], "BOOKED")
    accepted_by_snapshot = (accepted_carrier >= 0) & (accepted_at <= S)
    has_carrier = accepted_by_snapshot & ~withdrawn
    picked_up = completed | in_transit
    has_cost = picked_up | ((status == "BOOKED") & has_carrier)  # quoted cost known once a carrier accepted

    upd = np.select(
        [completed, in_transit, cancelled, has_carrier],
        [delivery_np + pd.to_timedelta(rng.uniform(0.1, 2.0, n), unit="h").to_numpy(),
         pickup_np + pd.to_timedelta(0.5, unit="h").to_numpy(),
         cancel_time,
         accepted_at],
        default=booked_at.values,
    )
    updated_at = pd.Series(upd).clip(upper=snapshot)

    shipments = pd.DataFrame({
        "shipment_id": shipment_id,
        "lane_id": lanes["lane_id"].to_numpy()[lane_idx],
        "carrier_id": np.where(has_carrier, carriers["carrier_id"].to_numpy()[c], None),
        "booked_at": booked_at.floor("s"),
        "promised_pickup_at": promised_pickup.dt.floor("s").to_numpy(),
        "promised_delivery_at": promised_delivery.dt.floor("s").to_numpy(),
        "actual_pickup_at": pd.Series(actual_pickup.dt.floor("s")).where(picked_up).to_numpy(),
        "actual_delivery_at": pd.Series(actual_delivery.dt.floor("s")).where(completed).to_numpy(),
        "status": status,
        "cost_usd": np.where(has_cost, cost, np.nan),
        "weight_lbs": weight,
        "updated_at": updated_at.dt.floor("s").to_numpy(),
    })

    # tender attempts that had not been offered yet at the snapshot are not in the extract
    tender_rows = [all_tenders[all_tenders["offered_at"] <= S]]
    tenders = tender_rows[0].sort_values(["shipment_idx", "attempt_number"])
    tenders = pd.DataFrame({
        "tender_id": [f"TND{i:08d}" for i in range(1, len(tenders) + 1)],
        "shipment_id": shipment_id[tenders["shipment_idx"].to_numpy()],
        "carrier_id": carriers["carrier_id"].to_numpy()[tenders["carrier_idx"].to_numpy()],
        "attempt_number": tenders["attempt_number"].to_numpy(),
        "offered_at": pd.to_datetime(tenders["offered_at"].to_numpy()).floor("s"),
        "status": tenders["status"].to_numpy(),
    })
    return GeneratedData(lanes, carriers, shipments, tenders)


# --------------------------------------------------------------------------- raw extract + error injection
def _to_raw_strings(df: pd.DataFrame) -> pd.DataFrame:
    out = pd.DataFrame(index=df.index)
    for col in df.columns:
        s = df[col]
        if pd.api.types.is_datetime64_any_dtype(s):
            out[col] = s.dt.strftime(TS_FMT).fillna("")
        elif pd.api.types.is_float_dtype(s):
            out[col] = s.map(lambda v: "" if pd.isna(v) else f"{v:.2f}".rstrip("0").rstrip("."))
        else:
            out[col] = s.map(lambda v: "" if v is None or (isinstance(v, float) and np.isnan(v)) else str(v))
    return out


def inject_errors(
    shipments: pd.DataFrame, tenders: pd.DataFrame, rates: dict[str, float], rng: np.random.Generator
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Inject controlled errors into raw string frames. Returns (raw_shipments, raw_tenders, manifest)."""
    ship = shipments.copy()
    tend = tenders.copy()
    manifest: list[dict] = []
    n = len(ship)
    available = np.ones(n, dtype=bool)  # each corrupted row receives exactly one injected error

    def take(rate: float, eligible: np.ndarray) -> np.ndarray:
        pool = np.nonzero(available & eligible)[0]
        k = min(len(pool), int(round(rate * n)))
        picked = rng.choice(pool, size=k, replace=False) if k else np.array([], dtype=int)
        available[picked] = False
        return picked

    def log(table, key, error_type, column, before, after):
        manifest.append({"table_name": table, "record_key": key, "error_type": error_type, "column": column,
                         "original_value": before, "injected_value": after})

    everything = np.ones(n, dtype=bool)
    completed = (ship["status"] == "COMPLETED").to_numpy()

    for i in take(rates.get("shipment_missing_required", 0), everything):
        col = rng.choice(["lane_id", "booked_at", "status"])
        log("shipments", ship.at[i, "shipment_id"], "missing_required", col, ship.at[i, col], "")
        ship.at[i, col] = ""
    bad_ts = ["2024-13-45 25:61:00", "not_a_date", "31/02/2025 10:00", "2025-02-30 08:00:00"]
    for i in take(rates.get("shipment_invalid_timestamp", 0), everything):
        col = rng.choice(["booked_at", "promised_delivery_at"])
        val = str(rng.choice(bad_ts))
        log("shipments", ship.at[i, "shipment_id"], "invalid_timestamp", col, ship.at[i, col], val)
        ship.at[i, col] = val
    for i in take(rates.get("shipment_chronology", 0), completed):
        pickup = pd.Timestamp(ship.at[i, "actual_pickup_at"])
        val = (pickup - pd.Timedelta(hours=float(rng.uniform(1, 24)))).strftime(TS_FMT)
        log("shipments", ship.at[i, "shipment_id"], "delivery_before_pickup", "actual_delivery_at",
            ship.at[i, "actual_delivery_at"], val)
        ship.at[i, "actual_delivery_at"] = val
    for i in take(rates.get("shipment_invalid_cost", 0), completed):
        val = str(rng.choice(["-125.50", "0", "987654.32", "abc"]))
        log("shipments", ship.at[i, "shipment_id"], "invalid_cost", "cost_usd", ship.at[i, "cost_usd"], val)
        ship.at[i, "cost_usd"] = val
    for i in take(rates.get("shipment_unknown_lane", 0), everything):
        log("shipments", ship.at[i, "shipment_id"], "unknown_lane", "lane_id", ship.at[i, "lane_id"], "LN99")
        ship.at[i, "lane_id"] = "LN99"
    dup_idx = take(rates.get("shipment_exact_duplicate", 0), everything)
    for i in dup_idx:
        log("shipments", ship.at[i, "shipment_id"], "exact_duplicate", None, None, None)
    ship = pd.concat([ship, ship.loc[dup_idx]]).sort_values("shipment_id", kind="stable").reset_index(drop=True)

    # tenders
    m = len(tend)
    t_avail = np.ones(m, dtype=bool)

    def take_t(rate: float) -> np.ndarray:
        pool = np.nonzero(t_avail)[0]
        k = min(len(pool), int(round(rate * m)))
        picked = rng.choice(pool, size=k, replace=False) if k else np.array([], dtype=int)
        t_avail[picked] = False
        return picked

    for i in take_t(rates.get("tender_invalid_status", 0)):
        val = str(rng.choice(["ACEPTED", "PENDING", ""]))
        log("tender_attempts", tend.at[i, "tender_id"], "invalid_status", "status", tend.at[i, "status"], val)
        tend.at[i, "status"] = val
    orphan_src = take_t(rates.get("tender_orphan", 0))
    orphans = tend.loc[orphan_src].copy()
    orphans["shipment_id"] = [f"SHP9{rng.integers(0, 10**6):06d}" for _ in range(len(orphans))]
    orphans["tender_id"] = [f"TNDX{j:07d}" for j in range(1, len(orphans) + 1)]
    orphans["attempt_number"] = "1"
    for _, row in orphans.iterrows():
        log("tender_attempts", row["tender_id"], "orphan_shipment", "shipment_id", None, row["shipment_id"])
    t_dup = take_t(rates.get("tender_exact_duplicate", 0))
    for i in t_dup:
        log("tender_attempts", tend.at[i, "tender_id"], "exact_duplicate", None, None, None)
    tend = pd.concat([tend, tend.loc[t_dup], orphans]).sort_values("tender_id", kind="stable").reset_index(drop=True)
    return ship, tend, pd.DataFrame(manifest)


def write_raw_extract(cfg: Config, out_dir: Path | None = None) -> dict:
    """Generate the clean world, inject errors and write the raw CSV extract plus verification files."""
    out_dir = out_dir or cfg.path("raw_dir")
    out_dir.mkdir(parents=True, exist_ok=True)
    data = generate_clean(cfg)
    rng = np.random.default_rng(cfg.seed + 1)
    raw_ship, raw_tend, manifest = inject_errors(
        _to_raw_strings(data.shipments), _to_raw_strings(data.tenders), cfg.errors, rng
    )
    _to_raw_strings(data.lanes).to_csv(out_dir / "lanes.csv", index=False, columns=RAW_COLUMNS["lanes"])
    _to_raw_strings(data.carriers).to_csv(out_dir / "carriers.csv", index=False, columns=RAW_COLUMNS["carriers"])
    raw_ship.to_csv(out_dir / "shipments.csv", index=False, columns=RAW_COLUMNS["shipments"])
    raw_tend.to_csv(out_dir / "tender_attempts.csv", index=False, columns=RAW_COLUMNS["tender_attempts"])

    ver = out_dir / VERIFICATION_DIR
    ver.mkdir(exist_ok=True)
    manifest.to_csv(ver / "error_manifest.csv", index=False)
    summary = {
        "synthetic": True,
        "seed": cfg.seed,
        "start_date": str(cfg.start_date),
        "end_date": str(cfg.end_date),
        "snapshot_at": str(cfg.snapshot_at),
        "unique_shipments_generated": int(len(data.shipments)),
        "tender_attempts_generated": int(len(data.tenders)),
        "raw_shipment_rows": int(len(raw_ship)),
        "raw_tender_rows": int(len(raw_tend)),
        "lanes": int(len(data.lanes)),
        "carriers": int(len(data.carriers)),
        "status_counts_clean": data.shipments["status"].value_counts().to_dict(),
        "tender_status_counts_clean": data.tenders["status"].value_counts().to_dict(),
        "injected_errors": manifest.groupby(["table_name", "error_type"]).size().rename("n").reset_index()
        .to_dict(orient="records") if len(manifest) else [],
    }
    (ver / "generation_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    (ver / "README.txt").write_text(
        "Verification-only files. The ETL, marts and forecasting never read this folder.\n"
        "error_manifest.csv lists every error injected into the raw extract.\n"
    )
    return summary
