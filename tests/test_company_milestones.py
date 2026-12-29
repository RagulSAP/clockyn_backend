"""DB-free tests for the once-per-company milestones (CompanyActivated, FirstPunchIn): core_functions/company_milestones.py,
the additive keys of POST /addstaff/ (staff_count, company_activated) and of the face punch-in (first_punch_in).
A small stateful fake cursor plays `users` (a count) and `company_milestone` (a set); the real ON CONFLICT semantics across two
connections are in tests/test_company_milestones_pg.py (skipped unless a test database is configured).
Run: python -m pytest tests/test_company_milestones.py -q
"""
import asyncio
import importlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import test_face_tier_a as T  # noqa: E402  (its stubs and fakes: the same fake connection / face service the punch tests use)
from test_face_tier_a import db, _env, punch  # noqa: E402,F401  (fixtures and helper)

from core_functions import add_staff_function as af  # noqa: E402
from core_functions import company_milestones as cm  # noqa: E402
from core_functions import data_lifecycle as dl  # noqa: E402


class World:
    """Shared state of the fake database: the active staff count and the claimed milestones."""

    def __init__(self, staff=0):
        self.staff = staff
        self.milestones = set()
        self.commits = 0
        self.rollbacks = 0
        self.break_milestone = False       # INSERT INTO company_milestone raises


class Cursor:
    def __init__(self, world):
        self.w = world
        self.sql = []
        self.last = []
        self.rowcount = -1

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.sql.append((s, params))
        self.last = []
        if s.startswith("INSERT INTO company_milestone"):
            if self.w.break_milestone:
                raise RuntimeError("database is gone")
            key = tuple(params)
            self.rowcount = 0 if key in self.w.milestones else 1
            self.w.milestones.add(key)
        elif s.startswith("INSERT INTO users "):
            self.w.staff += 1
        elif "SELECT COUNT(*) AS cnt FROM users" in s:
            self.last = [{"cnt": self.w.staff}]
        elif "SELECT dept_id FROM dept_info WHERE dept_name = 'General'" in s:
            self.last = [{"dept_id": "d0"}]

    def fetchone(self):
        return self.last.pop(0) if self.last else None

    def close(self):
        pass


class Conn:
    def __init__(self, world):
        self.w = world
        self.cur = Cursor(world)

    def cursor(self, cursor_factory=None):
        return self.cur

    def commit(self):
        self.w.commits += 1

    def rollback(self):
        self.w.rollbacks += 1


# -- claim() and the threshold ------------------------------------------------------------------------------------------
def test_claim_is_true_only_for_the_call_that_inserted_the_row():
    w = World()
    cur = Cursor(w)
    assert cm.claim(cur, "org1", cm.COMPANY_ACTIVATED) is True
    assert cm.claim(cur, "org1", cm.COMPANY_ACTIVATED) is False            # duplicate / re-login / reinstall
    assert cm.claim(cur, "org1", cm.FIRST_PUNCH_IN) is True                # another milestone of the same company
    assert cm.claim(cur, "org2", cm.COMPANY_ACTIVATED) is True            # another company
    sql, params = cur.sql[0]
    assert "ON CONFLICT (org_id, milestone) DO NOTHING" in sql and params == ("org1", "company_activated")


def test_the_active_staff_count_is_the_one_of_the_plan_limit():
    cur = Cursor(World(staff=4))
    assert cm.count_active_staff(cur, "org1") == 4
    sql, params = cur.sql[0]
    assert "role_id IN (2,3) AND status = 1" in sql and "m.role_id = 2" in sql and params == ("org1", "org1")


@pytest.fixture
def reload_cm(monkeypatch):
    def load(value):
        if value is None:
            monkeypatch.delenv("ACTIVATION_STAFF_THRESHOLD", raising=False)
        else:
            monkeypatch.setenv("ACTIVATION_STAFF_THRESHOLD", value)
        return importlib.reload(cm).ACTIVATION_STAFF_THRESHOLD
    yield load
    monkeypatch.delenv("ACTIVATION_STAFF_THRESHOLD", raising=False)
    importlib.reload(cm)


@pytest.mark.parametrize("raw,expected", [(None, 3), ("", 3), ("5", 5), (" 10 ", 10), ("1", 1),
                                          ("0", 3), ("-2", 3), ("abc", 3), ("2.5", 3)])
def test_threshold_comes_from_the_environment_and_falls_back_to_3(reload_cm, raw, expected):
    assert reload_cm(raw) == expected


# -- add_staff ----------------------------------------------------------------------------------------------------------
def _req(n, mobile=True):
    return af.AddStaffRequest(name=f"S{n}", emp_id=f"E{n}", mobile_number=f"900000000{n}" if mobile else "",
                              email=f"s{n}@x.in", user_id="org1")


@pytest.fixture
def staff_env(monkeypatch):
    from core_functions import whatsapp_service as wa
    monkeypatch.setattr(wa, "send_employee_onboard_whatsapp", lambda **k: True)
    monkeypatch.setattr(cm, "ACTIVATION_STAFF_THRESHOLD", 3)
    w = World()
    conn = Conn(w)
    monkeypatch.setattr(af, "get_db_connection", lambda: conn)
    monkeypatch.setattr(af, "return_connection", lambda c: None)
    monkeypatch.setenv("USER_AUTH", "otp")
    return w


def add(n, **kw):
    return asyncio.run(af.add_staff(_req(n, **kw)))


