-- invoices: one row per customer invoice, with paid/open status.
CREATE OR REPLACE VIEW ${gold}.invoices AS
SELECT i.id AS invoice_id, i.doc_number, i.txn_date, date_format(i.txn_date, '%Y-%m') AS period,
       i.due_date, i.customer_id, i.customer_name, i.total_amt AS amount, i.total_tax AS sales_tax,
       i.balance AS open_balance,
       CASE WHEN i.balance = 0 THEN 'Paid' WHEN i.balance < i.total_amt THEN 'Partially paid' ELSE 'Open' END AS status,
       i.po_number, i.private_note AS memo, i.created_at, i.updated_at
FROM ${silver}.invoice i
WHERE NOT i.is_deleted
