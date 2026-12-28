# KPI definitions

Eligibility is decided **once, in SQL**: flags in `rpt_shipments` / `rpt_tender_attempts`
(`src/freight/sql/models/01_*.sql`, `02_*.sql`). Python (`src/freight/kpis.py`) only restricts to each KPI's
date basis and sums numerators and denominators. The dashboard, Power BI DAX and the generated reports all
use the same flags. Tests with hand-calculated values: `tests/test_kpis.py`.

| # | KPI | Date basis | Numerator | Denominator | Exclusions | Null handling |
|---|---|---|---|---|---|---|
| 1 | **Shipment volume** | `booked_at` | count of shipments with `status <> 'CANCELLED'` | n/a (count) | cancelled shipments; quarantined rows never reach the clean table | `booked_at` is required, so no row drops out for a null date |
| 2 | **On-time delivery rate** | `actual_delivery_at` | eligible shipments with `actual_delivery_at <= promised_delivery_at` | COMPLETED shipments with actual pickup and delivery, delivery >= pickup, and a promised delivery | BOOKED, IN_TRANSIT, CANCELLED | missing timestamps make a row ineligible; it is never counted as late |
| 3 | **Average transit time** | `actual_delivery_at` | sum of `actual_delivery_at - actual_pickup_at` (hours) | count of valid completed shipments | not COMPLETED; out-of-order or missing actuals | in-transit shipments are excluded, not treated as zero or as partial transit |
| 4 | **Cost per mile** | `actual_delivery_at` | sum of `cost_usd` | sum of `distance_miles` over **the same** shipments | not valid COMPLETED; cost <= 0 or missing; distance <= 0 | a missing cost removes the shipment from **both** sums |
| 5 | **Tender acceptance rate** | `offered_at` | attempts with status ACCEPTED | attempts with status ACCEPTED, REJECTED or EXPIRED | WITHDRAWN attempts | `offered_at` and status are required; invalid statuses are quarantined |

## Design notes

**Why different date bases?** Each KPI is dated by the event it measures. Volume is a booking event.
On-time, transit and cost are only known at delivery, so a shipment booked on Dec 30 and delivered on Jan 2
counts toward January's on-time rate. Acceptance is dated by the tender offer. The dashboard states this next
to the filters. Choosing a date range therefore selects different shipments for different cards, on purpose.

**On-time boundary.** Delivery exactly at the promised timestamp counts as on time (`<=`). Fixture S3 tests this.

**Weighted cost per mile.** `sum(cost) / sum(miles)`, not `mean(cost / miles)`. Short hauls have high
per-mile costs from fixed charges, so averaging ratios over-weights them. On the full synthetic dataset the
unweighted mean is about 12% higher than the weighted KPI (see `docs/results/business_findings.md`, section 7).
In the hand fixture, weighted = 1800 / 600 = 3.00 and unweighted = 3.50.

**Tender attempts, not shipments.** Each attempt is its own record. A shipment rejected by two carriers
and accepted by a third contributes 3 eligible attempts and 1 acceptance. Counting per shipment would hide
the rejections. In the fixture: per attempt 4 / 7, per shipment 4 / 6.

**Withdrawn tenders.** A withdrawn attempt (shipper cancelled before the carrier answered) says nothing about
carrier willingness, so it is excluded from the denominator. Expired attempts (carrier did not answer in time)
are included: no answer is a non-acceptance.

**Filters never redefine KPIs.** Lane, carrier and status filters narrow the population before the KPI
function runs. If a filter removes every eligible row, the KPI shows `n/a` with the eligible count (0). It
does not quietly switch to another population. Example: filtering status to CANCELLED shows volume 0 and
OTD n/a. The status filter does not apply to tender attempts, because a tender precedes the shipment
outcome, and the dashboard says so.

**Weekly rates.** The marts store numerators and denominators per week. Any roll-up (month, quarter, lane
group) must sum the components and divide once. The DAX measures in `powerbi/dax_measures.txt` follow this rule.

**Shipment volume vs forecast target.** Volume excludes cancellations. The demand forecast predicts *all*
bookings (`booked_shipments_all`), because cancellation is not known when demand arrives.
