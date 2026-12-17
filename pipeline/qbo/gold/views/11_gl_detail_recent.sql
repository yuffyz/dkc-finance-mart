-- gl_detail_recent: gl_detail for the current and prior fiscal year. Sized for a
-- worksheet (~150k rows); load the full gl_detail into the Data Model instead.
CREATE OR REPLACE VIEW ${gold}.gl_detail_recent AS
SELECT *
FROM ${gold}.gl_detail
WHERE fiscal_year >= year(current_date) - 1
