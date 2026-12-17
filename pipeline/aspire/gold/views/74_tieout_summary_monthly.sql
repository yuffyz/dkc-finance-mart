-- tieout_summary_monthly: one row per month per tie-out, for a status sheet.
--
--   over_under   Aspire invoiced - earned vs QBO Over/Under Aspire journal movement
--   ar           Aspire invoiced - applied vs QBO A/R movement (Aspire customer)
--   receipts     approved receipts vs tagged QBO bills (period = approval month)
--   deposits     Aspire bank deposits vs QBO deposit lines (period = deposit month)
--
-- aspire_amount / qbo_amount / difference are the month's totals on that axis;
-- breaks counts the rows needing a look (receipts, deposits) or 1 for a month
-- that does not tie (over_under, ar). Detail is in the tieout_* view of the axis.
CREATE OR REPLACE VIEW ${gold}.tieout_summary_monthly AS
SELECT 'over_under' AS tieout, period, status,
       aspire_invoiced_minus_earned AS aspire_amount, qbo_je_movement AS qbo_amount, difference,
       CASE WHEN status = 'DIFFERENCE' THEN 1 ELSE 0 END AS breaks
FROM ${gold}.tieout_over_under_monthly
UNION ALL
SELECT 'ar', period, status, aspire_net_change, qbo_net_change, difference,
       CASE WHEN status = 'DIFFERENCE' THEN 1 ELSE 0 END
FROM ${gold}.tieout_ar_rollforward_monthly
UNION ALL
SELECT 'receipts', period,
       CASE WHEN count_if(is_break) = 0 THEN 'TIED' ELSE 'BREAKS' END,
       CAST(sum(coalesce(aspire_amount, 0)) AS decimal(18,2)),
       CAST(sum(coalesce(qbo_amount, 0) + coalesce(extra_bills_amount, 0)) AS decimal(18,2)),
       CAST(sum(difference - coalesce(extra_bills_amount, 0)) AS decimal(18,2)),
       count_if(is_break)
FROM ${gold}.tieout_receipt_bill
GROUP BY period
UNION ALL
SELECT 'deposits', period,
       CASE WHEN count_if(is_break) = 0 THEN 'TIED' ELSE 'BREAKS' END,
       CAST(sum(coalesce(aspire_amount, 0)) AS decimal(18,2)),
       CAST(sum(CASE WHEN source = 'aspire' THEN coalesce(qbo_amount, 0) ELSE 0 END) AS decimal(18,2)),
       CAST(sum(CASE WHEN source = 'aspire' THEN difference ELSE 0 END) AS decimal(18,2)),
       count_if(is_break)
FROM ${gold}.tieout_deposit
GROUP BY period
