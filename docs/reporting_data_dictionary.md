# Reporting data dictionary (`rpt_*` marts)

The marts are rebuilt by `python -m freight build-marts` from `src/freight/sql/models/` (files run in numeric
order, in one transaction). They are what the dashboard and Power BI should read. Flags are 0/1 integers.
Rates are always **ratio of sums**. When rolling up, re-aggregate the component columns and never average a
rate column.

## rpt_shipments (grain: shipment)

| Column | Description |
|---|---|
| shipment_id, lane_id, carrier_id, status | from fct_shipment |
| lane_name, origin_*, destination_*, distance_miles | from dim_lane |
| carrier_name, carrier_type | from dim_carrier (null if no carrier accepted) |
| booked_at, promised_pickup_at, promised_delivery_at, actual_pickup_at, actual_delivery_at, updated_at | timestamps (UTC) |
| cost_usd, weight_lbs | |
| booked_date, booked_week | booking date and its Monday (**volume date basis**) |
| delivered_date, delivered_week | delivery date and its Monday (**OTD / transit / CPM date basis**); null if not delivered |
| is_volume_eligible | status <> CANCELLED |
| is_valid_completed | COMPLETED, both actual timestamps present, delivery >= pickup |
| is_otd_eligible | is_valid_completed and promised_delivery_at present |
| is_on_time | is_otd_eligible and actual_delivery_at <= promised_delivery_at |
| transit_hours | actual delivery - actual pickup, hours (valid completed only, else null) |
| delivery_delay_hours | actual delivery - promised delivery, hours (negative = early) |
| pickup_delay_hours | actual pickup - promised pickup, hours (null if not picked up) |
| is_cpm_eligible | is_valid_completed and cost_usd > 0 and distance_miles > 0 |

## rpt_tender_attempts (grain: tender attempt)

| Column | Description |
|---|---|
| tender_id, shipment_id, attempt_number, carrier_id, carrier_name, status, offered_at | from fct_tender_attempt |
| lane_id, shipment_status | from the parent shipment |
| offered_date, offered_week | **tender acceptance date basis** |
| is_eligible | status in (ACCEPTED, REJECTED, EXPIRED); WITHDRAWN is excluded |
| is_accepted | status = ACCEPTED |

## rpt_lane_weekly (grain: lane x week; complete grid over dim_week)

| Column | Date basis | Description |
|---|---|---|
| lane_id, week_start, in_booking_window, is_complete_week | | |
| shipments_booked | booked_week | non-cancelled bookings |
| shipments_cancelled | booked_week | cancelled bookings |
| deliveries_completed | delivered_week | valid completed deliveries |
| otd_eligible, on_time_deliveries | delivered_week | OTD denominator / numerator |
| transit_hours_sum | delivered_week | numerator of average transit (denominator: deliveries_completed) |
| cpm_cost_sum, cpm_miles_sum, cpm_eligible | delivered_week | CPM numerator / denominator / count |
| on_time_rate, avg_transit_hours, cost_per_mile | delivered_week | convenience ratios for this one row (NULL when the denominator is 0) |

## rpt_carrier_performance (grain: carrier x week)

Same components as rpt_lane_weekly for shipments with a carrier (shipments_booked, deliveries_completed,
otd_eligible, on_time_deliveries, transit_hours_sum, cpm_cost_sum, cpm_miles_sum), plus
`tenders_eligible` and `tenders_accepted` on **offered_week**, and the ratios on_time_rate, cost_per_mile and
tender_acceptance_rate. Includes carrier_name and carrier_type.

## rpt_tender_acceptance (grain: carrier x lane x offered week, attempts > 0 only)

attempts_total, attempts_eligible, attempts_accepted, attempts_rejected, attempts_expired, attempts_withdrawn,
acceptance_rate = attempts_accepted / attempts_eligible.

## rpt_weekly_demand (grain: lane x week over the booking window; complete grid)

| Column | Description |
|---|---|
| lane_id, week_start, iso_year, iso_week | |
| is_complete_week | 0 for the partial weeks at the window edges (dropped by the forecaster) |
| booked_shipments_all | **forecast target**: all bookings, including ones later cancelled (demand as it arrives) |
| booked_shipments_non_cancelled | equals the shipment volume KPI's population |

A lane with no bookings in a week has an explicit row with 0. Zero means no demand, not missing data.

## Forecast tables

`fct_demand_forecast` (lane x week x split: actual, seasonal_naive, ridge, forecast_origin) and
`forecast_metrics` (test-period MAE / RMSE / WAPE by lane and overall). See
[data_dictionary.md](data_dictionary.md#operational-tables).
