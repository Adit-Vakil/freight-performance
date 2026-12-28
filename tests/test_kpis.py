"""KPI numerators/denominators against hand calculations on the conftest fixture (SQL marts + Python)."""

from datetime import date

import pandas as pd
import pytest

from freight import kpis
from freight.marts import read_mart

START, END = date(2024, 1, 1), date(2024, 1, 28)


@pytest.fixture
def marts(loaded):
    _, engine, _ = loaded
    return read_mart(engine, "rpt_shipments"), read_mart(engine, "rpt_tender_attempts"), engine


def test_shipment_volume_excludes_cancelled_only(marts):
    sh, _, _ = marts
    r = kpis.shipment_volume(sh, START, END)
    assert r.value == 5  # S1, S2, S3, S4 (in transit), S6 (booked); S5 cancelled excluded


def test_on_time_rate_numerator_and_denominator(marts):
    sh, _, _ = marts
    r = kpis.on_time_delivery_rate(sh, START, END)
    assert (r.numerator, r.denominator) == (2, 3)  # S1 early, S3 exactly at promise; S2 late
    assert r.value == pytest.approx(2 / 3)


def test_average_transit_excludes_in_transit(marts):
    sh, _, _ = marts
    r = kpis.average_transit_hours(sh, START, END)
    assert r.denominator == 3
    assert r.value == pytest.approx((10 + 10 + 24) / 3)


def test_cost_per_mile_is_distance_weighted(marts):
    sh, _, _ = marts
    r = kpis.cost_per_mile(sh, START, END)
    assert (r.numerator, r.denominator) == (1800, 600)
    assert r.value == pytest.approx(3.0)
    elig = sh[sh["is_cpm_eligible"] == 1]
    unweighted = (elig["cost_usd"] / elig["distance_miles"]).mean()
    assert unweighted == pytest.approx((3 + 5 + 2.5) / 3)  # 3.5: what the KPI must NOT report
    assert r.value != pytest.approx(unweighted)


def test_tender_acceptance_counts_every_attempt_and_excludes_withdrawn(marts):
    _, te, _ = marts
    assert len(te) == 8
    r = kpis.tender_acceptance_rate(te, START, END)
    assert (r.numerator, r.denominator) == (4, 7)  # T7 WITHDRAWN excluded; T1/T8 rejected, T4 expired
    # per-shipment counting would give a different (wrong) answer: 4 of 6 tendered shipments accepted
    per_shipment = te.groupby("shipment_id")["is_accepted"].max().mean()
    assert per_shipment == pytest.approx(4 / 6)


def test_date_basis_differs_per_kpi(marts):
    sh, te, _ = marts
    # Jan 1 only: S1, S2 booked that day; nothing delivered yet; T1, T2, T3 offered
    day = date(2024, 1, 1)
    assert kpis.shipment_volume(sh, day, day).value == 2
    otd = kpis.on_time_delivery_rate(sh, day, day)
    assert otd.value is None and otd.denominator == 0 and otd.note
    assert kpis.tender_acceptance_rate(te, day, day).numerator == 2


def test_filters_narrow_population_without_changing_definitions(marts):
    sh, te, _ = marts
    c1 = kpis.apply_filters(sh, carriers=["C1"])
    assert kpis.on_time_delivery_rate(c1, START, END).value == 1.0  # S1, S3
    cancelled_only = kpis.apply_filters(sh, statuses=["CANCELLED"])
    assert kpis.shipment_volume(cancelled_only, START, END).value == 0  # not redefined to count cancellations
    assert kpis.on_time_delivery_rate(cancelled_only, START, END).value is None
    t_c2 = kpis.apply_filters(te, carriers=["C2"])
    r = kpis.tender_acceptance_rate(t_c2, START, END)
    assert (r.numerator, r.denominator) == (2, 5)  # T1 R, T3 A, T4 E, T6 A, T8 R


def test_lane_weekly_mart_matches_hand_values(marts):
    _, _, engine = marts
    lw = read_mart(engine, "rpt_lane_weekly")
    w1 = lw[(lw["lane_id"] == "L1") & (lw["week_start"] == pd.Timestamp("2024-01-01"))].iloc[0]
    assert (w1.shipments_booked, w1.shipments_cancelled) == (3, 1)  # S1, S2, S6 / S5
    assert (w1.deliveries_completed, w1.on_time_deliveries, w1.otd_eligible) == (2, 1, 2)
    assert (w1.cpm_cost_sum, w1.cpm_miles_sum) == (800, 200)
    assert w1.cost_per_mile == pytest.approx(4.0)


def test_sql_marts_and_python_kpis_agree(marts):
    sh, te, engine = marts
    lw = read_mart(engine, "rpt_lane_weekly")
    assert lw["on_time_deliveries"].sum() / lw["otd_eligible"].sum() == pytest.approx(
        kpis.on_time_delivery_rate(sh).value)
    assert lw["cpm_cost_sum"].sum() / lw["cpm_miles_sum"].sum() == pytest.approx(kpis.cost_per_mile(sh).value)
    ta = read_mart(engine, "rpt_tender_acceptance")
    assert ta["attempts_accepted"].sum() / ta["attempts_eligible"].sum() == pytest.approx(
        kpis.tender_acceptance_rate(te).value)
    cp = read_mart(engine, "rpt_carrier_performance")
    assert cp["tenders_eligible"].sum() == 7


def test_weekly_demand_grid_has_explicit_zero_weeks(marts):
    _, _, engine = marts
    d = read_mart(engine, "rpt_weekly_demand")
    assert len(d) == 2 * 4  # 2 lanes x 4 weeks (Jan 1 - Jan 28)
    assert d["is_complete_week"].sum() == 8
    l2 = d[d["lane_id"] == "L2"].sort_values("week_start")
    assert l2["booked_shipments_all"].tolist() == [2, 0, 0, 0]
    l1 = d[d["lane_id"] == "L1"].sort_values("week_start")
    assert l1["booked_shipments_all"].iloc[0] == 4 and l1["booked_shipments_non_cancelled"].iloc[0] == 3
