"""DB-free / S3-free tests of the Video Hub details (migration 047): duration, thumbnail and description of a guide video.
The database is a small recording fake and ml.s3 is stubbed (no network). Run: python -m pytest tests/test_support_video_meta.py -q
"""
import asyncio
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core_functions import support_video_functions as svf  # noqa: E402

THUMB = "guide_videos/thumbs/abc_poster.png"
VIDEO = "guide_videos/abc_intro.mp4"


def run(coro):
    return asyncio.run(coro)


class FakeCursor:
    """Answers each execute() with the next scripted result and records (sql, params)."""

    def __init__(self, db):
        self.db = db
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        self.db.statements.append((sql, params))
        self.current = self.db.script.pop(0) if self.db.script else None
        self.rowcount = self.db.rowcount

    def fetchall(self):
        return self.current or []

    def fetchone(self):
        return self.current


class FakeDb:
    def __init__(self, script=None, rowcount=1):
        self.script, self.rowcount = list(script or []), rowcount
        self.statements, self.commits, self.rollbacks = [], 0, 0

    def cursor(self, **_kw):
        return FakeCursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def s3(monkeypatch):
    import ml.s3 as m
    calls = {"presigned": [], "deleted": [], "puts": [], "fail_presign": set(), "fail_delete": False}

    def presign(key, expires_in=21600):
        calls["presigned"].append(key)
        if key in calls["fail_presign"]:
            raise RuntimeError("boom")
        return f"https://s3.test/{key}?sig=1"

    def delete(key):
        calls["deleted"].append(key)
        if calls["fail_delete"]:
            raise RuntimeError("boom")

    def put(key, content_type, expires_in=3600):
        calls["puts"].append((key, content_type))
        return f"https://s3.test/put/{key}"

    monkeypatch.setattr(m, "S3_BUCKET", "bkt")
    monkeypatch.setattr(m, "get_support_video_url", presign)
    monkeypatch.setattr(m, "delete_s3_object", delete)
    monkeypatch.setattr(m, "create_support_video_upload_url", put)
    return calls


@pytest.fixture
def db(monkeypatch):
    def install(script=None, rowcount=1):
        fake = FakeDb(script, rowcount)
        monkeypatch.setattr(svf, "get_db_connection", lambda: fake)
        monkeypatch.setattr(svf, "return_connection", lambda c: None)
        return fake
    return install


# ------------------------------------------------------------------------------------------------ migration / DDL text
def test_migration_047_is_additive_and_idempotent():
    sql = (ROOT / "migrations" / "047_support_video_meta.sql").read_text(encoding="utf-8")
    code = "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--"))
    alters = re.findall(r"(?i)ALTER TABLE support_video ADD COLUMN IF NOT EXISTS (\w+) ([^;]+);", code)
    assert [a[0] for a in alters] == ["duration_seconds", "thumbnail_path", "description"]
    assert "int4 NULL" in alters[0][1] and "BETWEEN 0 AND 86400" in alters[0][1]
    assert "varchar(300) NULL" in alters[1][1] and "varchar(300) NULL" in alters[2][1]
    assert not re.search(r"(?i)\b(DROP|DELETE|TRUNCATE|NOT NULL|BEGIN|COMMIT)\b", code)
    assert "clockyn_dev" not in code                      # unqualified: the schema comes from the search path


