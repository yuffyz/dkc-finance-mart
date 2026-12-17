-- vendors: vendor list. Contact details (phone, email) are left out on purpose.
CREATE OR REPLACE VIEW ${gold}.vendors AS
SELECT id AS vendor_id, display_name AS vendor_name, company_name, vendor_1099 AS is_1099,
       balance, active AS is_active, created_at, updated_at
FROM ${silver}.vendor WHERE NOT is_deleted
