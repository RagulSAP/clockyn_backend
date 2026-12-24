"""DB-free tests for Console > App versions (router/app_versions.py, core_functions/app_version_functions.py), migration 045 and the
`--schema` option of scripts/build_fresh_ddl.py. The table is an in-memory fake that understands the few statements the module runs.
Run: python -m pytest tests/test_app_versions.py -q
"""
import copy
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core_functions import app_version_functions as avf  # noqa: E402
from core_functions import operator_auth  # noqa: E402
from core_functions import version_function as vf  # noqa: E402
from router import app_versions as av_router  # noqa: E402
from utils import branding  # noqa: E402

APP = "com.clockyn.app"


class FakeTable:
    """app_version_control rows plus the statements of avf. commit() keeps the rows, rollback() restores the last committed ones."""

    def __init__(self, rows=None, fail=False):
        self.rows = rows or []
        self.saved = copy.deepcopy(self.rows)
        self.fail = fail
        self.next_id = max([r["id"] for r in self.rows] or [0]) + 1
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.returned = 0

    def add(self, platform, version, minimum="1.0.0", force=False, message=None, status=1, by=None, app_id=APP):
        row = {"id": self.next_id, "app_id": app_id, "platform": platform, "latest_version": version, "min_supported": minimum,
               "force_update": force, "message": message, "status": status, "created_by": by,
               "updated_at": datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)}
        self.next_id += 1
        self.rows.append(row)
        self.saved = copy.deepcopy(self.rows)
        return row


class FakeCursor:
    def __init__(self, table):
        self.t = table
        self.result = []

    def execute(self, sql, params=None):
        if self.t.fail:
            raise RuntimeError("secret db detail")
        sql = " ".join(sql.split())
        self.t.statements.append((sql, params))
        rows = self.t.rows
        if sql.startswith("SELECT id, app_id, platform") and "status = 1" in sql and "ORDER BY" not in sql:
            self.result = [r for r in rows if r["app_id"] == params[0] and r["status"] == 1]
        elif sql.startswith("SELECT id, app_id, platform") and "ORDER BY id DESC LIMIT 200" in sql:
            self.result = sorted([r for r in rows if r["app_id"] == params[0]], key=lambda r: -r["id"])[:200]
        elif sql.startswith("SELECT id, latest_version, min_supported FROM app_version_control WHERE app_id = %s AND platform = %s AND status = 1"):
            self.result = [r for r in rows if r["app_id"] == params[0] and r["platform"] == params[1] and r["status"] == 1][:1]
        elif sql.startswith("UPDATE app_version_control SET status = 0"):
            for r in rows:
                if r["id"] == params[0]:
                    r["status"] = 0
            self.result = []
        elif sql.startswith("INSERT INTO app_version_control"):
            app_id, platform, latest, minimum, force, message, created_by = params
            assert not [r for r in rows if r["app_id"] == app_id and r["platform"] == platform and r["status"] == 1], "two active rows"
            row = {"id": self.t.next_id, "app_id": app_id, "platform": platform, "latest_version": latest, "min_supported": minimum,
                   "force_update": force, "message": message, "status": 1, "created_by": created_by,
                   "updated_at": datetime(2026, 12, 2, 9, 30, tzinfo=timezone.utc)}
            self.t.next_id += 1
            rows.append(row)
            self.result = [row]
        elif sql.startswith("SELECT id, app_id, platform") and "WHERE id = %s FOR UPDATE" in sql:
            self.result = [r for r in rows if r["id"] == params[0]]
        elif sql.startswith("UPDATE app_version_control SET min_supported"):
            minimum, force, message, version_id = params
            for r in rows:
                if r["id"] == version_id:
                    r.update(min_supported=minimum, force_update=force, message=message)
                    self.result = [r]
        else:
            raise AssertionError("unexpected statement: " + sql)

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return list(self.result)

    def close(self):
        pass


class FakeConn:
    def __init__(self, table):
        self.t = table

    def cursor(self, cursor_factory=None):
        return FakeCursor(self.t)

    def commit(self):
        self.t.commits += 1
        self.t.saved = copy.deepcopy(self.t.rows)

    def rollback(self):
        self.t.rollbacks += 1
        self.t.rows[:] = copy.deepcopy(self.t.saved)


