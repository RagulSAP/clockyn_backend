-- ─── meta_event_log: add pending_identity status (migration 052) ─────────────────────────────────
--
-- Adds 'pending_identity' as a valid status for meta_event_log rows.
-- A milestone row is set to pending_identity (instead of failed) when no meta_identity row exists
-- for the company owner at send time — meaning the app hasn't called POST /attribution/meta-identity
-- yet. The row's attempts counter is NOT incremented. When the identity is later saved, the router
-- resets these rows to 'pending' and triggers immediate sending.
--
-- Companion changes in the same deploy:
--   services/meta_capi.py    — process_milestone_event: sets pending_identity instead of failed when
--                              no identity found; new trigger_pending_identity_for_user()
--   router/meta_identity.py  — calls trigger_pending_identity_for_user after successful identity save
--   app: metaAds.native.ts   — getDeviceIdentity() sends identity even without Meta SDK running
-- ─────────────────────────────────────────────────────────────────────────────────────────────────

DO $$
BEGIN
	IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'meta_event_log_status_check'
	               AND conrelid = to_regclass('meta_event_log') AND pg_get_constraintdef(oid) LIKE '%pending_identity%') THEN
		ALTER TABLE meta_event_log DROP CONSTRAINT IF EXISTS meta_event_log_status_check;
		ALTER TABLE meta_event_log ADD CONSTRAINT meta_event_log_status_check
			CHECK (status IN ('pending', 'sent', 'failed', 'skipped', 'pending_identity'));
	END IF;
END $$;
