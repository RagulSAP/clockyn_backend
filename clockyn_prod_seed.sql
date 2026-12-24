-- ============================================================================
-- Clockyn: rows to add after creating the NEW schema  clockyn_prod
-- ============================================================================
-- Run this AFTER the schema is created from clockyn_ddl_fresh.sql (copy with  clockyn_dev  replaced by  clockyn_prod ):
--
--   $t = [IO.File]::ReadAllText('C:\POC\clockyn_backend\clockyn_ddl_fresh.sql')
--   [IO.File]::WriteAllText('C:\POC\clockyn_prod_schema.sql', ($t -replace '\bclockyn_dev\b','clockyn_prod'), (New-Object Text.UTF8Encoding $false))
--   psql -h <host> -U <user> -d <db> -v ON_ERROR_STOP=1 -f C:\POC\clockyn_prod_schema.sql
--
-- Do NOT run clockyn_ddl_fresh.sql unchanged in the database that also holds clockyn_dev: it is written for clockyn_dev.
-- The fresh file already seeds: the three roles, the ten manager permission names, the 1 / 6 / 12 month plan rows (placeholder
-- prices), Refer & Earn at 10 percent and one app_version_control row per phone type. Do not insert those again.
--
-- THIS FILE
--   Part 1  MUST DO     operator login, Razorpay key, real plan prices
--   Part 2  COPY FROM DEV  FAQs and guide videos (unchanged, so copied from the clockyn_dev schema), app version, coupons note
--   Part 3  OPTIONAL    copy operators and coupons from clockyn_dev too, commented out
--   Part 4  CHECK       read-only SELECTs to confirm the schema is ready
--
-- Replace every  <...>  value in Part 1 before running. Never commit real keys: keep a filled-in copy outside the repository.
-- Then in ECS set  DB_SCHEMA=clockyn_prod  and redeploy (keep RUN_MIGRATIONS off). To roll back, set DB_SCHEMA back to clockyn_dev.
-- ============================================================================

SET search_path TO clockyn_prod;


-- ============================================================================
-- PART 1: MUST DO
-- ============================================================================

-- 1.1 Console operator. The Console signs in with a code e-mailed to an address in this table; while it is empty nobody can sign in.
--     role_id 1 = full operator. Store the e-mail in lower case. Add one row per operator.
INSERT INTO clockyn_prod.gen_admin_login (phone_number, role_id, name, email)
VALUES ('<mobile number>', 1, '<your name>', '<your e-mail in lower case>');


-- 1.2 Razorpay key. Payments fail with "Razorpay key not found" without it.
--     The backend uses the FIRST row with status = 1 and does not look at mode, so keep exactly ONE active row.
--     Use the live key for real money; a test key (rzp_test_...) only for testing. RAZORPAY_WEBHOOK_SECRET stays an ECS variable.
INSERT INTO clockyn_prod.gen_razorpay_key (key_id, key_secret, mode, status)
VALUES ('<razorpay key id>', '<razorpay key secret>', 'live', 1);


-- 1.3 Plan prices. The fresh file seeds placeholders (Core 49, Prime 99, Elite 149 per staff per month).
--     plan_amount is the LIST price PER STAFF PER MONTH and is the same on every duration row of a plan
--     (1, 6 and 12 months; the free months are in free_months). Set your real prices, one UPDATE per plan name.
UPDATE clockyn_prod.gen_plans SET plan_amount = <core price>  WHERE plan_name = 'Core';
UPDATE clockyn_prod.gen_plans SET plan_amount = <prime price> WHERE plan_name = 'Prime';
UPDATE clockyn_prod.gen_plans SET plan_amount = <elite price> WHERE plan_name = 'Elite';


-- ============================================================================
-- PART 2: COPY FROM DEV (FAQs and guide videos are unchanged) AND APP VERSION
-- ============================================================================

