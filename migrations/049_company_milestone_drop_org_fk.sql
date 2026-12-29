-- 049: repair for migration 048 as first published. 048 gave company_milestone a foreign key from org_id to users(user_id), but org_id here is the
-- company id (org_info.org_id, the value the app sends and users.parent_id holds), which is not a user id. Every write was refused by that key
-- (and swallowed by the best-effort helper), so the table stayed empty. Apply with the target schema on the search_path, e.g.
--   python migrate.py <schema> migrations/049_company_milestone_drop_org_fk.sql
-- Idempotent; it removes only that constraint and never touches rows. A database created from migration 048 AS NOW WRITTEN has no such key, and
-- this does nothing there.
ALTER TABLE company_milestone DROP CONSTRAINT IF EXISTS company_milestone_org_fkey;
