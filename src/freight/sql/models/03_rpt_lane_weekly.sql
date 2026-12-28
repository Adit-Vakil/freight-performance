-- rpt_lane_weekly: lane x calendar week (Monday start). Every lane has a row for every week in dim_week.
-- Mixed date bases, by design and named explicitly:
--   shipments_booked / shipments_cancelled          -> booked_week
--   deliveries_* / transit_* / cpm_*                -> delivered_week
-- Rates are ratios of the summed numerators/denominators (NULL when the denominator is 0), so any roll-up
-- must re-aggregate the components, never average the weekly rates.
WITH booked AS (
    SELECT lane_id, booked_week AS week_start,
           SUM(is_volume_eligible) AS shipments_booked,
           SUM(CASE WHEN status = 'CANCELLED' THEN 1 ELSE 0 END) AS shipments_cancelled
    FROM rpt_shipments GROUP BY lane_id, booked_week
),
delivered AS (
    SELECT lane_id, delivered_week AS week_start,
           SUM(is_valid_completed) AS deliveries_completed,
           SUM(is_otd_eligible) AS otd_eligible,
           SUM(is_on_time) AS on_time_deliveries,
           SUM(CASE WHEN is_valid_completed = 1 THEN transit_hours ELSE 0 END) AS transit_hours_sum,
           SUM(CASE WHEN is_cpm_eligible = 1 THEN cost_usd ELSE 0 END) AS cpm_cost_sum,
           SUM(CASE WHEN is_cpm_eligible = 1 THEN distance_miles ELSE 0 END) AS cpm_miles_sum,
           SUM(is_cpm_eligible) AS cpm_eligible
    FROM rpt_shipments WHERE delivered_week IS NOT NULL GROUP BY lane_id, delivered_week
)
SELECT
    l.lane_id, w.week_start, w.in_booking_window, w.is_complete_week,
    COALESCE(b.shipments_booked, 0) AS shipments_booked,
    COALESCE(b.shipments_cancelled, 0) AS shipments_cancelled,
    COALESCE(d.deliveries_completed, 0) AS deliveries_completed,
    COALESCE(d.otd_eligible, 0) AS otd_eligible,
    COALESCE(d.on_time_deliveries, 0) AS on_time_deliveries,
    COALESCE(d.transit_hours_sum, 0) AS transit_hours_sum,
    COALESCE(d.cpm_cost_sum, 0) AS cpm_cost_sum,
    COALESCE(d.cpm_miles_sum, 0) AS cpm_miles_sum,
    COALESCE(d.cpm_eligible, 0) AS cpm_eligible,
    1.0 * d.on_time_deliveries / NULLIF(d.otd_eligible, 0) AS on_time_rate,
    1.0 * d.transit_hours_sum / NULLIF(d.deliveries_completed, 0) AS avg_transit_hours,
    1.0 * d.cpm_cost_sum / NULLIF(d.cpm_miles_sum, 0) AS cost_per_mile
FROM dim_lane l
CROSS JOIN dim_week w
LEFT JOIN booked b ON b.lane_id = l.lane_id AND b.week_start = w.week_start
LEFT JOIN delivered d ON d.lane_id = l.lane_id AND d.week_start = w.week_start
