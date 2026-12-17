-- tieout_ar_rollforward_monthly: Aspire invoice and payment flows against the
-- QBO A/R balance of the Aspire customer, by month.
--
-- QBO holds no individual Aspire invoices: A/R arrives as one debit line in the
-- month-end export journal entry (dated the last day of the month), and Aspire
-- payments arrive as QBO Payments. Aspire has no as-of balance, so this ties
-- movement, not balances (as analytics/ar_rollforward.py does):
--
--     Aspire  invoiced (non-void, tax-inclusive) - payment allocations applied
--     QBO     A/R movement for the Aspire customer (debit-positive)
--
-- Legs, to localise a break:
--     invoiced vs the month-end export journal entry
--     cash applied (allocations less credit memos) vs QBO payments
--     credit memos reduce A/R in Aspire; in QBO they arrive inside the export
-- A month whose export has not been posted yet shows status NOT_POSTED.
-- The cash leg swings month to month (allocation date vs QBO payment date);
-- cumulative_difference shows whether those timing gaps clear.
CREATE OR REPLACE VIEW ${gold}.tieout_ar_rollforward_monthly AS
WITH ar AS (SELECT id FROM ${silver}.account WHERE name = ${ar_account}),
qbo AS (
    SELECT g.period,
           sum(g.net_amount) AS net_change,
           sum(CASE WHEN g.txn_type = 'JournalEntry' AND g.txn_date = last_day_of_month(g.txn_date) THEN g.net_amount ELSE 0 END) AS export_je,
           sum(CASE WHEN g.txn_type = 'JournalEntry' AND g.txn_date <> last_day_of_month(g.txn_date) THEN g.net_amount ELSE 0 END) AS other_je,
           sum(CASE WHEN g.txn_type = 'Payment' THEN g.net_amount ELSE 0 END) AS payments,
           sum(CASE WHEN g.txn_type NOT IN ('JournalEntry', 'Payment') THEN g.net_amount ELSE 0 END) AS other_txns,
           count_if(g.txn_type = 'JournalEntry' AND g.txn_date = last_day_of_month(g.txn_date)) AS export_lines
    FROM ${gold}.gl_detail g
    JOIN ar ON g.account_id = ar.id
    WHERE g.entity_name = ${aspire_customer}
    GROUP BY 1
),
qbo_bal AS (
    SELECT q.*,
           sum(net_change) OVER (ORDER BY period ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS closing
    FROM qbo q
),
invoiced AS (
    SELECT date_format(invoice_date, '%Y-%m') AS period,
           sum(amount) AS invoiced,
           count(*) AS invoices
    FROM ${aspire_silver}.invoice
    WHERE NOT is_deleted AND upper(coalesce(invoice_void, 'N')) IN ('N', '', 'FALSE', '0')
    GROUP BY 1
),
applied AS (
    SELECT date_format(a.created_date_time, '%Y-%m') AS period,
           sum(a.amount) AS applied,
           sum(CASE WHEN lower(replace(p.payment_type, ' ', '')) = 'creditmemo' THEN a.amount ELSE 0 END) AS credit_memos
    FROM ${aspire_silver}.payment_allocation a
    JOIN ${aspire_silver}.payment p ON p.payment_id = a._parent_id AND NOT p.is_deleted
    GROUP BY 1
),
joined AS (
    SELECT q.period,
           CAST(coalesce(i.invoiced, 0) AS decimal(18,2))                                    AS aspire_invoiced,
           coalesce(i.invoices, 0)                                                           AS aspire_invoice_count,
           CAST(coalesce(a.applied, 0) AS decimal(18,2))                                     AS aspire_applied,
           CAST(coalesce(a.credit_memos, 0) AS decimal(18,2))                                AS aspire_credit_memos,
           CAST(coalesce(a.applied, 0) - coalesce(a.credit_memos, 0) AS decimal(18,2))       AS aspire_cash_applied,
           CAST(coalesce(i.invoiced, 0) - coalesce(a.applied, 0) AS decimal(18,2))           AS aspire_net_change,
           CAST(q.closing - q.net_change AS decimal(18,2))                                   AS qbo_opening,
           CAST(q.export_je AS decimal(18,2))                                                AS qbo_export_je,
           CAST(q.other_je AS decimal(18,2))                                                 AS qbo_other_je,
           CAST(-q.payments AS decimal(18,2))                                                AS qbo_payments,
           CAST(q.other_txns AS decimal(18,2))                                               AS qbo_other_txns,
           CAST(q.net_change AS decimal(18,2))                                               AS qbo_net_change,
           CAST(q.closing AS decimal(18,2))                                                  AS qbo_closing,
           q.export_lines > 0                                                                AS export_posted
    FROM qbo_bal q
    LEFT JOIN invoiced i ON i.period = q.period
    LEFT JOIN applied a  ON a.period = q.period
    WHERE q.period >= (SELECT min(date_format(invoice_date, '%Y-%m')) FROM ${aspire_silver}.invoice)
      AND q.period <= date_format(current_date, '%Y-%m')
)
SELECT j.*,
       CAST(aspire_net_change - qbo_net_change AS decimal(18,2))   AS difference,
       CAST(sum(aspire_net_change - qbo_net_change) OVER (ORDER BY period) AS decimal(18,2)) AS cumulative_difference,
       CAST(aspire_invoiced - qbo_export_je AS decimal(18,2))      AS invoiced_vs_export,
       CAST(aspire_cash_applied - qbo_payments AS decimal(18,2))   AS cash_applied_vs_payments,
       CASE WHEN NOT export_posted AND aspire_invoiced <> 0 THEN 'NOT_POSTED'
            WHEN abs(aspire_net_change - qbo_net_change) <= 1 THEN 'TIED'
            ELSE 'DIFFERENCE' END                                  AS status
FROM joined j
