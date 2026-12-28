-- rpt_shipments: one row per clean shipment, enriched with lane/carrier attributes and KPI eligibility flags.
-- Grain: shipment_id. Source: fct_shipment, dim_lane, dim_carrier.
-- Flags are 0/1 integers (portable across SQLite/PostgreSQL). KPI definitions: docs/kpi_definitions.md
--   is_volume_eligible  status <> 'CANCELLED'                                     (date basis: booked_date)
--   is_valid_completed  COMPLETED with both actual timestamps and delivery >= pickup (date basis: delivered_date)
--   is_otd_eligible     valid completed with a promised delivery timestamp
--   is_on_time          otd eligible and actual_delivery_at <= promised_delivery_at
--   is_cpm_eligible     valid completed with cost_usd > 0 and distance_miles > 0
WITH base AS (
    SELECT
        s.shipment_id, s.lane_id, l.origin_city, l.origin_state, l.destination_city, l.destination_state,
        l.origin_city || ', ' || l.origin_state || ' -> ' || l.destination_city || ', ' || l.destination_state AS lane_name,
        l.distance_miles, s.carrier_id, c.carrier_name, c.carrier_type, s.status,
        s.booked_at, s.promised_pickup_at, s.promised_delivery_at, s.actual_pickup_at, s.actual_delivery_at,
        s.cost_usd, s.weight_lbs, s.updated_at,
        CASE WHEN s.status = 'COMPLETED' AND s.actual_pickup_at IS NOT NULL AND s.actual_delivery_at IS NOT NULL
                  AND s.actual_delivery_at >= s.actual_pickup_at THEN 1 ELSE 0 END AS is_valid_completed
    FROM fct_shipment s
    JOIN dim_lane l ON l.lane_id = s.lane_id
    LEFT JOIN dim_carrier c ON c.carrier_id = s.carrier_id
)
SELECT
    b.*,
    {{ to_date(b.booked_at) }} AS booked_date,
    {{ week_start(b.booked_at) }} AS booked_week,
    {{ to_date(b.actual_delivery_at) }} AS delivered_date,
    {{ week_start(b.actual_delivery_at) }} AS delivered_week,
    CASE WHEN b.status <> 'CANCELLED' THEN 1 ELSE 0 END AS is_volume_eligible,
    CASE WHEN b.is_valid_completed = 1 AND b.promised_delivery_at IS NOT NULL THEN 1 ELSE 0 END AS is_otd_eligible,
    CASE WHEN b.is_valid_completed = 1 AND b.promised_delivery_at IS NOT NULL
              AND b.actual_delivery_at <= b.promised_delivery_at THEN 1 ELSE 0 END AS is_on_time,
    CASE WHEN b.is_valid_completed = 1 THEN {{ hours_between(b.actual_pickup_at, b.actual_delivery_at) }} END AS transit_hours,
    CASE WHEN b.is_valid_completed = 1 AND b.promised_delivery_at IS NOT NULL
         THEN {{ hours_between(b.promised_delivery_at, b.actual_delivery_at) }} END AS delivery_delay_hours,
    CASE WHEN b.actual_pickup_at IS NOT NULL
         THEN {{ hours_between(b.promised_pickup_at, b.actual_pickup_at) }} END AS pickup_delay_hours,
    CASE WHEN b.is_valid_completed = 1 AND b.cost_usd > 0 AND b.distance_miles > 0 THEN 1 ELSE 0 END AS is_cpm_eligible
FROM base b
