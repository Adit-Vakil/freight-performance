-- rpt_tender_attempts: one row per tender attempt (a shipment can have several), enriched with lane.
-- Grain: tender_id. Date basis: offered_date / offered_week.
--   is_eligible  status IN ('ACCEPTED','REJECTED','EXPIRED'). WITHDRAWN attempts (shipper pulled the load before
--                the carrier could respond) are excluded from the acceptance-rate denominator.
--   is_accepted  status = 'ACCEPTED'
SELECT
    t.tender_id, t.shipment_id, t.attempt_number, t.carrier_id, c.carrier_name, s.lane_id, s.status AS shipment_status,
    t.offered_at, t.status,
    {{ to_date(t.offered_at) }} AS offered_date,
    {{ week_start(t.offered_at) }} AS offered_week,
    CASE WHEN t.status IN ('ACCEPTED', 'REJECTED', 'EXPIRED') THEN 1 ELSE 0 END AS is_eligible,
    CASE WHEN t.status = 'ACCEPTED' THEN 1 ELSE 0 END AS is_accepted
FROM fct_tender_attempt t
JOIN fct_shipment s ON s.shipment_id = t.shipment_id
JOIN dim_carrier c ON c.carrier_id = t.carrier_id
