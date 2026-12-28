-- rpt_tender_acceptance: carrier x lane x offered_week, only combinations with at least one attempt.
-- acceptance_rate = accepted / eligible (ACCEPTED + REJECTED + EXPIRED); WITHDRAWN counted separately.
-- Every attempt is its own row upstream, so a shipment tendered to three carriers contributes three attempts.
SELECT
    carrier_id, carrier_name, lane_id, offered_week AS week_start,
    COUNT(*) AS attempts_total,
    SUM(is_eligible) AS attempts_eligible,
    SUM(is_accepted) AS attempts_accepted,
    SUM(CASE WHEN status = 'REJECTED' THEN 1 ELSE 0 END) AS attempts_rejected,
    SUM(CASE WHEN status = 'EXPIRED' THEN 1 ELSE 0 END) AS attempts_expired,
    SUM(CASE WHEN status = 'WITHDRAWN' THEN 1 ELSE 0 END) AS attempts_withdrawn,
    1.0 * SUM(is_accepted) / NULLIF(SUM(is_eligible), 0) AS acceptance_rate
FROM rpt_tender_attempts
GROUP BY carrier_id, carrier_name, lane_id, offered_week
