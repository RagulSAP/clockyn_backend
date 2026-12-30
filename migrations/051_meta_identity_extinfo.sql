-- ─── meta_identity: extra extinfo fields + madid (migration 051) ───────────────────────────────────
--
-- Adds the missing extinfo positions (7-14) and madid to meta_identity so that milestone events
-- (CompleteRegistration / CompanyActivated / FirstPunchIn) can be sent with real device context.
-- All columns are NULL; existing rows are unchanged; no index or constraint changes.
--
-- Companion changes in the same deploy:
--   router/meta_identity.py  — POST /attribution/meta-identity now accepts and stores these fields
--   services/meta_capi.py    — build_extinfo fills positions 7-14; process_milestone_event looks up
--                              the company owner's meta_identity row; meta_response_json stores the
--                              full raw Meta response body instead of a summary
-- ────────────────────────────────────────────────────────────────────────────────────────────────────

-- extinfo[7]: timezone abbreviation (e.g. "IST", "GMT+5:30")
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS timezone_abbr  varchar(20)  NULL;
-- extinfo[8]: mobile carrier name (e.g. "Jio", "Airtel")
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS carrier        varchar(50)  NULL;
-- extinfo[9]: screen width in pixels
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS screen_width   varchar(10)  NULL;
-- extinfo[10]: screen height in pixels
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS screen_height  varchar(10)  NULL;
-- extinfo[11]: screen density (DPI)
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS screen_density varchar(10)  NULL;
-- extinfo[12]: number of CPU cores
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS cpu_cores      varchar(5)   NULL;
-- extinfo[13]: external storage total in GB
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS storage_total  varchar(10)  NULL;
-- extinfo[14]: external storage free in GB
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS storage_free   varchar(10)  NULL;
-- user_data.madid: Android advertising id / iOS IDFA (never hashed; NULL when not permitted or unavailable)
ALTER TABLE meta_identity ADD COLUMN IF NOT EXISTS madid          varchar(64)  NULL;
