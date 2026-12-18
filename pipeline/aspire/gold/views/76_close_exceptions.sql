-- close_exceptions: the Aspire housekeeping lists from the EOM checklist, one row
-- per record that needs a look before the month is closed.
--
--   check                          task  rule
--   ticket_not_invoiced             17   Complete ticket on a per-ticket invoice type
--                                        (Fixed Price on Completion, Per Service, T&M)
--                                        with no invoice
--   ticket_open_past_start          6/7  Open or Scheduled ticket whose scheduled (else
--                                        anticipated) start is before this month
--   overhead_ticket_open            18   Open or Scheduled ticket in the Overhead division
--   ticket_completed_after_contract 11   ticket on a Contract completed after the
--                                        contract end date
--   invoice_outside_contract        28   Fixed Payment invoice dated outside the
--                                        contract start/end dates
--   contract_ended_not_complete     19   Won opportunity still In Production after
--                                        its end date
--   receipt_received_not_approved    2   receipt Received before this month, not yet
--                                        Approved for accounting
--   payment_not_deposited           32   payment (not a credit memo) older than 7 days
--                                        with no bank deposit
--
-- period is the month the record belongs to (completion, invoice, payment date).
-- Rows reflect Aspire as of the last ingest, so a fixed record drops off next day.
CREATE OR REPLACE VIEW ${gold}.close_exceptions AS
WITH opp AS (
    SELECT opportunity_id, opportunity_number, opportunity_name, property_name, division_name,
           opportunity_type, invoice_type, job_status_name, opportunity_status_name,
           CAST(start_date AS date) AS start_date, CAST(end_date AS date) AS end_date
    FROM ${aspire_silver}.opportunity
    WHERE NOT is_deleted
),
wt AS (
    SELECT w.work_ticket_id, w.work_ticket_number, w.work_ticket_status_name, w.invoice_id,
           CAST(w.complete_date AS date) AS complete_date,
           CAST(coalesce(w.scheduled_start_date, w.antic_start_date) AS date) AS start_date,
           w.price, w.earned_revenue, w.branch_name,
           o.opportunity_number, o.opportunity_name, o.property_name, o.division_name,
           o.opportunity_type, o.invoice_type, o.end_date AS contract_end
    FROM ${aspire_silver}.work_ticket w
    LEFT JOIN opp o ON o.opportunity_id = w.opportunity_id
    WHERE NOT w.is_deleted
),
this_month AS (SELECT date_trunc('month', current_date) AS d)
SELECT 'ticket_not_invoiced' AS check_name, '17' AS task,
       date_format(complete_date, '%Y-%m') AS period, 'work_ticket' AS record_type,
       CAST(work_ticket_id AS varchar) AS record_id, CAST(work_ticket_number AS varchar) AS record_number,
       property_name, opportunity_name, division_name, complete_date AS record_date,
       CAST(price AS decimal(18,2)) AS amount,
       invoice_type || ', completed ' || CAST(complete_date AS varchar) AS detail
FROM wt
WHERE work_ticket_status_name = 'Complete'
  AND invoice_type IN ('Fixed Price on Completion', 'Per Service', 'T&M on Completion', 'T&M')
  AND coalesce(invoice_id, 0) = 0
UNION ALL
SELECT 'ticket_open_past_start', '6/7', date_format(start_date, '%Y-%m'), 'work_ticket',
       CAST(work_ticket_id AS varchar), CAST(work_ticket_number AS varchar),
       property_name, opportunity_name, division_name, start_date,
       CAST(price AS decimal(18,2)),
       work_ticket_status_name || ', start ' || CAST(start_date AS varchar)
FROM wt, this_month
WHERE work_ticket_status_name IN ('Open', 'Scheduled') AND start_date < this_month.d
  AND coalesce(division_name, '') <> 'Overhead'
UNION ALL
SELECT 'overhead_ticket_open', '18', date_format(start_date, '%Y-%m'), 'work_ticket',
       CAST(work_ticket_id AS varchar), CAST(work_ticket_number AS varchar),
       property_name, opportunity_name, division_name, start_date,
       CAST(price AS decimal(18,2)),
       work_ticket_status_name || ', start ' || coalesce(CAST(start_date AS varchar), 'none')
