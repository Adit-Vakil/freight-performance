"""Row- and key-level validation of raw (string) records.

Each validator takes the raw string frame exactly as staged and returns a ValidationResult with
  clean     typed rows that passed every rule (one row per primary key)
  rejected  rows that failed, with a semicolon-separated list of reason codes
  stats     received / exact_duplicates / superseded / rejected / accepted counts

Reason codes are stable strings (e.g. `missing_required:lane_id`, `chronology:delivery_before_pickup`) so the
quarantine table can be grouped and explained. Operational variation (late deliveries, long transits, rejected
tenders) is *not* an error and never quarantined.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from freight.schema import RAW_COLUMNS, SHIPMENT_STATUSES, TENDER_STATUSES

TS_FMT = "%Y-%m-%d %H:%M:%S"


@dataclass
class ValidationResult:
    clean: pd.DataFrame
    rejected: pd.DataFrame  # raw columns + source_row_number + reasons
    stats: dict = field(default_factory=dict)


class _Reasons:
    """Accumulates reason codes per row with vectorised masks."""

    def __init__(self, index: pd.Index):
        self._codes: list[tuple[str, np.ndarray]] = []
        self.index = index

    def add(self, code: str, mask) -> None:
        mask = np.asarray(mask, dtype=bool)
        if mask.any():
            self._codes.append((code, mask))

    def series(self) -> pd.Series:
        out = [[] for _ in range(len(self.index))]
        for code, mask in self._codes:
            for i in np.nonzero(mask)[0]:
                out[i].append(code)
        return pd.Series([";".join(r) for r in out], index=self.index, dtype=object)


def _blank(s: pd.Series) -> pd.Series:
    return s.isna() | (s.astype(str).str.strip() == "")


def _parse_ts(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s.where(~_blank(s)), format=TS_FMT, errors="coerce")


def _parse_num(s: pd.Series) -> pd.Series:
    return pd.to_numeric(s.where(~_blank(s)), errors="coerce")


def drop_exact_duplicates(raw: pd.DataFrame, columns: list[str]) -> tuple[pd.DataFrame, int]:
    """Remove rows identical on every source column (keep the first occurrence)."""
    dup = raw.duplicated(subset=columns, keep="first")
    return raw.loc[~dup].copy(), int(dup.sum())


def _reject_frame(raw: pd.DataFrame, reasons: pd.Series) -> pd.DataFrame:
    out = raw.copy()
    out["reasons"] = reasons
    return out


def _stats(received: int, exact_dup: int, superseded: int, rejected: int, accepted: int) -> dict:
    return {"received": received, "exact_duplicates": exact_dup, "superseded": superseded,
            "rejected": rejected, "accepted": accepted}


# --------------------------------------------------------------------------- dimensions
def validate_lanes(raw: pd.DataFrame) -> ValidationResult:
    cols = RAW_COLUMNS["lanes"]
    received = len(raw)
    raw, n_dup = drop_exact_duplicates(raw, cols)
    r = _Reasons(raw.index)
    for c in cols:
        r.add(f"missing_required:{c}", _blank(raw[c]))
    dist = _parse_num(raw["distance_miles"])
    r.add("invalid_distance", ~_blank(raw["distance_miles"]) & (dist.isna() | (dist <= 0)))
    r.add("duplicate_key", raw["lane_id"].duplicated(keep=False) & ~_blank(raw["lane_id"]))
    reasons = r.series()
    ok = reasons == ""
    clean = raw.loc[ok, cols].copy()
    clean["distance_miles"] = dist[ok].astype(float)
    rej = _reject_frame(raw.loc[~ok], reasons[~ok])
    return ValidationResult(clean, rej, _stats(received, n_dup, 0, len(rej), len(clean)))


def validate_carriers(raw: pd.DataFrame) -> ValidationResult:
    cols = RAW_COLUMNS["carriers"]
    received = len(raw)
    raw, n_dup = drop_exact_duplicates(raw, cols)
    r = _Reasons(raw.index)
    for c in cols:
        r.add(f"missing_required:{c}", _blank(raw[c]))
    r.add("duplicate_key", raw["carrier_id"].duplicated(keep=False) & ~_blank(raw["carrier_id"]))
    reasons = r.series()
    ok = reasons == ""
    rej = _reject_frame(raw.loc[~ok], reasons[~ok])
    return ValidationResult(raw.loc[ok, cols].copy(), rej, _stats(received, n_dup, 0, len(rej), int(ok.sum())))


# --------------------------------------------------------------------------- shipments
SHIP_TS = ["booked_at", "promised_pickup_at", "promised_delivery_at", "actual_pickup_at", "actual_delivery_at",
           "updated_at"]
SHIP_ALWAYS_REQUIRED = ["shipment_id", "lane_id", "booked_at", "promised_pickup_at", "promised_delivery_at",
                        "status", "updated_at", "weight_lbs"]


def validate_shipments(
    raw: pd.DataFrame,
    lane_ids: set[str],
    carrier_ids: set[str],
    max_cost_usd: float = 25000,
    max_weight_lbs: float = 48000,
) -> ValidationResult:
    """Validate raw shipment rows. In-transit and booked shipments are valid without delivery data."""
    cols = RAW_COLUMNS["shipments"]
    received = len(raw)
    raw, n_dup = drop_exact_duplicates(raw, cols)
    r = _Reasons(raw.index)
    blank = {c: _blank(raw[c]) for c in cols}
    ts = {c: _parse_ts(raw[c]) for c in SHIP_TS}
    status = raw["status"].astype(str).str.strip()

    for c in SHIP_ALWAYS_REQUIRED:
        r.add(f"missing_required:{c}", blank[c])
    for c in SHIP_TS:
        r.add(f"invalid_timestamp:{c}", ~blank[c] & ts[c].isna())
    r.add("invalid_status", ~blank["status"] & ~status.isin(SHIPMENT_STATUSES))

    # status-dependent completeness: what must / must not be present for each lifecycle state
    is_completed, is_transit = status.eq("COMPLETED"), status.eq("IN_TRANSIT")
    is_booked, is_cancelled = status.eq("BOOKED"), status.eq("CANCELLED")
    for c in ["actual_pickup_at", "actual_delivery_at", "carrier_id", "cost_usd"]:
        r.add(f"missing_required:{c}", is_completed & blank[c])
    for c in ["actual_pickup_at", "carrier_id", "cost_usd"]:
        r.add(f"missing_required:{c}", is_transit & blank[c])
    r.add("status_conflict:in_transit_has_delivery", is_transit & ~blank["actual_delivery_at"])
    r.add("status_conflict:not_picked_up_has_actuals",
          (is_booked | is_cancelled) & (~blank["actual_pickup_at"] | ~blank["actual_delivery_at"]))

    cost = _parse_num(raw["cost_usd"])
    weight = _parse_num(raw["weight_lbs"])
    has_cost = ~blank["cost_usd"]
    r.add("invalid_cost:not_numeric", has_cost & cost.isna())
    r.add("invalid_cost:non_positive", has_cost & (cost <= 0))
    r.add("invalid_cost:above_max", has_cost & (cost > max_cost_usd))
    r.add("invalid_weight:not_numeric", ~blank["weight_lbs"] & weight.isna())
    r.add("invalid_weight:out_of_range", (weight <= 0) | (weight > max_weight_lbs))

    r.add("chronology:promised_pickup_before_booking", ts["promised_pickup_at"] < ts["booked_at"])
    r.add("chronology:promised_delivery_not_after_pickup", ts["promised_delivery_at"] <= ts["promised_pickup_at"])
    r.add("chronology:pickup_before_booking", ts["actual_pickup_at"] < ts["booked_at"])
    r.add("chronology:delivery_before_pickup", ts["actual_delivery_at"] < ts["actual_pickup_at"])
    r.add("chronology:updated_before_booking", ts["updated_at"] < ts["booked_at"])

    r.add("unknown_lane_id", ~blank["lane_id"] & ~raw["lane_id"].isin(lane_ids))
    r.add("unknown_carrier_id", ~blank["carrier_id"] & ~raw["carrier_id"].isin(carrier_ids))

    reasons = r.series()
    ok = reasons == ""
    typed = pd.DataFrame({
        "shipment_id": raw["shipment_id"],
        "lane_id": raw["lane_id"],
        "carrier_id": raw["carrier_id"].where(~blank["carrier_id"], None),
        **{c: ts[c] for c in SHIP_TS},
        "status": status,
        "cost_usd": cost,
        "weight_lbs": weight,
    })
    valid = typed.loc[ok]
    rejected = _reject_frame(raw.loc[~ok], reasons[~ok])

    # key-level: several valid versions of one shipment -> keep the latest updated_at
    valid, superseded, conflicts = _resolve_key_versions(valid, "shipment_id", "updated_at")
    if len(conflicts):
        conflict_raw = _reject_frame(raw.loc[conflicts.index], pd.Series("conflicting_duplicate_key",
                                                                         index=conflicts.index))
        rejected = pd.concat([rejected, conflict_raw])
    return ValidationResult(valid.reset_index(drop=True), rejected,
                            _stats(received, n_dup, superseded, len(rejected), len(valid)))


def _resolve_key_versions(df: pd.DataFrame, key: str, version_col: str | None):
    """Keep one row per key. Latest version wins; a tie between different rows is a conflict."""
    counts = df[key].map(df[key].value_counts())
    single = df[counts == 1]
    multi = df[counts > 1]
    if multi.empty:
        return df, 0, df.iloc[0:0]
    keep_rows, conflict_rows, superseded = [], [], 0
    for _, grp in multi.groupby(key, sort=False):
        if version_col is None:
            conflict_rows.append(grp)
            continue
        latest = grp[grp[version_col] == grp[version_col].max()]
        if len(latest) > 1:
            conflict_rows.append(grp)
        else:
            keep_rows.append(latest)
            superseded += len(grp) - 1
    kept = pd.concat([single, *keep_rows]) if keep_rows else single
    conflicts = pd.concat(conflict_rows) if conflict_rows else df.iloc[0:0]
    return kept, superseded, conflicts


# --------------------------------------------------------------------------- tender attempts
def validate_tenders(
    raw: pd.DataFrame,
    carrier_ids: set[str],
    shipment_booked_at: pd.Series,
    rejected_shipment_ids: set[str] | None = None,
    existing_attempt_keys: dict[tuple[str, int], str] | None = None,
) -> ValidationResult:
    """Validate tender attempts.

    shipment_booked_at: index = shipment ids known to be valid (this run's accepted rows plus rows already in
    the clean table), values = booked_at, used for referential integrity and chronology.
    """
    cols = RAW_COLUMNS["tender_attempts"]
    rejected_shipment_ids = rejected_shipment_ids or set()
    existing_attempt_keys = existing_attempt_keys or {}
    received = len(raw)
    raw, n_dup = drop_exact_duplicates(raw, cols)
    r = _Reasons(raw.index)
    blank = {c: _blank(raw[c]) for c in cols}
    for c in cols:
        r.add(f"missing_required:{c}", blank[c])
    offered = _parse_ts(raw["offered_at"])
    attempt = _parse_num(raw["attempt_number"])
    status = raw["status"].astype(str).str.strip()
    r.add("invalid_timestamp:offered_at", ~blank["offered_at"] & offered.isna())
    r.add("invalid_attempt_number", ~blank["attempt_number"] & (attempt.isna() | (attempt < 1) | (attempt % 1 != 0)))
    r.add("invalid_status", ~blank["status"] & ~status.isin(TENDER_STATUSES))
    r.add("unknown_carrier_id", ~blank["carrier_id"] & ~raw["carrier_id"].isin(carrier_ids))

    known = raw["shipment_id"].isin(shipment_booked_at.index)
    parent_rejected = raw["shipment_id"].isin(rejected_shipment_ids) & ~known
    r.add("parent_shipment_rejected", ~blank["shipment_id"] & parent_rejected)
    r.add("unknown_shipment_id", ~blank["shipment_id"] & ~known & ~parent_rejected)
    parent_booked = raw["shipment_id"].map(shipment_booked_at)
    r.add("chronology:offered_before_booking", offered < parent_booked)

    # (shipment_id, attempt_number) must be unique, within the batch and against the clean table
    pair = list(zip(raw["shipment_id"], attempt.fillna(-1).astype(int), strict=True))
    pair_s = pd.Series(pair, index=raw.index)
    in_batch_dup = pair_s.duplicated(keep=False) & ~raw["tender_id"].duplicated(keep=False)
    clash_db = pd.Series([existing_attempt_keys.get(p, tid) != tid for p, tid in zip(pair, raw["tender_id"],
                                                                                     strict=True)], index=raw.index)
    r.add("duplicate_shipment_attempt", in_batch_dup | clash_db)

    reasons = r.series()
    ok = reasons == ""
    typed = pd.DataFrame({
        "tender_id": raw["tender_id"], "shipment_id": raw["shipment_id"], "carrier_id": raw["carrier_id"],
        "attempt_number": attempt, "offered_at": offered, "status": status,
    })
    valid = typed.loc[ok]
    rejected = _reject_frame(raw.loc[~ok], reasons[~ok])
    valid, _, conflicts = _resolve_key_versions(valid, "tender_id", None)
    if len(conflicts):
        rejected = pd.concat([rejected, _reject_frame(raw.loc[conflicts.index],
                                                      pd.Series("conflicting_duplicate_key", index=conflicts.index))])
    valid = valid.assign(attempt_number=valid["attempt_number"].astype(int))
    return ValidationResult(valid.reset_index(drop=True), rejected,
                            _stats(received, n_dup, 0, len(rejected), len(valid)))
