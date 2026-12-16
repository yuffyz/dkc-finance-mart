-- customers: customer list, with jobs/sub-customers. Addresses, phone and email
-- are left out on purpose (most DKC customers are private individuals).
CREATE OR REPLACE VIEW ${gold}.customers AS
SELECT c.id AS customer_id, c.display_name AS customer_name, c.fully_qualified_name AS customer_full_name,
       c.company_name, c.parent_id, p.display_name AS parent_name, c.is_job, c.is_project, c.taxable,
       c.balance, c.balance_with_jobs, c.active AS is_active, c.created_at, c.updated_at
FROM ${silver}.customer c LEFT JOIN ${silver}.customer p ON p.id = c.parent_id
WHERE NOT c.is_deleted