@pytest.fixture
def make(monkeypatch):
    for name in ("APP_ID", "ANDROID_STORE_URL", "IOS_STORE_URL", "APP_PLAY_STORE_LINK", "APP_APP_STORE_LINK"):
        monkeypatch.delenv(name, raising=False)

    def build(table, operator="Boss@Clockyn.com"):
        conn = FakeConn(table)
        monkeypatch.setattr(av_router, "get_db_connection", lambda: conn)
        monkeypatch.setattr(av_router, "return_connection", lambda c: setattr(table, "returned", table.returned + 1))
        monkeypatch.setattr(av_router, "operator_id", lambda request: operator)
        app = FastAPI()
        app.include_router(av_router.router)
        app.dependency_overrides[operator_auth.require_operator] = lambda: "session"
        app.dependency_overrides[operator_auth.require_operator_super] = lambda: "session"
        return TestClient(app)

    return build


def two_current():
    t = FakeTable()
    t.add("android", "1.0.0", by="a@x.co")
    t.add("ios", "1.0.0", by="a@x.co")
    return t


def post(client, **body):
    body.setdefault("platforms", ["android", "ios"])
    body.setdefault("version", "1.0.1")
    return client.post("/app-versions", json=body)


# ---- list --------------------------------------------------------------------------------------------------------
def test_list_when_empty(make):
    r = make(FakeTable()).get("/app-versions")
    assert r.status_code == 200
    assert r.json() == {"success": True, "app_id": APP, "current": {"android": None, "ios": None}, "history": [],
                        "store_urls": {"android": None, "ios": None}}


def test_list_shows_current_history_newest_first_store_links_and_app_id_from_the_environment(make, monkeypatch):
    monkeypatch.setenv("APP_ID", "com.example.other")
    monkeypatch.setenv("ANDROID_STORE_URL", "https://play.example/a")
    monkeypatch.setenv("IOS_STORE_URL", "https://apps.example/i")
    t = FakeTable()
    t.add("android", "1.0.0", status=0, app_id="com.example.other")
    t.add("android", "1.0.1", status=1, app_id="com.example.other")
    t.add("ios", "1.0.0", app_id="com.example.other")
    t.add("android", "9.9.9", app_id=APP)                      # another app: never listed
    body = make(t).get("/app-versions").json()
    assert body["app_id"] == "com.example.other"
    assert [r["latest_version"] for r in body["history"]] == ["1.0.0", "1.0.1", "1.0.0"] and body["history"][0]["platform"] == "ios"
    assert body["current"]["android"]["latest_version"] == "1.0.1" and body["current"]["ios"]["latest_version"] == "1.0.0"
    assert body["history"][0]["updated_at"].startswith("2026-12-01T10:00:00")
    assert body["store_urls"] == {"android": "https://play.example/a", "ios": "https://apps.example/i"}


def test_the_history_is_limited_but_the_current_rows_always_come(make):
    t = FakeTable()
    t.add("android", "1.0.0")                                   # id 1 = current, the oldest
    for n in range(250):
        t.add("ios", f"2.0.{n}", status=0)
    body = make(t).get("/app-versions").json()
    assert len(body["history"]) == 200 and body["current"]["android"]["id"] == 1


# ---- add ---------------------------------------------------------------------------------------------------------
def test_first_release_for_both_platforms(make):
    t = FakeTable()
    r = post(make(t), version="1.0.2")
    assert r.status_code == 200
    created = r.json()["created"]
    assert [c["platform"] for c in created] == ["android", "ios"]
    for c in created:
        assert (c["latest_version"], c["min_supported"], c["force_update"], c["message"], c["status"]) == ("1.0.2", "1.0.0", False, None, 1)
        assert c["created_by"] == "boss@clockyn.com" and c["app_id"] == APP
    assert t.commits == 1 and t.rollbacks == 0 and t.returned == 1


def test_a_new_release_replaces_the_current_one_and_keeps_the_history(make):
    t = two_current()
    r = post(make(t), platforms=["android"], version="1.0.3", min_supported="1.0.2", force_update=True, message="  Please update  ")
    assert r.status_code == 200
    row = r.json()["created"][0]
    assert (row["latest_version"], row["min_supported"], row["force_update"], row["message"]) == ("1.0.3", "1.0.2", True, "Please update")
    android = [x for x in t.rows if x["platform"] == "android"]
    assert [(x["latest_version"], x["status"]) for x in android] == [("1.0.0", 0), ("1.0.3", 1)]
    assert [(x["latest_version"], x["status"]) for x in t.rows if x["platform"] == "ios"] == [("1.0.0", 1)]   # iPhone untouched


