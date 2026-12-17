-- tieout_deposit: Aspire bank deposits against QBO deposits (as analytics/cash_recon.py).
--
-- Aspire sends each BankDeposit to QBO and writes its BankDepositID into
-- DepositLineDetail.CheckNum on the QBO deposit line(s); one QBO bank deposit
-- usually batches several Aspire deposits plus payments entered in QBO directly.
-- CheckNum also holds ordinary check numbers going back to 1999, so a line counts
-- only within 7 days of the Aspire deposit date.
--
-- The line references are read from the deposit's raw JSON: payment-linked lines
-- carry no DetailType, so the silver deposit_line.check_num is empty for them.
--
-- One row per Aspire deposit, plus one QBO_ONLY row per QBO deposit (since Aspire
-- went live) for the amount on lines no Aspire deposit accounts for: loan draws,
-- legacy customers, refunds. QBO_ONLY is for review, not a break.
--
-- status: MATCHED (to the cent), ROUNDING (within 1.00), AMOUNT_VARIANCE,
--         MISSING_IN_QBO (sent to accounting, nothing in QBO), PENDING (not sent yet), QBO_ONLY
CREATE OR REPLACE VIEW ${gold}.tieout_deposit AS
WITH aspire AS (
    SELECT bank_deposit_id, CAST(deposit_date AS date) AS deposit_date, CAST(deposit_amount AS decimal(18,2)) AS amount,
           branch_name, deposit_status, CAST(date_sent_to_accounting AS timestamp) AS date_sent_to_accounting
    FROM ${aspire_silver}.bank_deposit
    WHERE NOT is_deleted
),
start AS (SELECT min(deposit_date) - INTERVAL '7' DAY AS d FROM aspire),
lines AS (
    SELECT h.id AS deposit_id, h.txn_date, h.deposit_to_account_name, t.n AS line_no,
           trim(json_extract_scalar(t.l, '$$.DepositLineDetail.CheckNum')) AS ref,
           CAST(json_extract_scalar(t.l, '$$.Amount') AS decimal(18,2)) AS amount
    FROM ${silver}.deposit h
    CROSS JOIN UNNEST(CAST(json_extract(h._raw, '$$.Line') AS array(json))) WITH ORDINALITY AS t(l, n)
    WHERE NOT h.is_deleted AND h.txn_date >= (SELECT d FROM start)
),
linked AS (
    SELECT a.bank_deposit_id, l.deposit_id, l.line_no, l.txn_date, l.deposit_to_account_name, l.amount
    FROM aspire a
    JOIN lines l ON l.ref = CAST(a.bank_deposit_id AS varchar)
               AND abs(date_diff('day', a.deposit_date, l.txn_date)) <= 7
),
per_aspire AS (
    SELECT bank_deposit_id, sum(amount) AS qbo_amount, min(txn_date) AS qbo_date,
           array_join(array_agg(DISTINCT deposit_id), ',') AS qbo_deposit_ids,
           array_join(array_agg(DISTINCT deposit_to_account_name), ',') AS deposit_to_account
    FROM linked GROUP BY 1
),
aspire_rows AS (
    SELECT 'aspire' AS source, a.bank_deposit_id, a.deposit_date, a.branch_name, a.amount AS aspire_amount,
           a.date_sent_to_accounting, p.qbo_deposit_ids, p.qbo_date, p.deposit_to_account,
           CAST(p.qbo_amount AS decimal(18,2)) AS qbo_amount,
           CAST(a.amount - coalesce(p.qbo_amount, 0) AS decimal(18,2)) AS difference,
           date_diff('day', a.deposit_date, p.qbo_date) AS lag_days,
           CASE WHEN p.bank_deposit_id IS NULL THEN
                     CASE WHEN a.date_sent_to_accounting IS NULL THEN 'PENDING' ELSE 'MISSING_IN_QBO' END
                WHEN abs(a.amount - p.qbo_amount) <= 0.005 THEN 'MATCHED'
                WHEN abs(a.amount - p.qbo_amount) <= 1 THEN 'ROUNDING'
                ELSE 'AMOUNT_VARIANCE' END AS status
    FROM aspire a LEFT JOIN per_aspire p ON p.bank_deposit_id = a.bank_deposit_id
),
qbo_only AS (
    SELECT 'qbo' AS source, CAST(NULL AS bigint) AS bank_deposit_id, l.txn_date AS deposit_date, CAST(NULL AS varchar) AS branch_name,
           CAST(NULL AS decimal(18,2)) AS aspire_amount, CAST(NULL AS timestamp) AS date_sent_to_accounting,
           l.deposit_id AS qbo_deposit_ids, l.txn_date AS qbo_date, max(l.deposit_to_account_name) AS deposit_to_account,
           CAST(sum(l.amount) AS decimal(18,2)) AS qbo_amount, CAST(-sum(l.amount) AS decimal(18,2)) AS difference,
           CAST(NULL AS bigint) AS lag_days, 'QBO_ONLY' AS status
    FROM lines l
    LEFT JOIN linked k ON k.deposit_id = l.deposit_id AND k.line_no = l.line_no
    WHERE k.deposit_id IS NULL
    GROUP BY l.deposit_id, l.txn_date
    HAVING abs(sum(l.amount)) >= 0.005
)
SELECT u.*, date_format(u.deposit_date, '%Y-%m') AS period,
       u.status IN ('AMOUNT_VARIANCE', 'MISSING_IN_QBO') AS is_break
FROM (SELECT * FROM aspire_rows UNION ALL SELECT * FROM qbo_only) u
