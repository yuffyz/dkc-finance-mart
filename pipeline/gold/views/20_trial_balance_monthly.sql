-- trial_balance_monthly: one row per account per month (YYYY-MM), from gl_detail.
--
--   debit, credit, net_activity   postings dated in that month
--   balance                       closing balance as QBO's TrialBalance shows it:
--     balance-sheet accounts      cumulative since the first posting
--     income / expense accounts   fiscal year to date (they close every year end)
--     Retained Earnings           its own postings plus every prior fiscal year's
--                                 net income, which QBO closes into it
--
-- Months where an account has no activity and a zero balance are omitted.
-- Fiscal year = calendar year at DKC (CompanyInfo.FiscalYearStartMonth = January).
CREATE OR REPLACE VIEW ${gold}.trial_balance_monthly AS
WITH months AS (
    SELECT m AS month_start
    FROM (SELECT min(txn_date) AS lo, greatest(max(txn_date), current_date) AS hi FROM ${gold}.gl_detail) b
    CROSS JOIN UNNEST(sequence(date_trunc('month', b.lo), date_trunc('month', b.hi), INTERVAL '1' MONTH)) AS t(m)
),
accts AS (
    SELECT DISTINCT g.account_id, a.account_sub_type, coalesce(a.classification, g.account_classification) AS cls
    FROM ${gold}.gl_detail g LEFT JOIN ${silver}.account a ON a.id = g.account_id
),
activity AS (
    SELECT account_id, date_trunc('month', txn_date) AS month_start,
           sum(debit) AS debit, sum(credit) AS credit, sum(net_amount) AS net
    FROM ${gold}.gl_detail GROUP BY 1, 2
),
pl_by_year AS (
    SELECT fiscal_year, sum(net_amount) AS net_income_signed
    FROM ${gold}.gl_detail WHERE account_classification IN ('Revenue', 'Expense')
    GROUP BY 1
),
prior_pl AS (
    -- Net income of every fiscal year before y: what QBO has closed into Retained Earnings.
    SELECT y.fiscal_year, coalesce(sum(p.net_income_signed), 0) AS closed_to_re
    FROM (SELECT DISTINCT year(month_start) AS fiscal_year FROM months) y
    LEFT JOIN pl_by_year p ON p.fiscal_year < y.fiscal_year
    GROUP BY 1
),
grid AS (
    SELECT a.account_id, a.account_sub_type, a.cls, m.month_start,
           coalesce(x.debit, 0) AS debit, coalesce(x.credit, 0) AS credit, coalesce(x.net, 0) AS net
    FROM accts a CROSS JOIN months m
    LEFT JOIN activity x ON x.account_id = a.account_id AND x.month_start = m.month_start
),
balances AS (
    SELECT g.*,
           sum(g.net) OVER (PARTITION BY g.account_id ORDER BY g.month_start) AS cumulative,
           sum(g.net) OVER (PARTITION BY g.account_id, year(g.month_start) ORDER BY g.month_start) AS ytd
    FROM grid g
)
SELECT
    date_format(b.month_start, '%Y-%m')               AS period,
    year(b.month_start)                               AS fiscal_year,
    month(b.month_start)                              AS fiscal_month,
    last_day_of_month(b.month_start)                  AS period_end,
    b.account_id,
    a.name                                            AS account_name,
    a.fully_qualified_name                            AS account_full_name,
    a.account_type,
    b.cls                                             AS account_classification,
    CAST(b.debit AS decimal(18,2))                    AS debit,
    CAST(b.credit AS decimal(18,2))                   AS credit,
    CAST(b.net AS decimal(18,2))                      AS net_activity,
    CAST(CASE
        WHEN b.cls IN ('Revenue', 'Expense') THEN b.ytd
        WHEN b.account_sub_type = 'RetainedEarnings' THEN b.cumulative + r.closed_to_re
        ELSE b.cumulative
    END AS decimal(18,2))                             AS balance
FROM balances b
LEFT JOIN ${silver}.account a ON a.id = b.account_id
LEFT JOIN prior_pl r ON r.fiscal_year = year(b.month_start)
WHERE b.net <> 0
   OR (CASE WHEN b.cls IN ('Revenue', 'Expense') THEN b.ytd ELSE b.cumulative END) <> 0
   OR b.account_sub_type = 'RetainedEarnings'