FROM wt
WHERE work_ticket_status_name IN ('Open', 'Scheduled') AND division_name = 'Overhead'
UNION ALL
SELECT 'ticket_completed_after_contract', '11', date_format(complete_date, '%Y-%m'), 'work_ticket',
       CAST(work_ticket_id AS varchar), CAST(work_ticket_number AS varchar),
       property_name, opportunity_name, division_name, complete_date,
       CAST(earned_revenue AS decimal(18,2)),
       'completed ' || CAST(complete_date AS varchar) || ', contract ended ' || CAST(contract_end AS varchar)
FROM wt
WHERE work_ticket_status_name = 'Complete' AND opportunity_type = 'Contract'
  AND complete_date > contract_end
UNION ALL
SELECT 'invoice_outside_contract', '28', date_format(i.invoice_date, '%Y-%m'), 'invoice',
       CAST(i.invoice_id AS varchar), CAST(i.invoice_number AS varchar),
       o.property_name, o.opportunity_name, o.division_name, CAST(i.invoice_date AS date),
       CAST(io.total_amount AS decimal(18,2)),
       'invoiced ' || CAST(CAST(i.invoice_date AS date) AS varchar) || ', contract '
           || CAST(o.start_date AS varchar) || ' to ' || CAST(o.end_date AS varchar)
FROM ${aspire_silver}.invoice_opportunity io
JOIN ${aspire_silver}.invoice i ON i.invoice_id = io._parent_id AND NOT i.is_deleted
JOIN opp o ON o.opportunity_id = io.opportunity_id
WHERE o.invoice_type = 'Fixed Payment'
  AND upper(coalesce(i.invoice_void, 'N')) IN ('N', '', 'FALSE', '0')
  AND (CAST(i.invoice_date AS date) < o.start_date OR CAST(i.invoice_date AS date) > o.end_date)
UNION ALL
SELECT 'contract_ended_not_complete', '19', date_format(end_date, '%Y-%m'), 'opportunity',
       CAST(opportunity_id AS varchar), CAST(opportunity_number AS varchar),
       property_name, opportunity_name, division_name, end_date,
       CAST(NULL AS decimal(18,2)),
       job_status_name || ', ended ' || CAST(end_date AS varchar)
FROM opp
WHERE opportunity_status_name = '5_Won' AND job_status_name = 'In Production' AND end_date < current_date
UNION ALL
SELECT 'receipt_received_not_approved', '2', date_format(r.received_date, '%Y-%m'), 'receipt',
       CAST(r.receipt_id AS varchar), CAST(CAST(r.receipt_number AS bigint) AS varchar),
       NULL, 'Opportunity ' || CAST(CAST(r.opportunity_number AS bigint) AS varchar), r.branch_name, CAST(r.received_date AS date),
       CAST(r.receipt_total_cost AS decimal(18,2)),
       'received ' || CAST(CAST(r.received_date AS date) AS varchar) || coalesce(', vendor invoice ' || r.vendor_invoice_num, '')
FROM ${aspire_silver}.receipt r, this_month
WHERE NOT r.is_deleted AND r.receipt_status_name = 'Received' AND r.received_date < this_month.d
UNION ALL
SELECT 'payment_not_deposited', '32', date_format(p.payment_date, '%Y-%m'), 'payment',
       CAST(p.payment_id AS varchar), p.payment_reference,
       NULL, p.company_name, p.division_name, CAST(p.payment_date AS date),
       CAST(p.payment_amount AS decimal(18,2)),
       p.payment_type || ', paid ' || CAST(CAST(p.payment_date AS date) AS varchar)
FROM ${aspire_silver}.payment p
WHERE NOT p.is_deleted AND coalesce(p.bank_deposit_id, 0) = 0
  AND lower(replace(p.payment_type, ' ', '')) <> 'creditmemo'
  AND CAST(p.payment_date AS date) < current_date - INTERVAL '7' DAY
