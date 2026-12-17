-- accounts: chart of accounts, including inactive accounts.
CREATE OR REPLACE VIEW ${gold}.accounts AS
SELECT a.id AS account_id, a.name AS account_name, a.fully_qualified_name AS account_full_name,
       a.account_type, a.account_sub_type, a.classification AS account_classification,
       a.parent_id, p.fully_qualified_name AS parent_full_name, a.sub_account AS is_sub_account,
       a.active AS is_active, a.current_balance, a.current_balance_with_sub_accounts, a.updated_at
FROM ${silver}.account a LEFT JOIN ${silver}.account p ON p.id = a.parent_id
WHERE NOT a.is_deleted
