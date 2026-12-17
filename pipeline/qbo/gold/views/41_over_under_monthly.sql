-- over_under_monthly: the QBO side of the over/under tie-out, by month, for the
-- plug account named in config/accounts.yml (accounts.over_under).
--
--   je_movement     credits - debits from journal entries (the Aspire variance JE)
--   other_movement  anything else that touched the account; should be zero
--   closing_balance balance at month end, debit-positive like trial_balance_monthly
-- Movement is credit-positive to match analytics/over_under.py (QB detail).
CREATE OR REPLACE VIEW ${gold}.over_under_monthly AS
WITH acct AS (SELECT id FROM ${silver}.account WHERE name = ${over_under_account}),
moves AS (
    SELECT g.period,
           sum(CASE WHEN g.txn_type = 'JournalEntry' THEN -g.net_amount ELSE 0 END) AS je_movement,
           sum(CASE WHEN g.txn_type <> 'JournalEntry' THEN -g.net_amount ELSE 0 END) AS other_movement,
           count_if(g.txn_type = 'JournalEntry') AS je_lines
    FROM ${gold}.gl_detail g JOIN acct ON g.account_id = acct.id
    GROUP BY 1
)
SELECT t.period, t.period_end, t.account_name,
       CAST(t.balance - t.net_activity AS decimal(18,2))                  AS opening_balance,
       CAST(coalesce(m.je_movement, 0) AS decimal(18,2))                  AS je_movement,
       CAST(coalesce(m.other_movement, 0) AS decimal(18,2))               AS other_movement,
       coalesce(m.je_lines, 0)                                            AS je_lines,
       t.balance                                                          AS closing_balance
FROM ${gold}.trial_balance_monthly t
JOIN acct ON t.account_id = acct.id
LEFT JOIN moves m ON m.period = t.period
