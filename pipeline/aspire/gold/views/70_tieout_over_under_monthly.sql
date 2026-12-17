-- tieout_over_under_monthly: Aspire invoiced-vs-earned revenue against QBO's
-- "Over/Under Aspire" plug account, by month.
--
-- Aspire's Accounting Sync exports EARNED revenue; the gap to INVOICED revenue is
-- parked in Over/Under Aspire by a month-end journal entry (posted 10-26 days
-- after month end). So the quantity that ties is
--
--     Aspire  invoiced revenue (InvoiceRevenues, ex tax) - earned revenue (WorkTicketRevenues)
--     QBO     journal-entry movement on Over/Under Aspire, credit-positive
--
-- Aspire recalculates history; QBO keeps what was posted. Revenue rows created
-- after that month's QBO journal was created explain part of a residual, so they
-- are shown beside the difference; cumulative_difference shows whether gaps clear.
-- Months run to the current month (the TB grid extends to future-dated entries).
-- RevenueVariances (manual adjustments, 170 rows in all) are shown for context only.
CREATE OR REPLACE VIEW ${gold}.tieout_over_under_monthly AS
WITH acct AS (SELECT id FROM ${silver}.account WHERE name = ${over_under_account}),
posted AS (
    SELECT g.period, max(j.created_at) AS posted_at
    FROM ${gold}.gl_detail g
    JOIN acct ON g.account_id = acct.id
    JOIN ${silver}.journal_entry j ON j.id = g.txn_id
    WHERE g.txn_type = 'JournalEntry'
    GROUP BY 1
),
earned AS (
    SELECT date_format(r.revenue_month, '%Y-%m') AS period,
           sum(r.revenue_amount) AS earned,
           sum(CASE WHEN r.created_date_time > p.posted_at THEN r.revenue_amount ELSE 0 END) AS earned_after_posting
    FROM ${aspire_silver}.work_ticket_revenue r
    LEFT JOIN posted p ON p.period = date_format(r.revenue_month, '%Y-%m')
    GROUP BY 1
),
invoiced AS (
    SELECT date_format(r.invoice_date, '%Y-%m') AS period,
           sum(r.amount) AS invoiced
    FROM ${aspire_silver}.invoice_revenue r
    WHERE NOT r.is_deleted
    GROUP BY 1
),
variances AS (
    SELECT date_format(adjustment_date, '%Y-%m') AS period, sum(adjustment) AS adjustment
    FROM ${aspire_silver}.revenue_variance
    WHERE NOT is_deleted
    GROUP BY 1
),
joined AS (
    SELECT o.period, o.period_end,
           CAST(coalesce(i.invoiced, 0) AS decimal(18,2))                          AS aspire_invoiced,
           CAST(coalesce(e.earned, 0) AS decimal(18,2))                            AS aspire_earned,
           CAST(coalesce(i.invoiced, 0) - coalesce(e.earned, 0) AS decimal(18,2))  AS aspire_invoiced_minus_earned,
           CAST(coalesce(v.adjustment, 0) AS decimal(18,2))                        AS aspire_revenue_variance_adj,
           o.je_movement                                                           AS qbo_je_movement,
           o.other_movement                                                        AS qbo_other_movement,
           o.je_lines                                                              AS qbo_je_lines,
           p.posted_at                                                             AS qbo_posted_at,
           o.closing_balance                                                       AS qbo_closing_balance,
           CAST(coalesce(e.earned_after_posting, 0) AS decimal(18,2))              AS aspire_earned_created_after_posting
    FROM ${gold}.over_under_monthly o
    LEFT JOIN earned e    ON e.period = o.period
    LEFT JOIN invoiced i  ON i.period = o.period
    LEFT JOIN variances v ON v.period = o.period
    LEFT JOIN posted p    ON p.period = o.period
    WHERE o.period >= (SELECT min(date_format(revenue_month, '%Y-%m')) FROM ${aspire_silver}.work_ticket_revenue)
      AND o.period <= date_format(current_date, '%Y-%m')
)
SELECT j.*,
       CAST(aspire_invoiced_minus_earned - qbo_je_movement AS decimal(18,2)) AS difference,
       CAST(sum(aspire_invoiced_minus_earned - qbo_je_movement) OVER (ORDER BY period) AS decimal(18,2)) AS cumulative_difference,
       CASE WHEN qbo_je_lines = 0 AND aspire_invoiced_minus_earned <> 0 THEN 'NOT_POSTED'
            WHEN abs(aspire_invoiced_minus_earned - qbo_je_movement) <= 1 THEN 'TIED'
            ELSE 'DIFFERENCE' END                                            AS status,
       qbo_other_movement <> 0                                               AS other_postings_to_account
FROM joined j