-- 2.1 App version. The fresh file seeds 1.0.0 for android and ios. Raise latest_version to the build that is in the stores.
--     Leave min_supported and force_update alone unless you want to force an update.
-- UPDATE clockyn_prod.app_version_control SET latest_version = '<store version>' WHERE app_id = 'com.clockyn.app';

-- 2.2 FAQs: copied from dev (same wording, buckets, order and status). Safe to run twice: a question that already exists
--     (compared case-insensitively, unique index support_faq_question_key) is skipped. Ids are new; the order is kept by sort_order.
--     This replaces FAQ.sql, so do not run FAQ.sql or FAQ_referral_update.sql on this schema.
INSERT INTO clockyn_prod.support_faq (faq_bucket, category, question, answer, sort_order, status, created_at, updated_at)
SELECT faq_bucket, category, question, answer, sort_order, status, created_at, updated_at
FROM clockyn_dev.support_faq
ORDER BY sort_order, id
ON CONFLICT DO NOTHING;

-- 2.3 Guide videos (Console > Video Hub shows these to every customer in the app): same names and S3 paths as dev.
--     The S3 bucket is shared, so the paths work as they are. Safe to run twice: a path that is already there is skipped.
INSERT INTO clockyn_prod.support_video (video_name, s3_path, status, created_at)
SELECT d.video_name, d.s3_path, d.status, d.created_at
FROM clockyn_dev.support_video d
WHERE NOT EXISTS (SELECT 1 FROM clockyn_prod.support_video p WHERE p.s3_path = d.s3_path)
ORDER BY d.id;

-- 2.4 Coupons: gen_coupons starts empty. Add your launch coupons from Console > Coupons after you sign in, or copy them (Part 3).


-- ============================================================================
-- PART 3: OPTIONAL. Copy more rows from the existing dev schema (same database). Remove the leading "-- " to run a statement.
-- Check what is in dev first: test operators or test coupons should not be copied.
-- ============================================================================

-- Operators
-- INSERT INTO clockyn_prod.gen_admin_login (phone_number, role_id, name, email)
-- SELECT phone_number, role_id, name, email FROM clockyn_dev.gen_admin_login;

-- Coupons (coupon_id is unique: keep the ids you already use)
-- INSERT INTO clockyn_prod.gen_coupons (coupon_id, coupon_name, discount, status, discount_type, flat_amount, max_discount, min_amount, valid_from, valid_until, plan_ids)
-- SELECT coupon_id, coupon_name, discount, status, discount_type, flat_amount, max_discount, min_amount, valid_from, valid_until, plan_ids
-- FROM clockyn_dev.gen_coupons;


-- ============================================================================
-- PART 4: CHECK (read only). Expected results are in the comments.
-- ============================================================================

-- At least one operator with role_id 1.
SELECT email, role_id FROM clockyn_prod.gen_admin_login ORDER BY email;

-- Exactly ONE row with status = 1 (key_id only: the secret is never selected here).
SELECT id, key_id, mode, status FROM clockyn_prod.gen_razorpay_key ORDER BY id;

-- 9 rows: Core, Prime and Elite for 1, 6 and 12 months, with your real prices.
SELECT plan_id, plan_name, plan_month, plan_amount, free_months FROM clockyn_prod.gen_plans ORDER BY plan_id;

-- 3 roles, 10 permission names, 1 referral config row, 2 app version rows.
SELECT (SELECT count(*) FROM clockyn_prod.role_info)            AS roles,
       (SELECT count(*) FROM clockyn_prod.settings)             AS permission_names,
       (SELECT count(*) FROM clockyn_prod.referral_config)      AS referral_config,
       (SELECT count(*) FROM clockyn_prod.app_version_control)  AS app_versions,
       (SELECT count(*) FROM clockyn_prod.support_faq)          AS faqs,
       (SELECT count(*) FROM clockyn_prod.support_video)        AS videos;

-- 83 tables once the schema is created.
SELECT count(*) AS tables_in_schema FROM information_schema.tables
WHERE table_schema = 'clockyn_prod' AND table_type = 'BASE TABLE';
