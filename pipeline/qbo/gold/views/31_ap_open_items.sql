-- ap_open_items: open payables from the latest QBO AgedPayableDetail snapshot
-- (rpt_aged_payable_detail). Amounts are as QBO shows them on the report.
-- is_contingent flags the "Contingent Liabilities" AP sub-account (config/accounts.yml
-- exclusions), which must be left out of any Aspire AP tie-out.
CREATE OR REPLACE VIEW ${gold}.ap_open_items AS
WITH snap AS (SELECT max(snapshot_date) AS d FROM ${silver}.rpt_aged_payable_detail)
SELECT r.snapshot_date                         AS as_of,
       r.section                               AS aging_bucket,
       r.tx_date                               AS txn_date,
       r.txn_type,
       r.txn_type_id                           AS txn_id,
       r.doc_num                               AS doc_number,
       r.vend_name                             AS vendor_name,
       r.vend_name_id                          AS vendor_id,
       r.dept_name                             AS location_name,
       r.due_date,
       CASE WHEN r.due_date IS NULL THEN NULL
            ELSE greatest(date_diff('day', r.due_date, r.snapshot_date), 0) END AS days_past_due,
       r.subt_neg_amount                       AS amount,
       r.subt_neg_open_bal                     AS open_balance,
       coalesce(b.ap_account_id IN (SELECT id FROM ${silver}.account WHERE name IN (${ap_exclusions})), false) AS is_contingent
FROM ${silver}.rpt_aged_payable_detail r CROSS JOIN snap
LEFT JOIN ${silver}.bill b ON r.txn_type = 'Bill' AND b.id = r.txn_type_id
WHERE r.snapshot_date = snap.d AND r.row_type = 'Data'
