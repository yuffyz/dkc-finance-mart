-- close_checklist_monthly: the "should be zero" checks of the EOM checklist (SAAS),
-- one row per month per check, plus counts of the open housekeeping items.
--
--   task  check_name                  aspire_amount             qbo_amount
--    3    receipts_vs_inventory_bills approved receipts         bills into Inventory Holding
--   42    inventory_holding_cleared   -                         holding net movement (should be 0)
--   31    invoiced_vs_export          invoiced (non-void)       export JE debit to A/R
--   32    deposits_vs_qbo_payments    bank deposits             Aspire System payments
--   32    payments_vs_deposits        payments (not credit      bank deposits (both Aspire;
--                                     memos)                    a gap is timing, status TIMING)
--   41    ar_movement                 invoiced - applied        A/R movement, Aspire System
--   45    over_under                  invoiced - earned         Over/Under Aspire movement
--   ..    close_exceptions rows       count in open_items, by the record's month
--
-- status: TIED (within 1.00), DIFFERENCE, NOT_POSTED (export JE not in QBO yet),
-- TIMING, OPEN_ITEMS. detail_view names the view holding the drill-down.
CREATE OR REPLACE VIEW ${gold}.close_checklist_monthly AS
WITH deposits AS (
    SELECT date_format(deposit_date, '%Y-%m') AS period, sum(deposit_amount) AS deposits
    FROM ${aspire_silver}.bank_deposit
    WHERE NOT is_deleted
    GROUP BY 1
),
payments AS (
    SELECT date_format(payment_date, '%Y-%m') AS period, sum(payment_amount) AS payments
    FROM ${aspire_silver}.payment
    WHERE NOT is_deleted AND lower(replace(payment_type, ' ', '')) <> 'creditmemo'
    GROUP BY 1
),
ar AS (SELECT * FROM ${gold}.tieout_ar_rollforward_monthly),
checks AS (
    SELECT period, '3' AS task, 'receipts_vs_inventory_bills' AS check_name,
           aspire_approved_receipts AS aspire_amount, qbo_into_holding AS qbo_amount,
           receipts_vs_bills AS difference,
           CASE WHEN abs(receipts_vs_bills) <= 1 THEN 'TIED' ELSE 'DIFFERENCE' END AS status,
           CAST(NULL AS bigint) AS open_items, 'close_inventory_holding_monthly' AS detail_view
    FROM ${gold}.close_inventory_holding_monthly
    UNION ALL
    SELECT period, '42', 'inventory_holding_cleared',
           CAST(NULL AS decimal(18,2)), qbo_net_change, qbo_net_change,
           CASE WHEN NOT export_posted AND qbo_into_holding <> 0 THEN 'NOT_POSTED'
                WHEN abs(qbo_net_change) <= 1 THEN 'TIED' ELSE 'DIFFERENCE' END,
           NULL, 'close_inventory_holding_monthly'
    FROM ${gold}.close_inventory_holding_monthly
    UNION ALL
    SELECT period, '31', 'invoiced_vs_export', aspire_invoiced, qbo_export_je, invoiced_vs_export,
           CASE WHEN NOT export_posted AND aspire_invoiced <> 0 THEN 'NOT_POSTED'
                WHEN abs(invoiced_vs_export) <= 1 THEN 'TIED' ELSE 'DIFFERENCE' END,
           NULL, 'tieout_ar_rollforward_monthly'
    FROM ar
    UNION ALL
    SELECT ar.period, '32', 'deposits_vs_qbo_payments',
           CAST(coalesce(d.deposits, 0) AS decimal(18,2)), ar.qbo_payments,
           CAST(coalesce(d.deposits, 0) - ar.qbo_payments AS decimal(18,2)),
           CASE WHEN abs(coalesce(d.deposits, 0) - ar.qbo_payments) <= 1 THEN 'TIED' ELSE 'DIFFERENCE' END,
           NULL, 'tieout_deposit'
    FROM ar LEFT JOIN deposits d ON d.period = ar.period
    UNION ALL
    SELECT ar.period, '32', 'payments_vs_deposits',
           CAST(coalesce(p.payments, 0) AS decimal(18,2)), CAST(coalesce(d.deposits, 0) AS decimal(18,2)),
           CAST(coalesce(p.payments, 0) - coalesce(d.deposits, 0) AS decimal(18,2)),
           CASE WHEN abs(coalesce(p.payments, 0) - coalesce(d.deposits, 0)) <= 1 THEN 'TIED' ELSE 'TIMING' END,
           NULL, 'close_exceptions'
    FROM ar
    LEFT JOIN payments p ON p.period = ar.period
    LEFT JOIN deposits d ON d.period = ar.period
    UNION ALL
    SELECT period, '41', 'ar_movement', aspire_net_change, qbo_net_change, difference, status,
           NULL, 'tieout_ar_rollforward_monthly'
    FROM ar
    UNION ALL
    SELECT period, '45', 'over_under', aspire_invoiced_minus_earned, qbo_je_movement, difference, status,
           NULL, 'tieout_over_under_monthly'
    FROM ${gold}.tieout_over_under_monthly
    UNION ALL
    SELECT period, task, check_name,
           CAST(sum(amount) AS decimal(18,2)), CAST(NULL AS decimal(18,2)), CAST(NULL AS decimal(18,2)),
           'OPEN_ITEMS', count(*), 'close_exceptions'
    FROM ${gold}.close_exceptions
    WHERE period IS NOT NULL
    GROUP BY period, task, check_name
)
SELECT * FROM checks
WHERE period <= date_format(current_date, '%Y-%m')