def test_the_minimum_is_kept_when_not_sent(make):
    t = FakeTable()
    t.add("android", "1.0.0", minimum="1.0.1")
    assert post(make(t), platforms=["android"], version="1.0.4").json()["created"][0]["min_supported"] == "1.0.1"
    assert post(make(t), platforms=["android"], version="1.0.5", min_supported="").json()["created"][0]["min_supported"] == "1.0.1"


def test_the_same_version_is_a_409(make):
    t = two_current()
    r = post(make(t), platforms=["ios"], version="1.0.0")
    assert (r.status_code, r.json()["detail"]) == (409, "version 1.0.0 is already the current version for ios")
    assert len(t.rows) == 2 and t.rollbacks == 1


def test_a_lower_version_needs_allow_lower(make):
    t = FakeTable()
    t.add("android", "1.0.5")
    r = post(make(t), platforms=["android"], version="1.0.2")
    assert r.status_code == 400
    assert r.json()["detail"] == "version 1.0.2 is lower than the current 1.0.5 for android; tick allow_lower to roll back"
    assert len(t.rows) == 1
    ok = post(make(t), platforms=["android"], version="1.0.2", allow_lower=True)
    assert ok.status_code == 200 and [x["status"] for x in t.rows] == [0, 1]


def test_one_failing_platform_saves_nothing(make):
    t = FakeTable()
    t.add("android", "1.0.0")
    t.add("ios", "2.0.0")
    r = post(make(t), version="1.5.0")                         # fine for android, lower for iOS
    assert r.status_code == 400 and "for ios" in r.json()["detail"]
    assert [(x["platform"], x["latest_version"], x["status"]) for x in t.rows] == [("android", "1.0.0", 1), ("ios", "2.0.0", 1)]
    assert not any(s.startswith(("INSERT", "UPDATE")) for s, _ in t.statements)        # all rules run before the first write


@pytest.mark.parametrize("version", ["", "abc", "1.0.0.0.0", "1..2", "-1", "1.0.0-beta", "v1.0", "1.0 .1", "1234567.0", "1" * 21])
def test_bad_versions_are_400(make, version):
    t = FakeTable()
    r = post(make(t), version=version)
    assert (r.status_code, r.json()["detail"]) == (400, "version must be a number like 1.0.3") and t.rows == []


def test_the_minimum_must_be_a_version_and_not_above_the_release(make):
    c = make(FakeTable())
    assert post(c, min_supported="x1").json()["detail"] == "min_supported must be a number like 1.0.0"
    assert post(c, version="1.0.2", min_supported="1.0.3").json()["detail"] == "min_supported must not be higher than the version"
    t = FakeTable()
    t.add("android", "3.0.0", minimum="3.0.0")                 # a kept minimum above the rolled-back release is refused too
    r = post(make(t), platforms=["android"], version="2.0.0", allow_lower=True)
    assert (r.status_code, r.json()["detail"]) == (400, "min_supported must not be higher than the version")


@pytest.mark.parametrize("platforms", [[], ["web"], ["android", "web"], "android"])
def test_bad_platforms(make, platforms):
    r = post(make(FakeTable()), platforms=platforms)
    assert r.status_code in (400, 422)
    if r.status_code == 400:
        assert r.json()["detail"] == "platforms must be android and/or ios"


def test_platforms_are_normalised_and_deduplicated(make):
    created = post(make(FakeTable()), platforms=["IOS", "ios", " android", "Android "]).json()["created"]
    assert [c["platform"] for c in created] == ["android", "ios"]


def test_the_message_is_trimmed_limited_and_may_be_blank(make):
    c = make(FakeTable())
    assert post(c, message="x" * 501).json()["detail"] == "message is too long (500 characters at most)"
    assert post(c, message="x" * 500).status_code == 200
    assert post(make(FakeTable()), message="   ").json()["created"][0]["message"] is None


def test_created_by_is_empty_when_the_operator_is_unknown(make):
    r = post(make(FakeTable(), operator=None))
    assert r.json()["created"][0]["created_by"] is None