def test_company_activated_is_true_once_when_the_threshold_is_first_reached(staff_env):
    out = [add(n) for n in (1, 2, 3, 4)]
    assert [r["staff_count"] for r in out] == [1, 2, 3, 4]
    assert [r["company_activated"] for r in out] == [False, False, True, False]
    assert all(r["success"] is True and r["message"] == "Staff added successfully!" and r["user_id"] for r in out)   # old keys stay
    assert staff_env.milestones == {("org1", "company_activated")}


def test_delete_and_re_add_never_repeats_company_activated(staff_env):
    for n in (1, 2, 3):
        add(n)
    staff_env.staff -= 2                                  # two staff deleted: the count drops to 1
    assert add(4)["company_activated"] is False and add(5)["company_activated"] is False
    assert add(6)["staff_count"] == 4 and staff_env.milestones == {("org1", "company_activated")}
    staff_env.staff = 2                                   # ... and back over the threshold once more
    assert add(7)["company_activated"] is False


def test_the_threshold_is_the_named_constant(staff_env, monkeypatch):
    monkeypatch.setattr(cm, "ACTIVATION_STAFF_THRESHOLD", 2)
    assert [add(n)["company_activated"] for n in (1, 2, 3)] == [False, True, False]


def test_the_early_return_without_a_mobile_number_has_the_same_keys(staff_env, monkeypatch):
    monkeypatch.setenv("USER_AUTH", "email")
    r = [add(n, mobile=False) for n in (1, 2, 3)][-1]
    assert r["staff_count"] == 3 and r["company_activated"] is True and r["success"] is True


def test_the_milestone_is_written_after_the_staff_commit_with_its_own_commit(staff_env):
    add(1)
    assert staff_env.commits == 2 and staff_env.rollbacks == 0


def test_a_failure_in_the_milestone_code_never_breaks_staff_creation(staff_env):
    staff_env.staff = 2
    staff_env.break_milestone = True
    r = add(3)
    assert r["success"] is True and r["staff_count"] == 3 and r["company_activated"] is False
    assert staff_env.staff == 3 and staff_env.commits == 1 and staff_env.rollbacks == 1   # the staff row stays committed
    staff_env.break_milestone = False
    assert add(4)["company_activated"] is True            # nothing was recorded, so the next add can still claim it


def test_a_failure_while_counting_gives_a_null_count_and_no_flag(staff_env, monkeypatch):
    calls = {"n": 0}

    def flaky(cursor, org_id):
        calls["n"] += 1
        if calls["n"] == 1:                              # the plan-limit check of assert_staff_capacity: fine
            return 0
        raise RuntimeError("count failed")               # the milestone count after the commit
    monkeypatch.setattr(cm, "count_active_staff", flaky)
    r = add(1)
    assert r["success"] is True and r["staff_count"] is None and r["company_activated"] is False


# -- face punch-in ------------------------------------------------------------------------------------------------------
@pytest.fixture
def milestones(monkeypatch):
    world = {"claimed": set(), "fail": False}
    real_execute = T.FakeCursor.execute

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        if s.startswith("INSERT INTO company_milestone"):
            self.st["sqls"].append(s)
            if world["fail"]:
                raise RuntimeError("database is gone")
            self.rowcount = 0 if tuple(params) in world["claimed"] else 1
            world["claimed"].add(tuple(params))
            return
        real_execute(self, sql, params)
    monkeypatch.setattr(T.FakeCursor, "execute", execute)
    return world


def test_first_punch_in_is_true_only_once_per_company(db, milestones):
    first, second = punch(), punch()
    assert first["success"] and first["first_punch_in"] is True
    assert second["success"] and second["first_punch_in"] is False        # a duplicate / the next day / a re-login
    assert milestones["claimed"] == {("o1", "first_punch_in")}
    assert first["code"] == "ok" and first["attendance_id"] == 42          # the old keys stay


def test_first_punch_in_is_claimed_after_the_attendance_commit(db, milestones):
    punch()
    sqls = db["sqls"]
    assert sqls.index(next(s for s in sqls if s.startswith("INSERT INTO company_milestone"))) > \
        sqls.index(next(s for s in sqls if "INSERT INTO attendance" in s))
    assert db["commits"] == 2 and db["rollbacks"] == 0                      # the punch, then the flag


def test_punch_out_has_no_first_punch_in_key(db, milestones):
    now = datetime.now(timezone.utc)
    db["record"] = {"id": 7, "punch_in": now - timedelta(hours=2), "attendance_date": now.date()}
    r = punch("punch_out")
    assert r["success"] is True and "first_punch_in" not in r and not milestones["claimed"]


def test_a_failure_in_the_milestone_code_never_breaks_the_punch(db, milestones):
    milestones["fail"] = True
    r = punch()
    assert r["success"] is True and r["code"] == "ok" and r["first_punch_in"] is False
    assert db["commits"] == 1 and db["rollbacks"] == 1                      # the punch stays committed
    milestones["fail"] = False
    assert punch()["first_punch_in"] is True                                # nothing was recorded, so the next punch-in can still claim it


# -- account deletion ---------------------------------------------------------------------------------------------------
def test_account_deletion_clears_the_company_milestones():
    cur = Cursor(World())
    dl.anonymise_user_row(cur, "org1", datetime(2026, 12, 1))
    assert ("DELETE FROM company_milestone WHERE org_id = %s", ("org1",)) in cur.sql
