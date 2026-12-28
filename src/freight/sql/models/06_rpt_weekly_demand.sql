-- rpt_weekly_demand: complete lane x week grid over the booking window (forecasting input).
-- A lane with no bookings in a week gets an explicit 0 (genuine zero demand), never a missing row.
--   booked_shipments_all           every booking, including ones later cancelled (forecast target: demand as
--                                  it arrives, before the cancellation outcome is known)
--   booked_shipments_non_cancelled matches the Shipment Volume KPI
-- is_complete_week = 0 marks partial weeks at the window edges; the forecaster drops them.
WITH counts AS (
    SELECT lane_id, booked_week AS week_start,
           COUNT(*) AS booked_shipments_all,
           SUM(is_volume_eligible) AS booked_shipments_non_cancelled
    FROM rpt_shipments GROUP BY lane_id, booked_week
)
SELECT
    l.lane_id, w.week_start, w.iso_year, w.iso_week, w.is_complete_week,
    COALESCE(c.booked_shipments_all, 0) AS booked_shipments_all,
    COALESCE(c.booked_shipments_non_cancelled, 0) AS booked_shipments_non_cancelled
FROM dim_lane l
CROSS JOIN dim_week w
LEFT JOIN counts c ON c.lane_id = l.lane_id AND c.week_start = w.week_start
WHERE w.in_booking_window = 1
