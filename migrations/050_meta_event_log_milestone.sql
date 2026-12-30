-- 050: server-side CAPI events for company milestones (CompleteRegistration, CompanyActivated, FirstPunchIn).
-- services/meta_capi.py now sends these after company_milestones.py claims a milestone row; they share meta_event_log.
-- Apply with the target schema on the search_path before or with the new backend.
--   python migrate.py <schema> migrations/050_meta_event_log_milestone.sql
-- Idempotent: ADD COLUMN ... IF NOT EXISTS, constraint DROP IF EXISTS + ADD.  Never removes existing data.
-- The same objects are in clockyn_ddl_latest.sql and clockyn_ddl_fresh.sql (run scripts/build_fresh_ddl.py after applying).

-- meta_event_log: new columns for milestone events (Purchase rows gain them too; NULL is fine for existing rows)
ALTER TABLE meta_event_log ADD COLUMN IF NOT EXISTS payload_json       jsonb NULL;
ALTER TABLE meta_event_log ADD COLUMN IF NOT EXISTS http_status        int4 NULL;
ALTER TABLE meta_event_log ADD COLUMN IF NOT EXISTS meta_response_json jsonb NULL;
ALTER TABLE meta_event_log ADD COLUMN IF NOT EXISTS test_event         boolean DEFAULT false NOT NULL;
ALTER TABLE meta_event_log ADD COLUMN IF NOT EXISTS updated_at         timestamptz DEFAULT now() NULL;

-- company_milestone: add company_created so the registration path can claim it.
-- DROP + ADD is safe: the constraint is a check on a varchar, no index, no FK dependency.
DO $$
BEGIN
	IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'company_milestone_milestone_check'
	               AND conrelid = to_regclass('company_milestone') AND pg_get_constraintdef(oid) LIKE '%company_created%') THEN
		ALTER TABLE company_milestone DROP CONSTRAINT IF EXISTS company_milestone_milestone_check;
		ALTER TABLE company_milestone ADD CONSTRAINT company_milestone_milestone_check
			CHECK (milestone IN ('company_created', 'company_activated', 'first_punch_in'));
	END IF;
END $$;
