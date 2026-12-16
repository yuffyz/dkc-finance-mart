-- cash_activity: every posting to a bank account, with a running balance per
-- account in date order. `is_operating` marks the accounts the weekly cash
-- reconciliation rolls (config/accounts.yml: accounts.bank); transfers between
-- two operating accounts are internal (is_internal_transfer).
CREATE OR REPLACE VIEW ${gold}.cash_activity AS
WITH bank AS (
    SELECT g.*,
           g.account_name IN (${bank_accounts}) AS is_operating
    FROM ${gold}.gl_detail g
    WHERE g.account_type = 'Bank'
),
transfers AS (
    SELECT txn_id
    FROM bank WHERE txn_type = 'Transfer'
    GROUP BY txn_id HAVING count_if(is_operating) = 2
)
SELECT b.txn_date, b.period, b.fiscal_year, b.fiscal_month,
       b.account_id, b.account_name, b.is_operating,
       b.txn_type, b.txn_id, b.doc_number, b.entity_type, b.entity_name, b.memo,
       b.debit AS deposit, b.credit AS withdrawal, b.net_amount,
       CAST(sum(b.net_amount) OVER (PARTITION BY b.account_id ORDER BY b.txn_date, b.txn_type, b.txn_id, b.line_key
            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS decimal(18,2)) AS running_balance,
       b.txn_type = 'Transfer' AND b.txn_id IN (SELECT txn_id FROM transfers) AS is_internal_transfer
FROM bank b