def test_a_database_error_is_a_generic_500(make):
    t = FakeTable(fail=True)
    c = make(t)
    for r in (c.get("/app-versions"), post(c), c.patch("/app-versions/1", json={"force_update": True})):
        assert r.status_code == 500 and "secret" not in r.text
    assert t.returned == 3


# ---- edit --------------------------------------------------------------------------------------------------------
def test_edit_the_current_row(make):
    t = FakeTable()
    row = t.add("android", "1.0.4", minimum="1.0.0", message="old")
    r = make(t).patch(f"/app-versions/{row['id']}", json={"min_supported": "1.0.3", "force_update": True, "message": None})
    assert r.status_code == 200
    out = r.json()["row"]
    assert (out["min_supported"], out["force_update"], out["message"], out["latest_version"]) == ("1.0.3", True, None, "1.0.4")
    assert t.commits == 1


def test_edit_only_changes_the_fields_that_were_sent(make):
    t = FakeTable()
    row = t.add("ios", "1.0.4", minimum="1.0.2", force=True, message="keep")
    out = make(t).patch(f"/app-versions/{row['id']}", json={"force_update": False}).json()["row"]
    assert (out["min_supported"], out["force_update"], out["message"]) == ("1.0.2", False, "keep")


def test_edit_rules(make):
    t = FakeTable()
    old = t.add("android", "1.0.0", status=0)
    cur = t.add("android", "1.0.4")
    c = make(t)
    assert c.patch("/app-versions/999", json={"force_update": True}).status_code == 404
    r = c.patch(f"/app-versions/{old['id']}", json={"force_update": True})
    assert (r.status_code, r.json()["detail"]) == (409, "Only the current version can be edited")
    assert c.patch(f"/app-versions/{cur['id']}", json={}).status_code == 400
    r = c.patch(f"/app-versions/{cur['id']}", json={"min_supported": "1.0.5"})
    assert (r.status_code, r.json()["detail"]) == (400, "min_supported must not be higher than the version")
    assert c.patch(f"/app-versions/{cur['id']}", json={"min_supported": "bad"}).json()["detail"] == "min_supported must be a number like 1.0.0"
    assert c.patch(f"/app-versions/{cur['id']}", json={"message": "x" * 501}).status_code == 400
    assert c.patch("/app-versions/abc", json={"force_update": True}).status_code == 422


# ---- who may call it ---------------------------------------------------------------------------------------------
def _dependencies(method):
    for route in av_router.router.routes:
        if method in route.methods:
            return [d.dependency for d in route.dependencies]


def test_reads_need_an_operator_and_writes_need_the_main_admin():
    assert _dependencies("GET") == [operator_auth.require_operator]
    assert _dependencies("POST") == [operator_auth.require_operator_super]
    assert _dependencies("PATCH") == [operator_auth.require_operator_super]


