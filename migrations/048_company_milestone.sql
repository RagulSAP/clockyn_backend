-- 048: once-per-company milestone flags for the mobile app's Meta events (CompanyActivated, FirstPunchIn). Apply with the target schema on the
-- search_path, e.g.
--   python migrate.py <schema> migrations/048_company_milestone.sql
-- Idempotent (IF NOT EXISTS), unqualified names, one new table: it never changes or deletes existing data. The same object is in
-- clockyn_ddl_latest.sql (CREATE: company_milestone). Run it BEFORE (or with) the new backend, which writes to it; the old backend ignores it.
--
-- company_milestone  one row per (company, milestone), written by core_functions/company_milestones.py with INSERT ... ON CONFLICT DO NOTHING:
--                    only the call that inserts the row reports "first" to the app (POST /add-staff -> company_activated, POST /face/punch ->
--                    first_punch_in), so a reinstall, a re-login, a duplicate call or a delete + re-add of staff never fires the event twice.
--                    org_id is the company id, org_info.org_id: the id the app sends as org_id and the value of users.parent_id for the company's
--                    staff. It is NOT the owner's users.user_id, and org_info.org_id is not unique (org_info's key is id), so there is no foreign
--                    key (like meta_event_log). The rows are deleted by the account deletion (core_functions/data_lifecycle.py::anonymise_account).
--                    Holds no personal data.
--                    milestone: company_activated (active staff count first reached ACTIVATION_STAFF_THRESHOLD) | first_punch_in
CREATE TABLE IF NOT EXISTS company_milestone (
	org_id varchar(36) NOT NULL,
	milestone varchar(40) NOT NULL,
	reached_at timestamptz DEFAULT now() NOT NULL,
	CONSTRAINT company_milestone_pkey PRIMARY KEY (org_id, milestone),
	CONSTRAINT company_milestone_milestone_check CHECK (milestone IN ('company_activated', 'first_punch_in'))
);
