-- bills: one row per vendor bill, with paid/open status.
CREATE OR REPLACE VIEW ${gold}.bills AS
SELECT b.id AS bill_id, b.doc_number, b.txn_date, date_format(b.txn_date, '%Y-%m') AS period,
       b.due_date, b.vendor_id, b.vendor_name, b.ap_account_id, a.fully_qualified_name AS ap_account_full_name,
       b.total_amt AS amount, b.balance AS open_balance,
       CASE WHEN b.balance = 0 THEN 'Paid' WHEN b.balance < b.total_amt THEN 'Partially paid' ELSE 'Open' END AS status,
       b.private_note AS memo, b.created_at, b.updated_at
FROM ${silver}.bill b LEFT JOIN ${silver}.account a ON a.id = b.ap_account_id
WHERE NOT b.is_deleted
