-- close_inventory_holding_monthly: EOM checklist tasks 3 and 42, by month.
--
-- Each approved Aspire purchase receipt syncs to QBO as a Bill into an Inventory
-- Holding account, dated with the vendor invoice date. The month-end export
-- journal entry (dated the last day of the month) then moves holding to COGS, so
-- after the close every holding account should be back to its opening balance.
--
--   task 3   approved receipts (vendor invoice month) vs QBO bills into holding
--   task 42  QBO holding net movement for the month is 0 after the export JE
--
-- Holding accounts come from config/accounts.yml accounts.inventory_holding.
-- status: NOT_POSTED   receipts or bills exist but no export JE has hit holding
--         TIED         both checks within 1.00
--         DIFFERENCE   otherwise (receipts_vs_bills localises task 3,
--                      qbo_net_change localises task 42)
CREATE OR REPLACE VIEW ${gold}.close_inventory_holding_monthly AS
WITH holding AS (SELECT id FROM ${silver}.account WHERE name IN (${inventory_holding})),
qbo AS (
    SELECT g.period,
           sum(CASE WHEN g.txn_type = 'JournalEntry' AND g.txn_date = last_day_of_month(g.txn_date)
                    THEN 0 ELSE g.net_amount END)                                         AS into_holding,
           sum(CASE WHEN g.txn_type = 'JournalEntry' AND g.txn_date = last_day_of_month(g.txn_date)
                    THEN g.net_amount ELSE 0 END)                                         AS export_je,
           count_if(g.txn_type = 'JournalEntry' AND g.txn_date = last_day_of_month(g.txn_date)) AS export_lines,
           sum(g.net_amount)                                                              AS net_change
    FROM ${gold}.gl_detail g
    JOIN holding h ON g.account_id = h.id
    GROUP BY 1
),
rcpt AS (
    SELECT date_format(coalesce(vendor_invoice_date, approved_date), '%Y-%m') AS period,
           sum(receipt_total_cost) AS approved,
           count(*) AS receipts
    FROM ${aspire_silver}.receipt
    WHERE NOT is_deleted AND receipt_status_name = 'Approved'
    GROUP BY 1
),
periods AS (
    SELECT period FROM qbo UNION SELECT period FROM rcpt
),
joined AS (
    SELECT p.period,
           coalesce(r.receipts, 0)                                    AS aspire_receipt_count,
           CAST(coalesce(r.approved, 0) AS decimal(18,2))             AS aspire_approved_receipts,
           CAST(coalesce(q.into_holding, 0) AS decimal(18,2))         AS qbo_into_holding,
           CAST(coalesce(q.export_je, 0) AS decimal(18,2))            AS qbo_export_je,
           CAST(coalesce(q.net_change, 0) AS decimal(18,2))           AS qbo_net_change,
           CAST(sum(coalesce(q.net_change, 0)) OVER (ORDER BY p.period) AS decimal(18,2)) AS qbo_closing,
           coalesce(q.export_lines, 0) > 0                            AS export_posted
    FROM periods p
    LEFT JOIN qbo q  ON q.period = p.period
    LEFT JOIN rcpt r ON r.period = p.period
)
SELECT j.*,
       CAST(aspire_approved_receipts - qbo_into_holding AS decimal(18,2)) AS receipts_vs_bills,
       CASE WHEN NOT export_posted AND (aspire_approved_receipts <> 0 OR qbo_into_holding <> 0) THEN 'NOT_POSTED'
            WHEN abs(aspire_approved_receipts - qbo_into_holding) <= 1 AND abs(qbo_net_change) <= 1 THEN 'TIED'
            ELSE 'DIFFERENCE' END                                         AS status
FROM joined j
WHERE j.period <= date_format(current_date, '%Y-%m')