def test_without_a_credential_nothing_works(monkeypatch):
    for name in ("OPERATOR_API_KEY", "OPERATOR_ENFORCE", "REQUIRE_AUTH", "AUTH_TOKEN_SECRET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(av_router, "get_db_connection", lambda: pytest.fail("the database must not be reached"))
    app = FastAPI()
    app.include_router(av_router.router)
    client = TestClient(app)
    assert client.post("/app-versions", json={"platforms": ["ios"], "version": "1.0.1"}).status_code in (401, 403, 503)
    assert client.patch("/app-versions/1", json={"force_update": True}).status_code in (401, 403, 503)


# ---- the app id and the store link are server settings -----------------------------------------------------------
def test_app_id_setting(monkeypatch):
    monkeypatch.delenv("APP_ID", raising=False)
    assert branding.app_id() == "com.clockyn.app"
    monkeypatch.setenv("APP_ID", " com.example.app ")
    assert branding.app_id() == "com.example.app"


def test_the_version_check_reads_the_active_row_of_the_app_id_from_the_table(monkeypatch):
    monkeypatch.setenv("ANDROID_STORE_URL", "https://play.example/a")
    t = FakeTable()
    t.add("android", "1.0.0", status=0)
    cur = t.add("android", "1.2.0", minimum="1.1.0", force=True)

    class VersionCursor:
        def execute(self, sql, params=None):
            self.sql = " ".join(sql.split())
            assert "status = 1" in self.sql
            self.row = {k: cur[k] for k in ("latest_version", "min_supported", "force_update", "message")}

        def fetchone(self):
            return self.row

    out = vf.check_app_version(VersionCursor(), "android", "1.0.5", APP)
    assert out == {"update_required": True, "latest_version": "1.2.0", "force_update": True, "message": None,
                   "store_url": "https://play.example/a"}


# ---- the table definition, migration 045 and the builder -------------------------------------------------------
def _read(name):
    return (ROOT / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _table(text, schema):
    return re.search(r"CREATE TABLE " + schema + r"\.app_version_control \(.*?\n\);\n", text, re.S).group(0)


@pytest.mark.parametrize("name,schema", [("clockyn_ddl_latest.sql", "clockyn_dev"), ("clockyn_ddl_fresh.sql", "clockyn_prod")])
def test_the_table_is_a_release_history_without_a_store_url(name, schema):
    text = _read(name)
    table = _table(text, schema)
    assert "status int2 DEFAULT 1 NOT NULL" in table and "created_by varchar(255) NULL" in table
    assert "CHECK (status IN (0, 1))" in table
    assert "store_url" not in table and "UNIQUE (app_id, platform)" not in table
    assert ("CREATE UNIQUE INDEX app_version_control_active_key ON " + schema +
            ".app_version_control USING btree (app_id, platform) WHERE status = 1;") in text
    seed = re.search(r"INSERT INTO " + schema + r"\.app_version_control .*?;\n", text, re.S).group(0)
    assert "store_url" not in seed and "ON CONFLICT (app_id, platform) WHERE status = 1 DO NOTHING;" in seed


def test_migration_045_is_idempotent_and_changes_no_data():
    sql = _read("migrations/045_app_version_history.sql")
    code = "\n".join(l for l in sql.splitlines() if not l.lstrip().startswith("--"))
    assert "ADD COLUMN IF NOT EXISTS status int2 NOT NULL DEFAULT 1" in code and "ADD COLUMN IF NOT EXISTS created_by" in code
    assert "DROP CONSTRAINT IF EXISTS app_version_control_app_platform_key" in code
    assert "CREATE UNIQUE INDEX IF NOT EXISTS app_version_control_active_key" in code and "WHERE status = 1" in code
    assert not re.search(r"(?i)\b(DELETE|TRUNCATE|DROP\s+TABLE|DROP\s+COLUMN)\b", code) and "clockyn_dev" not in sql
    assert "store_url" not in code


def test_the_run_once_block_adds_the_history_but_never_drops_store_url_by_itself():
    text = _read("clockyn_ddl_latest.sql")
    block = text[text.index("-- ─── ALTER: release history on app_version_control"):]
    active = [l for l in block.splitlines() if l.strip() and not l.lstrip().startswith("--")]
    assert any("ADD COLUMN IF NOT EXISTS status" in l for l in active)
    assert not any("store_url" in l for l in active)
    assert any(l.startswith("-- ALTER TABLE clockyn_dev.app_version_control DROP COLUMN IF EXISTS store_url;") for l in block.splitlines())


def _builder(*args):
    return subprocess.run([sys.executable, "-I", str(ROOT / "scripts" / "build_fresh_ddl.py"), *args], capture_output=True, text=True)


def test_the_builder_can_write_the_file_for_another_schema(tmp_path):
    out = tmp_path / "prod.sql"
    done = _builder("--schema", "clockyn_stage", "--out", str(out))
    assert done.returncode == 0, done.stderr
    text = out.read_text(encoding="utf-8")
    assert "clockyn_dev" not in text and "clockyn_prod" not in text and "CREATE SCHEMA IF NOT EXISTS clockyn_stage;" in text
    assert "CREATE TABLE clockyn_stage.app_version_control (" in text
    assert text.replace("clockyn_stage", "clockyn_prod") == _read("clockyn_ddl_fresh.sql")      # the committed file is the clockyn_prod one


def test_the_builder_refuses_a_bad_schema_name_and_check_with_options(tmp_path):
    assert _builder("--schema", "Bad-Name").returncode == 2
    assert _builder("--check", "--schema", "clockyn_stage").returncode == 2
    assert _builder("--check", "--out", str(tmp_path / "x.sql")).returncode == 2
    assert _builder("--check").returncode == 0
