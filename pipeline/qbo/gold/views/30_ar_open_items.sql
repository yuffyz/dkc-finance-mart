-- ar_open_items: open receivables from the latest QBO AgedReceivableDetail snapshot
-- (rpt_aged_receivable_detail). Uses QBO's own aging so it matches the report a
-- user would pull in QBO, including unapplied payments, credit memos and the
-- legacy "Condensed Customer" journal entries.
CREATE OR REPLACE VIEW ${gold}.ar_open_items AS
WITH snap AS (SELECT max(snapshot_date) AS d FROM ${silver}.rpt_aged_receivable_detail)
SELECT r.snapshot_date                         AS as_of,
       r.section                               AS aging_bucket,
       r.tx_date                               AS txn_date,
       r.txn_type,
       r.txn_type_id                           AS txn_id,
       r.doc_num                               AS doc_number,
       r.cust_name                             AS customer_name,
       r.cust_name_id                          AS customer_id,
       r.dept_name                             AS location_name,
       r.due_date,
       CASE WHEN r.due_date IS NULL THEN NULL
            ELSE greatest(date_diff('day', r.due_date, r.snapshot_date), 0) END AS days_past_due,
       r.subt_amount                           AS amount,
       r.subt_open_bal                         AS open_balance
FROM ${silver}.rpt_aged_receivable_detail r CROSS JOIN snap
WHERE r.snapshot_date = snap.d AND r.row_type = 'Data'
