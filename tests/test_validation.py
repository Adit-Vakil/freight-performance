"""Validation and quarantine rules on hand-made raw rows."""

import pandas as pd

from conftest import SHIPMENTS, TENDERS
from freight.validation import validate_shipments, validate_tenders

LANES, CARRIERS = {"L1", "L2"}, {"C1", "C2"}


def frame(rows):
    df = pd.DataFrame(rows)
    df["source_row_number"] = range(2, len(df) + 2)
    return df


def reasons_for(result, key):
    rej = result.rejected
    return set(";".join(rej.loc[rej["shipment_id"] == key, "reasons"]).split(";"))


def test_valid_fixture_passes_including_in_transit_and_booked():
    res = validate_shipments(frame(SHIPMENTS), LANES, CARRIERS)
    assert res.rejected.empty
    assert set(res.clean["status"]) == {"COMPLETED", "IN_TRANSIT", "CANCELLED", "BOOKED"}
    s4 = res.clean.set_index("shipment_id").loc["S4"]
    assert pd.isna(s4["actual_delivery_at"])  # incomplete but valid


def test_each_defect_gets_an_understandable_reason():
    bad = []
    base = SHIPMENTS[0]
    cases = {
        "M1": ({"lane_id": ""}, "missing_required:lane_id"),
        "M2": ({"booked_at": "not_a_date"}, "invalid_timestamp:booked_at"),
        "M3": ({"actual_delivery_at": "2024-01-02 07:00:00"}, "chronology:delivery_before_pickup"),
        "M4": ({"cost_usd": "-5"}, "invalid_cost:non_positive"),
        "M5": ({"cost_usd": "999999"}, "invalid_cost:above_max"),
        "M6": ({"cost_usd": "abc"}, "invalid_cost:not_numeric"),
        "M7": ({"lane_id": "L99"}, "unknown_lane_id"),
        "M8": ({"carrier_id": "C99"}, "unknown_carrier_id"),
        "M9": ({"status": "LOST"}, "invalid_status"),
        "M10": ({"actual_delivery_at": ""}, "missing_required:actual_delivery_at"),  # COMPLETED needs delivery
        "M11": ({"promised_pickup_at": "2023-12-31 08:00:00"}, "chronology:promised_pickup_before_booking"),
    }
    for key, (change, _) in cases.items():
        bad.append({**base, "shipment_id": key, **change})
    res = validate_shipments(frame(bad), LANES, CARRIERS)
    assert res.clean.empty
    for key, (_, reason) in cases.items():
        assert reason in reasons_for(res, key), key
    assert res.stats["rejected"] == len(cases)


def test_operational_lateness_is_not_an_error():
    very_late = {**SHIPMENTS[0], "shipment_id": "LATE", "actual_delivery_at": "2024-01-09 19:00:00",
                 "updated_at": "2024-01-09 20:00:00"}
    res = validate_shipments(frame([very_late]), LANES, CARRIERS)
    assert res.rejected.empty and len(res.clean) == 1


def test_status_conflicts():
    transit_with_delivery = {**SHIPMENTS[3], "shipment_id": "X1", "actual_delivery_at": "2024-01-05 08:00:00"}
    cancelled_with_pickup = {**SHIPMENTS[4], "shipment_id": "X2", "actual_pickup_at": "2024-01-04 08:00:00"}
    res = validate_shipments(frame([transit_with_delivery, cancelled_with_pickup]), LANES, CARRIERS)
    assert "status_conflict:in_transit_has_delivery" in reasons_for(res, "X1")
    assert "status_conflict:not_picked_up_has_actuals" in reasons_for(res, "X2")


def test_exact_duplicates_removed_and_versions_resolved():
    s4_done = {**SHIPMENTS[3], "status": "COMPLETED", "actual_delivery_at": "2024-01-05 07:00:00",
               "updated_at": "2024-01-05 07:30:00"}
    conflict_a = {**SHIPMENTS[0], "shipment_id": "C", "cost_usd": "300"}
    conflict_b = {**SHIPMENTS[0], "shipment_id": "C", "cost_usd": "350"}  # same updated_at, different content
    rows = [SHIPMENTS[0], SHIPMENTS[0], SHIPMENTS[3], s4_done, conflict_a, conflict_b]
    res = validate_shipments(frame(rows), LANES, CARRIERS)
    assert res.stats["exact_duplicates"] == 1
    assert res.stats["superseded"] == 1
    s4 = res.clean.set_index("shipment_id").loc["S4"]
    assert s4["status"] == "COMPLETED"  # newer updated_at wins
    assert "C" not in set(res.clean["shipment_id"])
    assert reasons_for(res, "C") == {"conflicting_duplicate_key"}
    st = res.stats
    assert st["received"] == st["exact_duplicates"] + st["superseded"] + st["rejected"] + st["accepted"]


def test_tender_rules_distinguish_orphans_from_cascade():
    booked = pd.to_datetime(pd.Series({s["shipment_id"]: s["booked_at"] for s in SHIPMENTS if s["shipment_id"] != "S2"}))
    rows = TENDERS + [
        {**TENDERS[0], "tender_id": "TX1", "shipment_id": "NOPE", "attempt_number": "1"},
        {**TENDERS[0], "tender_id": "TX2", "attempt_number": "3", "status": "ACEPTED"},
        {**TENDERS[0], "tender_id": "TX3", "attempt_number": "4", "offered_at": "2023-12-01 00:00:00"},
        {**TENDERS[0], "tender_id": "TX4"},  # same (shipment, attempt) as T1 under another id
    ]
    res = validate_tenders(frame(rows), CARRIERS, booked, rejected_shipment_ids={"S2"})
    rej = res.rejected.set_index("tender_id")["reasons"]
    assert rej["T3"] == "parent_shipment_rejected"  # S2 was quarantined upstream
    assert rej["TX1"] == "unknown_shipment_id"
    assert "invalid_status" in rej["TX2"]
    assert "chronology:offered_before_booking" in rej["TX3"]
    assert "duplicate_shipment_attempt" in rej["TX4"] and "duplicate_shipment_attempt" in rej["T1"]
    assert "T7" in set(res.clean["tender_id"])  # WITHDRAWN is a valid status
