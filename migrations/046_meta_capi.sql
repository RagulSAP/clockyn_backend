-- 046: Meta Conversions API (CAPI): the server sends the paid-plan Purchase to Meta (services/meta_capi.py). Apply with the target schema on
-- the search_path, e.g.
--   python migrate.py <schema> migrations/046_meta_capi.sql
-- Idempotent (IF NOT EXISTS), unqualified names, two new tables and their indexes: it never changes or deletes existing data. The same
-- objects are in clockyn_ddl_latest.sql (CREATE: Meta Conversions API).
--
-- meta_identity   one row per user: the install id (anon_id) and device facts the phone reports through POST /attribution/meta-identity
--                 after login / registration. Meta needs them to match a server-side Purchase to the install that saw the ad
--                 (app_data.extinfo + user_data.anon_id). Deleted with the user (ON DELETE CASCADE) and by the account deletion.
-- meta_event_log  one row per event the server sends to Meta. event_key is unique ('purchase:<gen_orders.id>') and is ALSO the Meta
--                 event_id, so an order is sent once even when both the client verify call and the Razorpay webhook activate it, and
--                 Meta de-duplicates a re-send. status: pending (to send), sent, failed (next_attempt_at set = a retry is due;
--                 NULL = gave up) or skipped (Meta not configured / no identity / nothing to report; last_error says why).
--                 No foreign keys on purpose: billing records are kept when an account is deleted (user_id is then set to NULL).
CREATE TABLE IF NOT EXISTS meta_identity (
	user_id varchar(36) NOT NULL,
	anon_id varchar(64) NOT NULL,                         -- the app's install id; sent to Meta as user_data.anon_id (never hashed)
	platform varchar(10) NOT NULL,                        -- ios | android
	app_version varchar(50) NULL,
	os_version varchar(50) NULL,
	device_model varchar(100) NULL,
	locale varchar(20) NULL,
	timezone varchar(64) NULL,
	tracking_enabled boolean DEFAULT false NOT NULL,      -- iOS: the App Tracking Transparency answer; Android: ad tracking allowed
	created_at timestamptz DEFAULT now() NOT NULL,
	updated_at timestamptz DEFAULT now() NOT NULL,
	CONSTRAINT meta_identity_pkey PRIMARY KEY (user_id),
	CONSTRAINT meta_identity_platform_check CHECK (platform IN ('ios', 'android')),
	CONSTRAINT meta_identity_user_fkey FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS meta_event_log (
	id bigserial NOT NULL,
	event_key varchar(100) NOT NULL,                      -- 'purchase:<gen_orders.id>'; also the Meta event_id
	event_name varchar(50) NOT NULL,                      -- Purchase
	order_id int4 NULL,                                   -- gen_orders.id
	user_id varchar(36) NULL,                             -- NULL after the account was deleted
	org_id varchar(36) NULL,
	value numeric(12, 2) NULL,                            -- the amount WITHOUT GST (gen_invoices.base_amount)
	currency char(3) DEFAULT 'INR' NULL,
	status varchar(10) DEFAULT 'pending' NOT NULL,
	attempts int4 DEFAULT 0 NOT NULL,
	next_attempt_at timestamptz NULL,
	last_error text NULL,
	fbtrace_id varchar(100) NULL,
	created_at timestamptz DEFAULT now() NULL,
	sent_at timestamptz NULL,
	CONSTRAINT meta_event_log_pkey PRIMARY KEY (id),
	CONSTRAINT meta_event_log_event_key_key UNIQUE (event_key),
	CONSTRAINT meta_event_log_status_check CHECK (status IN ('pending', 'sent', 'failed', 'skipped'))
);
CREATE INDEX IF NOT EXISTS idx_meta_event_log_due ON meta_event_log USING btree (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_meta_event_log_created ON meta_event_log USING btree (created_at DESC);
