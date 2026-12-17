-- deposits: one row per bank deposit.
CREATE OR REPLACE VIEW ${gold}.deposits AS
SELECT d.id AS deposit_id, d.doc_number, d.txn_date, date_format(d.txn_date, '%Y-%m') AS period,
       d.deposit_to_account_id AS account_id, d.deposit_to_account_name AS account_name,
       d.total_amt AS amount, d.private_note AS memo, d.created_at, d.updated_at
FROM ${silver}.deposit d
WHERE NOT d.is_deleted
