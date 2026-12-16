-- tb_tie_check: gl_detail rebuilt balances against QBO's own TrialBalance report
-- (rpt_trial_balance, fiscal-YTD variant) for the LATEST snapshot date, per
-- account. Empty means the mart ties to QBO to the cent. The report state machine
-- runs this after every daily snapshot and alerts on any row.
--
-- Balances are as of the snapshot date with the same rules as trial_balance_monthly.
CREATE OR REPLACE VIEW ${gold}.tb_tie_check AS
WITH snap AS (
    SELECT max(snapshot_date) AS d FROM ${silver}.rpt_trial_balance WHERE variant = 'ytd'
),
qbo AS (
    SELECT t.account_id, sum(coalesce(t.debit, 0) - coalesce(t.credit, 0)) AS qbo_balance
    FROM ${silver}.rpt_trial_balance t CROSS JOIN snap
    WHERE t.snapshot_date = snap.d AND t.variant = 'ytd' AND t.row_type = 'Data' AND t.account_id IS NOT NULL
    GROUP BY 1
),
gl AS (
    SELECT g.account_id, g.account_classification AS cls, g.fiscal_year, sum(g.net_amount) AS net
    FROM ${gold}.gl_detail g CROSS JOIN snap
    WHERE g.txn_date <= snap.d
    GROUP BY 1, 2, 3
),
closed_to_re AS (
    SELECT coalesce(sum(gl.net), 0) AS v
    FROM gl CROSS JOIN snap
    WHERE gl.cls IN ('Revenue', 'Expense') AND gl.fiscal_year < year(snap.d)
),
mart AS (
    SELECT gl.account_id,
           sum(CASE WHEN gl.cls IN ('Revenue', 'Expense')
                    THEN CASE WHEN gl.fiscal_year = year(snap.d) THEN gl.net ELSE 0 END
                    ELSE gl.net END) AS balance
    FROM gl CROSS JOIN snap
    GROUP BY 1
),
mart_closed AS (
    SELECT m.account_id,
           m.balance + CASE WHEN a.account_sub_type = 'RetainedEarnings' THEN c.v ELSE 0 END AS mart_balance
    FROM mart m CROSS JOIN closed_to_re c
    LEFT JOIN ${silver}.account a ON a.id = m.account_id
)
SELECT snap.d                                             AS snapshot_date,
       coalesce(q.account_id, m.account_id)               AS account_id,
       a.fully_qualified_name                             AS account_full_name,
       CAST(coalesce(q.qbo_balance, 0) AS decimal(18,2))  AS qbo_balance,
       CAST(coalesce(m.mart_balance, 0) AS decimal(18,2)) AS mart_balance,
       CAST(coalesce(m.mart_balance, 0) - coalesce(q.qbo_balance, 0) AS decimal(18,2)) AS diff
FROM qbo q
FULL JOIN mart_closed m ON m.account_id = q.account_id
CROSS JOIN snap
LEFT JOIN ${silver}.account a ON a.id = coalesce(q.account_id, m.account_id)
WHERE abs(coalesce(m.mart_balance, 0) - coalesce(q.qbo_balance, 0)) >= 0.01
