-- rpt_carrier_performance: carrier x calendar week. Same component columns and date bases as rpt_lane_weekly,
-- plus tender acceptance components on offered_week. Shipments with no carrier (never accepted) are excluded.
WITH booked AS (
    SELECT carrier_id, booked_week AS week_start, SUM(is_volume_eligible) AS shipments_booked
    FROM rpt_shipments WHERE carrier_id IS NOT NULL GROUP BY carrier_id, booked_week
),
delivered AS (
    SELECT carrier_id, delivered_week AS week_start,
           SUM(is_valid_completed) AS deliveries_completed,
           SUM(is_otd_eligible) AS otd_eligible,
           SUM(is_on_time) AS on_time_deliveries,
           SUM(CASE WHEN is_valid_completed = 1 THEN transit_hours ELSE 0 END) AS transit_hours_sum,
           SUM(CASE WHEN is_cpm_eligible = 1 THEN cost_usd ELSE 0 END) AS cpm_cost_sum,
           SUM(CASE WHEN is_cpm_eligible = 1 THEN distance_miles ELSE 0 END) AS cpm_miles_sum
    FROM rpt_shipments WHERE carrier_id IS NOT NULL AND delivered_week IS NOT NULL
    GROUP BY carrier_id, delivered_week
),
tenders AS (
    SELECT carrier_id, offered_week AS week_start,
           SUM(is_eligible) AS tenders_eligible, SUM(is_accepted) AS tenders_accepted
    FROM rpt_tender_attempts GROUP BY carrier_id, offered_week
)
SELECT
    c.carrier_id, c.carrier_name, c.carrier_type, w.week_start, w.in_booking_window,
    COALESCE(b.shipments_booked, 0) AS shipments_booked,
    COALESCE(d.deliveries_completed, 0) AS deliveries_completed,
    COALESCE(d.otd_eligible, 0) AS otd_eligible,
    COALESCE(d.on_time_deliveries, 0) AS on_time_deliveries,
    COALESCE(d.transit_hours_sum, 0) AS transit_hours_sum,
    COALESCE(d.cpm_cost_sum, 0) AS cpm_cost_sum,
    COALESCE(d.cpm_miles_sum, 0) AS cpm_miles_sum,
    COALESCE(t.tenders_eligible, 0) AS tenders_eligible,
    COALESCE(t.tenders_accepted, 0) AS tenders_accepted,
    1.0 * d.on_time_deliveries / NULLIF(d.otd_eligible, 0) AS on_time_rate,
    1.0 * d.cpm_cost_sum / NULLIF(d.cpm_miles_sum, 0) AS cost_per_mile,
    1.0 * t.tenders_accepted / NULLIF(t.tenders_eligible, 0) AS tender_acceptance_rate
FROM dim_carrier c
CROSS JOIN dim_week w
LEFT JOIN booked b ON b.carrier_id = c.carrier_id AND b.week_start = w.week_start
LEFT JOIN delivered d ON d.carrier_id = c.carrier_id AND d.week_start = w.week_start
LEFT JOIN tenders t ON t.carrier_id = c.carrier_id AND t.week_start = w.week_start