def test_latest_ddl_has_the_columns_in_the_create_and_the_alters():
    ddl = (ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8").replace("\r\n", "\n")
    create = re.search(r"CREATE TABLE IF NOT EXISTS clockyn_dev\.support_video \((.*?)\n\);", ddl, re.S).group(1)
    for col in ("duration_seconds int4 NULL", "thumbnail_path varchar(300) NULL", "description varchar(300) NULL",
                "CONSTRAINT support_video_duration_check CHECK (duration_seconds IS NULL OR duration_seconds BETWEEN 0 AND 86400)"):
        assert col in create
    for col in ("duration_seconds", "thumbnail_path", "description"):
        assert f"ALTER TABLE clockyn_dev.support_video ADD COLUMN IF NOT EXISTS {col} " in ddl


# ------------------------------------------------------------------------------------------------ key helpers
def test_thumbnail_keys_are_below_the_thumbs_prefix_and_traversal_is_refused():
    key = svf.new_thumb_key(r"C:\x\My Poster.PNG")
    assert key.startswith("guide_videos/thumbs/") and key.endswith("_My_Poster.png")
    assert svf.is_guide_video_key(key) and svf.is_guide_thumb_key(key)
    assert svf.new_thumb_key("").endswith("_thumbnail")
    assert not svf.is_guide_thumb_key("guide_videos/a.mp4")
    assert not svf.is_guide_thumb_key("guide_videos/thumbs/")
    assert not svf.is_guide_thumb_key("guide_videos/thumbs/../../known_faces/x.png")
    assert not svf.is_guide_thumb_key("known_faces/thumbs/x.png")
    assert not svf.is_guide_thumb_key(None)


# ------------------------------------------------------------------------------------------------ app list
def _row(i=1, **kw):
    row = {"id": i, "video_name": f"V{i}", "s3_path": f"guide_videos/v{i}.mp4", "duration_seconds": None, "thumbnail_path": None,
           "description": None, "created_at": None}
    row.update(kw)
    return row


def test_app_list_has_the_new_fields_and_the_old_filter_and_order(s3, db):
    when = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
    fake = db([[_row(1, duration_seconds=125, thumbnail_path=THUMB, description="How to start", created_at=when)]])
    assert run(svf.get_active_support_videos()) == [{
        "id": 1, "name": "V1", "url": "https://s3.test/guide_videos/v1.mp4?sig=1", "duration_seconds": 125,
        "thumbnail_url": f"https://s3.test/{THUMB}?sig=1", "description": "How to start", "created_at": "2026-12-01T09:30:00+00:00"}]
    sql = fake.statements[0][0]
    assert sql.endswith("FROM support_video WHERE status = 1 ORDER BY id")
    for col in ("duration_seconds", "thumbnail_path", "description", "created_at"):
        assert col in sql


def test_app_list_old_rows_give_nulls(s3, db):
    db([[_row(1), _row(2, duration_seconds=0)]])
    a, b = run(svf.get_active_support_videos())
    assert (a["duration_seconds"], a["thumbnail_url"], a["description"], a["created_at"]) == (None, None, None, None)
    assert b["duration_seconds"] == 0                     # 0 is a value, not "missing"
    assert s3["presigned"] == ["guide_videos/v1.mp4", "guide_videos/v2.mp4"]       # no thumbnail presign without a key


def test_app_list_keeps_the_video_when_only_the_thumbnail_presign_fails(s3, db):
    s3["fail_presign"].add(THUMB)
    db([[_row(1, thumbnail_path=THUMB)]])
    [video] = run(svf.get_active_support_videos())
    assert video["url"].startswith("https://s3.test/guide_videos/v1.mp4") and video["thumbnail_url"] is None


def test_app_list_still_skips_a_video_whose_own_presign_fails(s3, db):
    s3["fail_presign"].add("guide_videos/v1.mp4")
    db([[_row(1), _row(2)]])
    assert [v["id"] for v in run(svf.get_active_support_videos())] == [2]


# ------------------------------------------------------------------------------------------------ operator list
def test_operator_list_returns_details_thumbnail_preview_and_view_count(s3, db):
    fake = db([[dict(_row(1, thumbnail_path=THUMB, duration_seconds=60, description="d"), status=1, view_count=3)]])
    [row] = run(svf.list_all_support_videos())
    assert row["view_count"] == 3 and row["duration_seconds"] == 60 and row["description"] == "d"
    assert row["thumbnail_path"] == THUMB and row["thumbnail_url"] == f"https://s3.test/{THUMB}?sig=1"
    assert row["url"].endswith("?sig=1")
    assert "s.thumbnail_path" in fake.statements[0][0] and "COUNT(v.id) AS view_count" in fake.statements[0][0]


def test_operator_list_thumbnail_presign_failure_is_tolerated(s3, db):
    s3["fail_presign"].add(THUMB)
    db([[dict(_row(1, thumbnail_path=THUMB), status=1, view_count=0)]])
    [row] = run(svf.list_all_support_videos())
    assert row["thumbnail_url"] is None and row["url"]


# ------------------------------------------------------------------------------------------------ upload url
def test_upload_url_video_is_unchanged(s3):
    out = run(svf.create_video_upload_url(svf.VideoUploadUrlRequest(filename="a b.mp4", content_type="video/mp4")))
    assert out["s3_path"].startswith("guide_videos/") and not out["s3_path"].startswith("guide_videos/thumbs/")
    assert out["kind"] == "video" and out["content_type"] == "video/mp4" and out["upload_url"]
    assert s3["puts"] == [(out["s3_path"], "video/mp4")]


def test_upload_url_thumbnail_returns_a_thumbs_key(s3):
    for ctype in ("image/jpeg", "image/png", "IMAGE/WEBP"):
        out = run(svf.create_video_upload_url(svf.VideoUploadUrlRequest(filename="../../p.png", content_type=ctype, kind="thumbnail")))
        assert out["s3_path"].startswith("guide_videos/thumbs/") and ".." not in out["s3_path"] and out["kind"] == "thumbnail"
        assert svf.is_guide_thumb_key(out["s3_path"])
    assert [c for _, c in s3["puts"]] == ["image/jpeg", "image/png", "image/webp"]


@pytest.mark.parametrize("kind,ctype", [
    ("thumbnail", "video/mp4"), ("thumbnail", "image/gif"), ("thumbnail", "image/svg+xml"), ("thumbnail", "text/html"), ("thumbnail", ""),
    ("video", "image/png"), ("video", "application/pdf"), ("other", "image/png"), ("other", "video/mp4")])
def test_upload_url_rejects_a_content_type_that_does_not_fit_the_kind(s3, kind, ctype):
    with pytest.raises(HTTPException) as e:
        run(svf.create_video_upload_url(svf.VideoUploadUrlRequest(filename="x", content_type=ctype, kind=kind)))
    assert e.value.status_code == 400 and s3["puts"] == []


def test_upload_url_kind_null_means_video(s3):
    out = run(svf.create_video_upload_url(svf.VideoUploadUrlRequest(filename="a.mp4", content_type="video/mp4", kind=None)))
    assert out["kind"] == "video"


# ------------------------------------------------------------------------------------------------ create
def _created(**kw):
    row = {"id": 7, "video_name": "Intro", "s3_path": VIDEO, "status": 1, "created_at": None,
           "duration_seconds": None, "thumbnail_path": None, "description": None}
    row.update(kw)
    return row


def test_create_without_details_stores_nulls(s3, db):
    fake = db([_created()])
    out = run(svf.create_support_video(svf.VideoCreateRequest(video_name=" Intro ", s3_path=VIDEO)))
    assert fake.statements[0][1] == ("Intro", VIDEO, None, None, None) and fake.commits == 1
    assert out["video"]["thumbnail_url"] is None and out["success"] is True


def test_create_with_details(s3, db):
    fake = db([_created(duration_seconds=90, thumbnail_path=THUMB, description="Hello")])
    out = run(svf.create_support_video(svf.VideoCreateRequest(
        video_name="Intro", s3_path=VIDEO, duration_seconds=90, thumbnail_path=f"  /{THUMB} ", description="  Hello  ")))
    assert fake.statements[0][1] == ("Intro", VIDEO, 90, THUMB, "Hello")
    assert out["video"]["thumbnail_url"] == f"https://s3.test/{THUMB}?sig=1"


def test_create_blank_description_and_thumbnail_become_null(s3, db):
    fake = db([_created()])
    run(svf.create_support_video(svf.VideoCreateRequest(video_name="Intro", s3_path=VIDEO, description="   ", thumbnail_path="")))
    assert fake.statements[0][1] == ("Intro", VIDEO, None, None, None)


@pytest.mark.parametrize("field,value", [
    ("duration_seconds", -1), ("duration_seconds", 86401),
    ("description", "x" * 301),
    ("thumbnail_path", "guide_videos/abc.mp4"),                       # a video key is not a thumbnail
    ("thumbnail_path", "known_faces/u1/face.png"),
    ("thumbnail_path", "guide_videos/thumbs/../x.png"),
    ("thumbnail_path", "guide_videos/thumbs/"),
    ("thumbnail_path", "guide_videos/thumbs/" + "a" * 290)])
def test_create_validation(s3, db, field, value):
    fake = db([_created()])
    with pytest.raises(HTTPException) as e:
        run(svf.create_support_video(svf.VideoCreateRequest(video_name="Intro", s3_path=VIDEO, **{field: value})))
    assert e.value.status_code == 400 and fake.statements == []


def test_create_edges_are_accepted(s3, db):
    fake = db([_created()])
    run(svf.create_support_video(svf.VideoCreateRequest(video_name="Intro", s3_path=VIDEO, duration_seconds=86400, description="x" * 300)))
    assert fake.statements[0][1][2] == 86400 and len(fake.statements[0][1][4]) == 300
    fake = db([_created()])
    run(svf.create_support_video(svf.VideoCreateRequest(video_name="Intro", s3_path=VIDEO, duration_seconds=0)))
    assert fake.statements[0][1][2] == 0


# ------------------------------------------------------------------------------------------------ update
def _upd(**body):
    return svf.VideoUpdateRequest.model_validate(body)


def test_update_changes_only_the_sent_fields(s3, db):
    fake = db()
    run(svf.update_support_video(3, _upd(description="  New text ")))
    assert fake.statements == [("UPDATE support_video SET description = %s WHERE id = %s", ("New text", 3))]
    assert s3["deleted"] == []


def test_update_with_nothing_is_still_a_400(s3, db):
    db()
    with pytest.raises(HTTPException) as e:
        run(svf.update_support_video(3, _upd()))
    assert e.value.status_code == 400


def test_update_clears_description_and_duration(s3, db):
    for body in ({"description": ""}, {"description": None}):
        fake = db()
        run(svf.update_support_video(3, _upd(**body)))
        assert fake.statements[0][1] == (None, 3)
    fake = db()
    run(svf.update_support_video(3, _upd(duration_seconds=None)))
    assert fake.statements[0][0] == "UPDATE support_video SET duration_seconds = %s WHERE id = %s" and fake.statements[0][1] == (None, 3)


def test_update_sets_several_fields_and_replaces_the_thumbnail(s3, db):
    old = "guide_videos/thumbs/old.png"
    fake = db([{"thumbnail_path": old}])
    run(svf.update_support_video(3, _upd(video_name="N", status=0, duration_seconds=75, thumbnail_path=THUMB, description="d")))
    select, update = fake.statements
    assert "FOR UPDATE" in select[0]
    assert update[0] == ("UPDATE support_video SET video_name = %s, status = %s, duration_seconds = %s, description = %s, "
                         "thumbnail_path = %s WHERE id = %s")
    assert update[1] == ("N", 0, 75, "d", THUMB, 3)
    assert s3["deleted"] == [old] and fake.commits == 1


def test_update_clearing_the_thumbnail_deletes_the_old_object(s3, db):
    for body in ({"thumbnail_path": None}, {"thumbnail_path": ""}):
        s3["deleted"].clear()
        fake = db([{"thumbnail_path": THUMB}])
        run(svf.update_support_video(3, _upd(**body)))
        assert fake.statements[1][1] == (None, 3) and s3["deleted"] == [THUMB]


def test_update_with_the_same_thumbnail_deletes_nothing(s3, db):
    db([{"thumbnail_path": THUMB}])
    run(svf.update_support_video(3, _upd(thumbnail_path=THUMB)))
    assert s3["deleted"] == []


def test_update_thumbnail_delete_failure_never_fails_the_update(s3, db):
    s3["fail_delete"] = True
    db([{"thumbnail_path": "guide_videos/thumbs/old.png"}])
    assert run(svf.update_support_video(3, _upd(thumbnail_path=THUMB))) == {"success": True}


def test_update_never_deletes_an_old_value_outside_the_thumbs_prefix(s3, db):
    db([{"thumbnail_path": "known_faces/u1/face.npy"}])
    run(svf.update_support_video(3, _upd(thumbnail_path=THUMB)))
    assert s3["deleted"] == []


@pytest.mark.parametrize("body", [
    {"duration_seconds": -5}, {"duration_seconds": 86401}, {"description": "y" * 301},
    {"thumbnail_path": "guide_videos/x.mp4"}, {"thumbnail_path": "guide_videos/thumbs/../../x"}, {"thumbnail_path": "other/thumbs/x.png"}])
def test_update_validation(s3, db, body):
    fake = db([{"thumbnail_path": THUMB}])
    with pytest.raises(HTTPException) as e:
        run(svf.update_support_video(3, _upd(**body)))
    assert e.value.status_code == 400 and fake.statements == [] and s3["deleted"] == []


def test_update_unknown_video_is_404_and_deletes_nothing(s3, db):
    fake = db([None])                                       # the SELECT ... FOR UPDATE finds no row
    with pytest.raises(HTTPException) as e:
        run(svf.update_support_video(99, _upd(thumbnail_path=THUMB)))
    assert e.value.status_code == 404 and fake.rollbacks == 1 and s3["deleted"] == []
    fake = db(rowcount=0)
    with pytest.raises(HTTPException) as e:
        run(svf.update_support_video(99, _upd(description="x")))
    assert e.value.status_code == 404


# ------------------------------------------------------------------------------------------------ delete
def test_delete_removes_the_video_and_the_thumbnail_objects(s3, db):
    fake = db([{"s3_path": VIDEO, "thumbnail_path": THUMB}])
    assert run(svf.delete_support_video(5)) == {"success": True}
    assert fake.statements[0][0] == "DELETE FROM support_video WHERE id = %s RETURNING s3_path, thumbnail_path"
    assert s3["deleted"] == [VIDEO, THUMB]


def test_delete_without_a_thumbnail_only_deletes_the_video(s3, db):
    db([{"s3_path": VIDEO, "thumbnail_path": None}])
    run(svf.delete_support_video(5))
    assert s3["deleted"] == [VIDEO]


def test_delete_succeeds_even_when_s3_fails(s3, db):
    s3["fail_delete"] = True
    db([{"s3_path": VIDEO, "thumbnail_path": THUMB}])
    assert run(svf.delete_support_video(5)) == {"success": True}
    assert s3["deleted"] == [VIDEO, THUMB]                   # the video failure did not stop the thumbnail attempt


def test_delete_never_touches_a_thumbnail_value_outside_the_thumbs_prefix(s3, db):
    db([{"s3_path": VIDEO, "thumbnail_path": "known_faces/u1/face.npy"}])
    run(svf.delete_support_video(5))
    assert s3["deleted"] == [VIDEO]


def test_delete_unknown_video_is_404(s3, db):
    db([None])
    with pytest.raises(HTTPException) as e:
        run(svf.delete_support_video(5))
    assert e.value.status_code == 404 and s3["deleted"] == []
