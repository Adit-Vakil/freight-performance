"""The five KPIs, computed from the reporting marts.

Eligibility is decided once, in SQL (flags in rpt_shipments / rpt_tender_attempts). These functions only
(1) restrict to the KPI's own date basis and (2) aggregate numerator / denominator. Dashboard filters (lane,
carrier, status) narrow the population *before* these functions run; they never change a KPI's definition.
If a filter leaves no eligible rows the KPI returns value=None with an explanatory note rather than 0.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date

import pandas as pd

KPI_DEFINITIONS = {
    "shipment_volume": {
        "label": "Shipment volume",
        "date_basis": "booked_at (booking date)",
        "numerator": "count of shipments with status <> CANCELLED",
        "denominator": "n/a (count)",
        "exclusions": "cancelled shipments; quarantined records never reach the clean tables",
        "nulls": "booked_at is required, so no shipment is dropped for a null date",
    },
    "on_time_delivery_rate": {
        "label": "On-time delivery rate",
        "date_basis": "actual_delivery_at (delivery date)",
        "numerator": "eligible shipments with actual_delivery_at <= promised_delivery_at",
        "denominator": "COMPLETED shipments with actual pickup, actual delivery >= pickup, and a promised delivery",
        "exclusions": "BOOKED, IN_TRANSIT and CANCELLED shipments (outcome unknown or not applicable)",
        "nulls": "rows missing either actual timestamp or the promise are not eligible (not counted as late)",
    },
    "average_transit_hours": {
        "label": "Average transit time (hours)",
        "date_basis": "actual_delivery_at (delivery date)",
        "numerator": "sum of (actual_delivery_at - actual_pickup_at) in hours",
        "denominator": "count of valid completed shipments",
        "exclusions": "anything not COMPLETED; completed rows with missing or out-of-order actual timestamps",
        "nulls": "in-transit shipments are excluded, never treated as zero or as 'transit so far'",
    },
    "cost_per_mile": {
        "label": "Cost per mile (USD)",
        "date_basis": "actual_delivery_at (delivery date)",
        "numerator": "sum of cost_usd over eligible shipments",
        "denominator": "sum of lane distance_miles over the same shipments (weighted, not a mean of ratios)",
        "exclusions": "anything not valid COMPLETED; cost <= 0 or missing; distance <= 0",
        "nulls": "missing cost removes the shipment from numerator AND denominator",
    },
    "tender_acceptance_rate": {
        "label": "Tender acceptance rate",
        "date_basis": "offered_at (tender offer date)",
        "numerator": "tender attempts with status ACCEPTED",
        "denominator": "tender attempts with status ACCEPTED, REJECTED or EXPIRED (every attempt counts)",
        "exclusions": "WITHDRAWN attempts (shipper pulled the load before the carrier could respond)",
        "nulls": "offered_at and status are required; invalid statuses are quarantined upstream",
    },
}


@dataclass(frozen=True)
class KpiResult:
    key: str
    label: str
    value: float | None
    numerator: float | None
    denominator: float | None
    eligible_rows: int
    date_basis: str
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _in_period(s: pd.Series, start: date | None, end: date | None) -> pd.Series:
    """Inclusive calendar-date filter. Missing dates are never in the period."""
    d = pd.to_datetime(s).dt.normalize()
    mask = d.notna()
    if start is not None:
        mask &= d >= pd.Timestamp(start)
    if end is not None:
        mask &= d <= pd.Timestamp(end)
    return mask


def _result(key: str, num: float, den: float, n: int, ratio: bool = True) -> KpiResult:
    meta = KPI_DEFINITIONS[key]
    if ratio:
        value = (num / den) if den else None
        note = "" if den else "No eligible records for the current filters."
    else:
        value, note = num, ""
    return KpiResult(key, meta["label"], value, num, den if ratio else None, n, meta["date_basis"], note)


def shipment_volume(shipments: pd.DataFrame, start: date | None = None, end: date | None = None) -> KpiResult:
    """Non-cancelled shipments booked in [start, end]."""
    m = _in_period(shipments["booked_at"], start, end) & (shipments["is_volume_eligible"] == 1)
    return _result("shipment_volume", float(m.sum()), 0.0, int(m.sum()), ratio=False)


def on_time_delivery_rate(shipments: pd.DataFrame, start: date | None = None, end: date | None = None) -> KpiResult:
    """On-time eligible completed deliveries / eligible completed deliveries, by delivery date."""
    m = _in_period(shipments["actual_delivery_at"], start, end) & (shipments["is_otd_eligible"] == 1)
    num = float(shipments.loc[m, "is_on_time"].sum())
    return _result("on_time_delivery_rate", num, float(m.sum()), int(m.sum()))


def average_transit_hours(shipments: pd.DataFrame, start: date | None = None, end: date | None = None) -> KpiResult:
    """Mean of (actual delivery - actual pickup) hours over valid completed shipments, by delivery date."""
    m = _in_period(shipments["actual_delivery_at"], start, end) & (shipments["is_valid_completed"] == 1)
    num = float(shipments.loc[m, "transit_hours"].sum())
    return _result("average_transit_hours", num, float(m.sum()), int(m.sum()))


def cost_per_mile(shipments: pd.DataFrame, start: date | None = None, end: date | None = None) -> KpiResult:
    """Total eligible cost / total eligible miles (distance-weighted), by delivery date."""
    m = _in_period(shipments["actual_delivery_at"], start, end) & (shipments["is_cpm_eligible"] == 1)
    num = float(shipments.loc[m, "cost_usd"].sum())
    den = float(shipments.loc[m, "distance_miles"].sum())
    return _result("cost_per_mile", num, den, int(m.sum()))


def tender_acceptance_rate(tenders: pd.DataFrame, start: date | None = None, end: date | None = None) -> KpiResult:
    """Accepted attempts / eligible attempts (ACCEPTED+REJECTED+EXPIRED), by offer date."""
    m = _in_period(tenders["offered_at"], start, end) & (tenders["is_eligible"] == 1)
    num = float(tenders.loc[m, "is_accepted"].sum())
    return _result("tender_acceptance_rate", num, float(m.sum()), int(m.sum()))


def compute_all(shipments: pd.DataFrame, tenders: pd.DataFrame, start: date | None = None,
                end: date | None = None) -> list[KpiResult]:
    return [
        shipment_volume(shipments, start, end),
        on_time_delivery_rate(shipments, start, end),
        average_transit_hours(shipments, start, end),
        cost_per_mile(shipments, start, end),
        tender_acceptance_rate(tenders, start, end),
    ]


def apply_filters(df: pd.DataFrame, lanes=None, carriers=None, statuses=None,
                  status_col: str = "status") -> pd.DataFrame:
    """Restrict the population. Empty/None selections mean 'all'. Never alters eligibility flags."""
    m = pd.Series(True, index=df.index)
    if lanes:
        m &= df["lane_id"].isin(lanes)
    if carriers:
        m &= df["carrier_id"].isin(carriers)
    if statuses:
        m &= df[status_col].isin(statuses)
    return df.loc[m]


def weekly_summary(shipments: pd.DataFrame, start: date | None = None, end: date | None = None) -> pd.DataFrame:
    """Weekly series: volume on booking week; OTD, transit and CPM on delivery week (re-aggregated components)."""
    s = shipments
    b = s[_in_period(s["booked_at"], start, end)]
    vol = b.groupby("booked_week")["is_volume_eligible"].sum().rename("shipment_volume")
    d = s[_in_period(s["actual_delivery_at"], start, end)]
    g = d.groupby("delivered_week")
    comp = pd.DataFrame({
        "otd_eligible": g["is_otd_eligible"].sum(),
        "on_time": g["is_on_time"].sum(),
        "completed": g["is_valid_completed"].sum(),
        "transit_hours_sum": g["transit_hours"].sum(),
        "cpm_cost": d[d["is_cpm_eligible"] == 1].groupby("delivered_week")["cost_usd"].sum(),
        "cpm_miles": d[d["is_cpm_eligible"] == 1].groupby("delivered_week")["distance_miles"].sum(),
    })
    out = pd.concat([vol, comp], axis=1).fillna(0)
    out.index.name = "week_start"
    out["on_time_rate"] = out["on_time"] / out["otd_eligible"].where(out["otd_eligible"] > 0)
    out["avg_transit_hours"] = out["transit_hours_sum"] / out["completed"].where(out["completed"] > 0)
    out["cost_per_mile"] = out["cpm_cost"] / out["cpm_miles"].where(out["cpm_miles"] > 0)
    return out.reset_index().sort_values("week_start")


def group_summary(shipments: pd.DataFrame, tenders: pd.DataFrame, by: str, start: date | None = None,
                  end: date | None = None) -> pd.DataFrame:
    """All five KPIs per lane or per carrier, each on its own date basis and eligibility rule."""
    keys = sorted(set(shipments[by].dropna()) | set(tenders[by].dropna()))
    rows = []
    for k in keys:
        res = compute_all(shipments[shipments[by] == k], tenders[tenders[by] == k], start, end)
        row = {by: k}
        for r in res:
            row[r.key] = r.value
            row[f"{r.key}_n"] = r.eligible_rows
        rows.append(row)
    return pd.DataFrame(rows)
