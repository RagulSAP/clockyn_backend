-- 045: release history on app_version_control (Console > App versions). Apply with the target schema on the search_path, e.g.
--   python migrate.py <schema> migrations/045_app_version_history.sql
-- Idempotent, unqualified names. It never deletes rows: every existing row becomes the current release (status 1). The same table
-- definition is in clockyn_ddl_latest.sql. Safe to run BEFORE the new backend is deployed (the old backend reads the same rows).
--
-- status      1 = the current release of (app_id, platform): the one GET /version/check compares the installed app with
--             0 = an older release kept as history
-- created_by  the operator who added the release in the Console
-- The unique key (app_id, platform) becomes a unique index on the status 1 rows only: many history rows, one current row per platform.
-- The store link is no longer a column (ANDROID_STORE_URL / IOS_STORE_URL on the server). Drop store_url only AFTER the new backend is
-- live, because the old backend still selects it:   ALTER TABLE app_version_control DROP COLUMN IF EXISTS store_url;
ALTER TABLE app_version_control ADD COLUMN IF NOT EXISTS status int2 NOT NULL DEFAULT 1;
ALTER TABLE app_version_control ADD COLUMN IF NOT EXISTS created_by varchar(255) NULL;
DO $$
BEGIN
	IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'app_version_control_status_check'
	               AND conrelid = to_regclass('app_version_control')) THEN
		ALTER TABLE app_version_control ADD CONSTRAINT app_version_control_status_check CHECK (status IN (0, 1));
	END IF;
END $$;
ALTER TABLE app_version_control DROP CONSTRAINT IF EXISTS app_version_control_app_platform_key;
-- The unique index only covers the status 1 rows. Every existing row is status 1 and the old unique key (app_id, platform) already
-- guaranteed one row per app and platform, so it cannot collide. To check first:
--      SELECT app_id, platform, count(*) FROM app_version_control WHERE status = 1 GROUP BY 1, 2 HAVING count(*) > 1;   -- expect no rows
CREATE UNIQUE INDEX IF NOT EXISTS app_version_control_active_key ON app_version_control USING btree (app_id, platform) WHERE status = 1;
