-- gl_detail: one row per general-ledger posting, rebuilt from the silver
-- transaction tables. Both sides of every transaction: the line side (expense,
-- income, JE lines) and the header side QBO posts implicitly (AP, AR, the bank
-- or card account, sales tax, Undeposited Funds).
--
-- Sign: debit and credit are both >= 0; net_amount = debit - credit.
-- Checked daily against the QBO TrialBalance report (gold.tb_tie_check).
--
-- Implicit accounts, from the 2026-12-16 chart of accounts:
--   90  Accounts Receivable   invoices, credit memos and payments carry no ARAccountRef
--   92  Accounts Payable      fallback when a bill or vendor credit has no APAccountRef
--   30  Undeposited Funds     payments / receipts with no DepositToAccountRef, and
--                             deposit lines that move linked payments out of it
--   199 Sales Tax Payable     TotalTax on invoices, credit memos, sales and refund receipts
--                             (one tax rate in use: PA SALES TAX)
--   205 Uncategorized Income  invoice lines with an amount but no item/account (one
--                             DescriptionOnly line, invoice 85160 from 2020)
CREATE OR REPLACE VIEW ${gold}.gl_detail AS
WITH postings AS (
    -- Journal entries: each line says Debit or Credit.
    SELECT 'JournalEntry' AS txn_type, h.id AS txn_id, h.txn_date, h.doc_number, l.line_key,
           l.account_id, CASE l.posting_type WHEN 'Debit' THEN l.amount ELSE -l.amount END AS amount,
           l.entity_type, l.entity_id, l.entity_name, l.class_id, l.department_id, l.item_id,
           coalesce(l.description, h.private_note) AS memo, h.adjustment AS is_adjustment
    FROM ${silver}.journal_entry_line l JOIN ${silver}.journal_entry h ON h.id = l.txn_id
    WHERE l.detail_type = 'JournalEntryLineDetail' AND NOT l.is_deleted AND NOT h.is_deleted

    -- Bills: debit each expense line, credit AP for the total.
    UNION ALL
    SELECT 'Bill', h.id, h.txn_date, h.doc_number, l.line_key, l.account_id, l.amount,
           coalesce(l.entity_type, 'Vendor'), coalesce(l.entity_id, h.vendor_id), coalesce(l.entity_name, h.vendor_name),
           l.class_id, l.department_id, l.item_id, coalesce(l.description, h.private_note), false
    FROM ${silver}.bill_line l JOIN ${silver}.bill h ON h.id = l.txn_id
    WHERE l.account_id IS NOT NULL AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'Bill', id, txn_date, doc_number, 'ap', coalesce(ap_account_id, '92'), -total_amt,
           'Vendor', vendor_id, vendor_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.bill WHERE NOT is_deleted

    -- Vendor credits: the mirror image of a bill.
    UNION ALL
    SELECT 'VendorCredit', h.id, h.txn_date, h.doc_number, l.line_key, l.account_id, -l.amount,
           coalesce(l.entity_type, 'Vendor'), coalesce(l.entity_id, h.vendor_id), coalesce(l.entity_name, h.vendor_name),
           l.class_id, l.department_id, l.item_id, coalesce(l.description, h.private_note), false
    FROM ${silver}.vendor_credit_line l JOIN ${silver}.vendor_credit h ON h.id = l.txn_id
    WHERE l.account_id IS NOT NULL AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'VendorCredit', id, txn_date, doc_number, 'ap', coalesce(ap_account_id, '92'), total_amt,
           'Vendor', vendor_id, vendor_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.vendor_credit WHERE NOT is_deleted

    -- Invoices: credit income per line, credit sales tax, debit AR for the total.
    UNION ALL
    SELECT 'Invoice', h.id, h.txn_date, h.doc_number, l.line_key, coalesce(l.account_id, '205'), -l.amount,
           'Customer', h.customer_id, h.customer_name, l.class_id, l.department_id, l.item_id,
           coalesce(l.description, h.private_note), false
    FROM ${silver}.invoice_line l JOIN ${silver}.invoice h ON h.id = l.txn_id
    WHERE (l.account_id IS NOT NULL OR l.amount <> 0) AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'Invoice', id, txn_date, doc_number, 'tax', '199', -total_tax,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, 'Sales tax', false
    FROM ${silver}.invoice WHERE NOT is_deleted AND total_tax <> 0
    UNION ALL
    SELECT 'Invoice', id, txn_date, doc_number, 'ar', '90', total_amt,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.invoice WHERE NOT is_deleted

    -- Credit memos: the mirror image of an invoice.
    UNION ALL
    SELECT 'CreditMemo', h.id, h.txn_date, h.doc_number, l.line_key, l.account_id, l.amount,
           'Customer', h.customer_id, h.customer_name, l.class_id, l.department_id, l.item_id,
           coalesce(l.description, h.private_note), false
    FROM ${silver}.credit_memo_line l JOIN ${silver}.credit_memo h ON h.id = l.txn_id
    WHERE l.account_id IS NOT NULL AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'CreditMemo', id, txn_date, doc_number, 'tax', '199', total_tax,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, 'Sales tax', false
    FROM ${silver}.credit_memo WHERE NOT is_deleted AND total_tax <> 0
    UNION ALL
    SELECT 'CreditMemo', id, txn_date, doc_number, 'ar', '90', -total_amt,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.credit_memo WHERE NOT is_deleted

    -- Sales receipts: credit income, debit the deposit account (cash sale, no AR).
    UNION ALL
    SELECT 'SalesReceipt', h.id, h.txn_date, h.doc_number, l.line_key, l.account_id, -l.amount,
           'Customer', h.customer_id, h.customer_name, l.class_id, l.department_id, l.item_id,
           coalesce(l.description, h.private_note), false
    FROM ${silver}.sales_receipt_line l JOIN ${silver}.sales_receipt h ON h.id = l.txn_id
    WHERE l.account_id IS NOT NULL AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'SalesReceipt', id, txn_date, doc_number, 'tax', '199', -total_tax,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, 'Sales tax', false
    FROM ${silver}.sales_receipt WHERE NOT is_deleted AND total_tax <> 0
    UNION ALL
    SELECT 'SalesReceipt', id, txn_date, doc_number, 'deposit', coalesce(deposit_to_account_id, '30'), total_amt,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.sales_receipt WHERE NOT is_deleted

    -- Refund receipts: the mirror image of a sales receipt.
    UNION ALL
    SELECT 'RefundReceipt', h.id, h.txn_date, h.doc_number, l.line_key, l.account_id, l.amount,
           'Customer', h.customer_id, h.customer_name, l.class_id, l.department_id, l.item_id,
           coalesce(l.description, h.private_note), false
    FROM ${silver}.refund_receipt_line l JOIN ${silver}.refund_receipt h ON h.id = l.txn_id
    WHERE l.account_id IS NOT NULL AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    -- refund_receipt has no total_tax column in silver; read it from the raw record.
    SELECT 'RefundReceipt', id, txn_date, doc_number, 'tax', '199',
           CAST(json_extract_scalar(_raw, '$$.TxnTaxDetail.TotalTax') AS decimal(18,2)),
           'Customer', customer_id, customer_name, NULL, NULL, NULL, 'Sales tax', false
    FROM ${silver}.refund_receipt
    WHERE NOT is_deleted AND CAST(coalesce(json_extract_scalar(_raw, '$$.TxnTaxDetail.TotalTax'), '0') AS decimal(18,2)) <> 0
    UNION ALL
    SELECT 'RefundReceipt', id, txn_date, doc_number, 'deposit', coalesce(deposit_to_account_id, '30'), -total_amt,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.refund_receipt WHERE NOT is_deleted

    -- Customer payments: debit the deposit account (or Undeposited Funds), credit AR.
    -- Unapplied amounts sit in AR as a credit, as QBO does.
    UNION ALL
    SELECT 'Payment', id, txn_date, doc_number, 'deposit', coalesce(deposit_to_account_id, '30'), total_amt,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.payment WHERE NOT is_deleted
    UNION ALL
    SELECT 'Payment', id, txn_date, doc_number, 'ar', '90', -total_amt,
           'Customer', customer_id, customer_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.payment WHERE NOT is_deleted

    -- Bill payments: debit AP, credit the bank or card account.
    UNION ALL
    SELECT 'BillPayment', id, txn_date, doc_number, 'ap', '92', total_amt,
           'Vendor', vendor_id, vendor_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.bill_payment WHERE NOT is_deleted
    UNION ALL
    SELECT 'BillPayment', id, txn_date, doc_number, 'bank', coalesce(bank_account_id, cc_account_id), -total_amt,
           'Vendor', vendor_id, vendor_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.bill_payment WHERE NOT is_deleted

    -- Expenses, checks and card charges: debit lines, credit the paying account.
    -- credit = true is a card refund/credit: both sides reverse.
    UNION ALL
    SELECT 'Purchase', h.id, h.txn_date, h.doc_number, l.line_key, l.account_id,
           CASE WHEN h.credit THEN -l.amount ELSE l.amount END,
           coalesce(l.entity_type, h.entity_type), coalesce(l.entity_id, h.entity_id), coalesce(l.entity_name, h.entity_name),
           l.class_id, l.department_id, l.item_id, coalesce(l.description, h.private_note), false
    FROM ${silver}.purchase_line l JOIN ${silver}.purchase h ON h.id = l.txn_id
    WHERE l.account_id IS NOT NULL AND NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'Purchase', id, txn_date, doc_number, 'bank', account_id,
           CASE WHEN credit THEN total_amt ELSE -total_amt END,
           entity_type, entity_id, entity_name, NULL, NULL, NULL, private_note, false
    FROM ${silver}.purchase WHERE NOT is_deleted

    -- Deposits: debit the bank; credit each line's account, or Undeposited Funds
    -- for lines that carry a linked payment / receipt instead of an account.
    UNION ALL
    SELECT 'Deposit', h.id, h.txn_date, h.doc_number, l.line_key, coalesce(l.account_id, '30'), -l.amount,
           l.entity_type, l.entity_id, l.entity_name, l.class_id, l.department_id, NULL,
           coalesce(l.description, h.private_note), false
    FROM ${silver}.deposit_line l JOIN ${silver}.deposit h ON h.id = l.txn_id
    WHERE NOT l.is_deleted AND NOT h.is_deleted
    UNION ALL
    SELECT 'Deposit', id, txn_date, doc_number, 'bank', deposit_to_account_id, total_amt,
           NULL, NULL, NULL, NULL, NULL, NULL, private_note, false
    FROM ${silver}.deposit WHERE NOT is_deleted

    -- Transfers and credit card payments: one account to another.
    UNION ALL
    SELECT 'Transfer', id, txn_date, NULL, 'to', to_account_id, amount,
           NULL, NULL, NULL, NULL, NULL, NULL, private_note, false
    FROM ${silver}.transfer WHERE NOT is_deleted
    UNION ALL
    SELECT 'Transfer', id, txn_date, NULL, 'from', from_account_id, -amount,
           NULL, NULL, NULL, NULL, NULL, NULL, private_note, false
    FROM ${silver}.transfer WHERE NOT is_deleted
    UNION ALL
    SELECT 'CreditCardPayment', id, txn_date, NULL, 'card', credit_card_account_id, amount,
           NULL, NULL, NULL, NULL, NULL, NULL, private_note, false
    FROM ${silver}.credit_card_payment WHERE NOT is_deleted
    UNION ALL
    SELECT 'CreditCardPayment', id, txn_date, NULL, 'bank', bank_account_id, -amount,
           NULL, NULL, NULL, NULL, NULL, NULL, private_note, false
    FROM ${silver}.credit_card_payment WHERE NOT is_deleted
)
SELECT
    p.txn_type,
    p.txn_id,
    p.txn_date,
    year(p.txn_date)                                   AS fiscal_year,   -- fiscal year = calendar year at DKC
    month(p.txn_date)                                  AS fiscal_month,
    date_format(p.txn_date, '%Y-%m')                   AS period,
    p.doc_number,
    p.line_key,
    p.account_id,
    a.name                                             AS account_name,
    a.fully_qualified_name                             AS account_full_name,
    a.account_type,
    a.classification                                   AS account_classification,
    CAST(greatest(p.amount, 0) AS decimal(18,2))       AS debit,
    CAST(greatest(-p.amount, 0) AS decimal(18,2))      AS credit,
    CAST(p.amount AS decimal(18,2))                    AS net_amount,
    p.entity_type,
    p.entity_id,
    p.entity_name,
    p.class_id,
    c.fully_qualified_name                             AS class_name,
    p.department_id,
    d.fully_qualified_name                             AS location_name,
    p.item_id,
    i.name                                             AS item_name,
    p.memo,
    p.is_adjustment
FROM postings p
LEFT JOIN ${silver}.account a ON a.id = p.account_id
LEFT JOIN ${silver}."class" c ON c.id = p.class_id
LEFT JOIN ${silver}.department d ON d.id = p.department_id
LEFT JOIN ${silver}.item i ON i.id = p.item_id
WHERE p.amount <> 0
