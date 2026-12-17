-- payments: customer payments received. deposit_account is Undeposited Funds
-- when the payment has not been deposited to a bank directly.
CREATE OR REPLACE VIEW ${gold}.payments AS
SELECT p.id AS payment_id, p.doc_number, p.txn_date, date_format(p.txn_date, '%Y-%m') AS period,
       p.customer_id, p.customer_name, p.total_amt AS amount, p.unapplied_amt AS unapplied_amount,
       coalesce(p.deposit_to_account_id, '30') AS deposit_account_id, a.fully_qualified_name AS deposit_account_full_name,
       m.name AS payment_method, p.private_note AS memo, p.created_at, p.updated_at
FROM ${silver}.payment p
LEFT JOIN ${silver}.account a ON a.id = coalesce(p.deposit_to_account_id, '30')
LEFT JOIN ${silver}.payment_method m ON m.id = p.payment_method_id
WHERE NOT p.is_deleted
