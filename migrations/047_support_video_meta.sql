-- 047: Video Hub guide videos carry a duration, a thumbnail and a short description (GET /support/videos, Console > Videos).
-- Apply with the target schema on the search_path, e.g.
--   python migrate.py <schema> migrations/047_support_video_meta.sql
-- Idempotent (ADD COLUMN IF NOT EXISTS), unqualified names, three NULLable columns: existing rows stay valid with NULLs and nothing is
-- deleted or changed. The same columns are in clockyn_ddl_latest.sql (CREATE: support_video). Run it BEFORE (or with) the new backend,
-- which selects the columns; the old backend ignores them, so the old app keeps working.
--
-- duration_seconds  length of the video in seconds (the Console reads it from the file in the browser); NULL = unknown
-- thumbnail_path    S3 key of the poster image, always below guide_videos/thumbs/ (the backend enforces it); NULL = none
-- description       one or two lines shown under the title in the app (max 300 characters); NULL = none
ALTER TABLE support_video ADD COLUMN IF NOT EXISTS duration_seconds int4 NULL CONSTRAINT support_video_duration_check CHECK (duration_seconds IS NULL OR duration_seconds BETWEEN 0 AND 86400);
ALTER TABLE support_video ADD COLUMN IF NOT EXISTS thumbnail_path varchar(300) NULL;
ALTER TABLE support_video ADD COLUMN IF NOT EXISTS description varchar(300) NULL;
