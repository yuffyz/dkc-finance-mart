-- tieout_receipt_bill: Aspire purchase receipts against QBO bills, one row per
-- receipt number (as analytics/ap_receipts.py).
--
-- Aspire pushes each APPROVED receipt to QBO as its own Bill and writes
-- "Aspire Receipt Number: <n>" into Bill.PrivateNote. Untagged bills are manual
-- QBO A/P with no Aspire counterpart and are left out.
--
-- Receipt numbers repeat (revision rows), and one number can be tagged on several
-- bills (re-syncs, splits). The pair compared is chosen in this order: amounts
-- agree within 0.05, then the vendor invoice number equals Bill.DocNumber, then
-- the first bill when the Aspire side is unambiguous.
--
-- status (is_break = true unless MATCHED / ROUNDING):
--   MATCHED          amounts agree to the cent        ROUNDING   within 0.05
--   AMOUNT_VARIANCE  paired, amounts differ           AMBIGUOUS  revisions, none agrees with the bill
--   MISSING_IN_QBO   synced (SyncDate set), no bill   NOT_SYNCED approved, never synced
--   DUPLICATE_BILLS  several bills carry the number (extra_bills_* = the ones not paired)
--   ORPHAN_IN_QBO    tagged bill, no such receipt     RECEIPT_NOT_APPROVED  tagged bill, receipt not approved
CREATE OR REPLACE VIEW ${gold}.tieout_receipt_bill AS
WITH bills AS (
    SELECT CAST(regexp_extract(private_note, '(?i)Aspire Receipt Number:\s*(\d+)', 1) AS bigint) AS receipt_number,
           id AS bill_id, doc_number, txn_date, total_amt, vendor_id, vendor_name, ap_account_name,
           ap_account_id IN (SELECT id FROM ${silver}.account WHERE name IN (${ap_exclusions})) AS is_contingent
    FROM ${silver}.bill
    WHERE NOT is_deleted AND regexp_like(private_note, '(?i)Aspire Receipt Number:\s*\d+')
),
rcpt AS (
    SELECT CAST(receipt_number AS bigint) AS receipt_number, receipt_id, receipt_status_name,
           CAST(receipt_total_cost AS decimal(18,2)) AS cost, sync_date, approved_date, vendor_invoice_num,
           accounting_vendor_id, vendor_id, branch_name, work_ticket_number, revision_number, master_receipt_id
    FROM ${aspire_silver}.receipt
    WHERE NOT is_deleted
),
approved AS (SELECT * FROM rcpt WHERE receipt_status_name = 'Approved'),
nrows AS (
    SELECT receipt_number, count(*) AS aspire_rows, max(cost) AS max_cost, max(sync_date) AS sync_date,
           max(approved_date) AS approved_date, min(receipt_id) AS first_receipt_id
    FROM approved GROUP BY 1
),
nbills AS (
    SELECT receipt_number, count(*) AS bills_tagged FROM bills GROUP BY 1
),
pairs AS (
    SELECT a.receipt_number, a.receipt_id, b.bill_id, a.cost, b.total_amt,
           CASE WHEN abs(a.cost - b.total_amt) <= 0.05 THEN 1
                WHEN trim(coalesce(a.vendor_invoice_num, '')) <> '' AND trim(a.vendor_invoice_num) = trim(b.doc_number) THEN 2
                ELSE 3 END AS pair_class
    FROM approved a JOIN bills b ON b.receipt_number = a.receipt_number
),
best AS (
    SELECT receipt_number, receipt_id, bill_id
    FROM (
        SELECT p.*, row_number() OVER (PARTITION BY p.receipt_number
                                       ORDER BY p.pair_class, abs(p.cost - p.total_amt), p.bill_id) AS rn
        FROM pairs p JOIN nrows n ON n.receipt_number = p.receipt_number
        WHERE p.pair_class < 3 OR n.aspire_rows = 1
    ) WHERE rn = 1
),
best_bill_only AS (   -- nothing agrees and the Aspire side is ambiguous: still show a bill
    SELECT receipt_number, min(bill_id) AS bill_id FROM bills GROUP BY 1
),
aspire_side AS (
    SELECT n.receipt_number, n.aspire_rows, n.sync_date, n.approved_date, n.max_cost,
           coalesce(bs.receipt_id, CASE WHEN n.aspire_rows = 1 THEN n.first_receipt_id END) AS receipt_id,
           coalesce(bs.bill_id, CASE WHEN nb.bills_tagged > 0 THEN bo.bill_id END) AS bill_id,
           coalesce(nb.bills_tagged, 0) AS bills_tagged
    FROM nrows n
    LEFT JOIN best bs            ON bs.receipt_number = n.receipt_number
    LEFT JOIN nbills nb          ON nb.receipt_number = n.receipt_number
    LEFT JOIN best_bill_only bo  ON bo.receipt_number = n.receipt_number
),
extras AS (
    SELECT s.receipt_number, count(*) AS extra_bills, sum(b.total_amt) AS extra_bills_amount,
           array_join(array_agg(b.bill_id ORDER BY b.bill_id), ',') AS extra_bill_ids
    FROM aspire_side s JOIN bills b ON b.receipt_number = s.receipt_number AND b.bill_id <> s.bill_id
    GROUP BY 1
),
matched AS (
    SELECT s.receipt_number,
           CASE WHEN s.bills_tagged = 0 THEN CASE WHEN s.sync_date IS NOT NULL THEN 'MISSING_IN_QBO' ELSE 'NOT_SYNCED' END
                WHEN s.receipt_id IS NULL THEN 'AMBIGUOUS'
                WHEN s.bills_tagged > 1 THEN 'DUPLICATE_BILLS'
                WHEN abs(r.cost - b.total_amt) <= 0.005 THEN 'MATCHED'
                WHEN abs(r.cost - b.total_amt) <= 0.05 THEN 'ROUNDING'
                ELSE 'AMOUNT_VARIANCE' END                           AS status,
           s.aspire_rows, r.receipt_id, 'Approved' AS receipt_status,
           coalesce(r.cost, s.max_cost)                              AS aspire_amount,
           s.sync_date, s.approved_date, r.branch_name, r.work_ticket_number, r.vendor_invoice_num,
           r.accounting_vendor_id,
           s.bills_tagged, b.bill_id, b.txn_date AS bill_date, b.doc_number AS bill_doc_number, b.vendor_id AS qbo_vendor_id,
           b.vendor_name AS qbo_vendor_name, b.ap_account_name, b.is_contingent, b.total_amt AS qbo_amount
    FROM aspire_side s
    LEFT JOIN approved r ON r.receipt_id = s.receipt_id
    LEFT JOIN bills b    ON b.bill_id = s.bill_id
),
orphans AS (
    SELECT b.receipt_number,
           CASE WHEN EXISTS (SELECT 1 FROM rcpt x WHERE x.receipt_number = b.receipt_number)
                THEN 'RECEIPT_NOT_APPROVED' ELSE 'ORPHAN_IN_QBO' END  AS status,
           0 AS aspire_rows, max(x.receipt_id) AS receipt_id, max(x.receipt_status_name) AS receipt_status,
           CAST(max(x.cost) AS decimal(18,2)) AS aspire_amount,
           max(x.sync_date) AS sync_date, max(x.approved_date) AS approved_date, max(x.branch_name) AS branch_name,
           max(x.work_ticket_number) AS work_ticket_number, max(x.vendor_invoice_num) AS vendor_invoice_num,
           max(x.accounting_vendor_id) AS accounting_vendor_id,
           count(DISTINCT b.bill_id) AS bills_tagged, min(b.bill_id) AS bill_id, min(b.txn_date) AS bill_date,
           min(b.doc_number) AS bill_doc_number, min(b.vendor_id) AS qbo_vendor_id, min(b.vendor_name) AS qbo_vendor_name,
           min(b.ap_account_name) AS ap_account_name, bool_or(b.is_contingent) AS is_contingent, sum(b.total_amt) AS qbo_amount
    FROM bills b
    LEFT JOIN rcpt x ON x.receipt_number = b.receipt_number
    WHERE b.receipt_number NOT IN (SELECT receipt_number FROM approved)
    GROUP BY b.receipt_number
)
SELECT u.receipt_number,
       coalesce(date_format(u.approved_date, '%Y-%m'), date_format(u.bill_date, '%Y-%m'))   AS period,
       u.status,
       u.status NOT IN ('MATCHED', 'ROUNDING')                                          AS is_break,
       u.receipt_id, u.receipt_status, u.aspire_rows, u.aspire_amount, u.sync_date, u.approved_date,
       u.branch_name, u.work_ticket_number, u.vendor_invoice_num,
       u.bill_id, u.bill_date, u.bill_doc_number, u.qbo_vendor_name, u.ap_account_name, u.is_contingent,
       u.qbo_amount,
       CAST(coalesce(u.aspire_amount, 0) - coalesce(u.qbo_amount, 0) AS decimal(18,2))  AS difference,
       CASE WHEN u.accounting_vendor_id IS NULL OR u.qbo_vendor_id IS NULL THEN NULL
            ELSE CAST(u.accounting_vendor_id AS varchar) = u.qbo_vendor_id END          AS vendor_agrees,
       u.bills_tagged,
       coalesce(e.extra_bills, 0)                                                       AS extra_bills,
       CAST(e.extra_bills_amount AS decimal(18,2))                                      AS extra_bills_amount,
       e.extra_bill_ids
FROM (SELECT * FROM matched UNION ALL SELECT * FROM orphans) u
LEFT JOIN extras e ON e.receipt_number = u.receipt_number AND u.status NOT IN ('ORPHAN_IN_QBO', 'RECEIPT_NOT_APPROVED')
