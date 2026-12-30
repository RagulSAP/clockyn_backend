"""Console > Organizations > Delete > Hard delete: `DELETE /gen-dashboard/organizations/{org_id}` with mode "hard" deletes the organisation COMPLETELY
(billing and every other row included, whatever ACCOUNT_DELETE_ANONYMISE says). The default mode "soft" only marks it deleted (see
tests/test_soft_delete_organization_pg.py). DB-free: a scripted fake cursor answers the three lookups; the deletion helpers are replaced (their SQL
is covered by tests/test_data_lifecycle.py and, against a real database, by tests/test_soft_delete_organization_pg.py).
Run: python -m pytest tests/test_delete_organization.py -q
"""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core_functions import company_functions as cf  # noqa: E402


class Cursor:
    """Answers the lookups by their SQL text; remembers everything else."""

    def __init__(self, org, siblings, staff):
        self.org, self.siblings, self.staff = org, siblings, staff
        self.sql, self._rows = [], []

    def execute(self, sql, params=()):
        s = " ".join(sql.split())
        self.sql.append((s, params))
        if s.startswith("SELECT org_id, parent_id FROM org_info WHERE org_id"):
            self._rows = [self.org] if self.org else []
        elif s.startswith("SELECT org_id FROM org_info WHERE parent_id"):
            self._rows = [{"org_id": o} for o in self.siblings]
        elif s.startswith("SELECT user_id FROM users WHERE parent_id"):
            self._rows = [{"user_id": u} for u in self.staff]
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class Conn:
    def __init__(self, cur, log):
        self.cur, self.log = cur, log

    def cursor(self, **_kw):
        return self.cur

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")


@pytest.fixture
def world(monkeypatch):
    w = {"log": [], "user_deletions": [], "org_deletions": [], "purges": [], "faces": [], "logouts": [], "anonymise": False,
         "org": {"org_id": "orgA", "parent_id": "owner"}, "siblings": ["orgA"], "staff": ["s1", "s2"]}
    cur_holder = {}

    def make_conn():
        cur_holder["cur"] = Cursor(w["org"], w["siblings"], w["staff"])
        return Conn(cur_holder["cur"], w["log"])

    def fake_hard_delete_account(cursor, uid, purge_residue=False):
        w["user_deletions"].append((uid, purge_residue))
        return [uid, "s1", "s2"]

    monkeypatch.setattr(cf, "get_db_connection", make_conn)
    monkeypatch.setattr(cf, "return_connection", lambda _c: None)
    monkeypatch.setattr(cf, "_hard_delete_account", fake_hard_delete_account)
    monkeypatch.setattr(cf, "_purge_org_residue", lambda cur, org_ids, user_ids: w["purges"].append((list(org_ids), list(user_ids))))
    monkeypatch.setattr(cf, "_hard_delete_org", lambda cur, org_id: (w["org_deletions"].append(org_id), ["s1", "s2"])[1])
    monkeypatch.setattr(cf, "account_delete_anonymises", lambda: w["anonymise"])
    monkeypatch.setattr(cf.data_lifecycle, "remove_face_data", lambda uid: w["faces"].append(uid))
    import core_functions.referral_functions as rf
    monkeypatch.setattr(rf, "delete_org_referral_data", lambda cur, ids: w["log"].append(("referral", list(ids))))
    import core_functions.session_registry as sr

    async def fake_logout(uid):
        w["logouts"].append(uid)
    monkeypatch.setattr(sr, "force_logout_user", fake_logout)
    return w


def test_the_owners_only_organization_is_deleted_completely_with_the_owner(world):
    out = asyncio.run(cf.delete_organization("orgA", "ops@clockyn"))
    assert out["success"] is True
    assert world["user_deletions"] == [("owner", True)]          # the owner's whole account, WITH the billing and the other leftover rows
    assert world["org_deletions"] == []                          # (the helper removes the organisation, its staff and the owner)
    assert world["log"].count("commit") == 1                     # one transaction
    assert world["faces"] == ["owner", "s1", "s2"] and world["logouts"] == ["s1", "s2"]   # live sessions of its staff end at once


def test_one_of_several_organizations_deletes_only_that_one_and_keeps_the_owner(world):
    world["siblings"] = ["orgA", "orgB"]
    out = asyncio.run(cf.delete_organization("orgA", "ops@clockyn"))
    assert out["success"] is True and "deleted successfully" in out["message"]
    assert world["user_deletions"] == []                         # the owner and orgB stay
    assert world["org_deletions"] == ["orgA"]
    assert ("referral", ["orgA"]) in world["log"] and world["log"].count("commit") == 1
    assert world["purges"] == [(["orgA"], ["s1", "s2"])]         # billing and the other leftover rows of THAT organisation go too
    assert world["faces"] == ["s1", "s2"] and world["logouts"] == ["s1", "s2"]


def test_the_hard_delete_is_complete_even_when_the_account_deletion_anonymises(world):
    """ACCOUNT_DELETE_ANONYMISE is for the app-side account deletion; the Console's Hard delete promises nothing is left."""
    world["anonymise"] = True
    world["siblings"] = ["orgA", "orgB"]
    out = asyncio.run(cf.delete_organization("orgA", "ops@clockyn"))
    assert out["success"] is True and world["org_deletions"] == ["orgA"] and world["purges"] == [(["orgA"], ["s1", "s2"])]
    world["org_deletions"].clear(); world["purges"].clear()
    world["siblings"] = ["orgA"]
    asyncio.run(cf.delete_organization("orgA", "ops@clockyn"))
    assert world["user_deletions"] == [("owner", True)]


def test_an_unknown_organization_is_a_404_and_nothing_is_deleted(world):
    world["org"] = None
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cf.delete_organization("nope", "ops@clockyn"))
    assert exc.value.status_code == 404
    assert world["user_deletions"] == [] and world["org_deletions"] == []


def test_an_organization_with_no_owner_on_record_is_still_deleted(world):
    world["org"] = {"org_id": "orgA", "parent_id": None}
    out = asyncio.run(cf.delete_organization("orgA", "ops@clockyn"))
    assert out["success"] is True and world["org_deletions"] == ["orgA"] and world["user_deletions"] == []


def test_a_failure_while_deleting_rolls_back_and_keeps_the_organization(world, monkeypatch):
    world["siblings"] = ["orgA", "orgB"]

    def boom(cur, org_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(cf, "_hard_delete_org", boom)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cf.delete_organization("orgA", "ops@clockyn"))
    assert exc.value.status_code == 500 and "rollback" in world["log"] and "commit" not in world["log"]
    assert world["faces"] == [] and world["logouts"] == []       # nobody is signed out for a deletion that did not happen


def test_the_console_route_calls_the_complete_deletion_not_the_status_switch(monkeypatch):
    from router import gen_dashboard as gd
    seen = {}

    async def fake(org_id, changed_by):
        seen["args"] = (org_id, changed_by)
        return {"success": True}

    async def not_this(*_a, **_k):
        raise AssertionError("the hard delete route must not call the soft delete or the status switch")
    monkeypatch.setattr(cf, "delete_organization", fake)
    monkeypatch.setattr(gd, "update_org_status", not_this)
    monkeypatch.setattr(gd, "soft_delete_organization", not_this)
    out = asyncio.run(gd.delete_org("orgA", gd.OrgDeleteRequest(changed_by="ops@clockyn", mode="hard")))
    assert out == {"success": True} and seen["args"] == ("orgA", "ops@clockyn")


def test_the_delete_route_defaults_to_the_reversible_soft_delete(monkeypatch):
    from router import gen_dashboard as gd
    seen = {}

    async def soft(org_id, changed_by):
        seen["soft"] = (org_id, changed_by)
        return {"success": True}

    async def not_this(*_a, **_k):
        raise AssertionError("a soft delete must not remove anything")
    monkeypatch.setattr(gd, "soft_delete_organization", soft)
    monkeypatch.setattr(cf, "delete_organization", not_this)
    assert gd.OrgDeleteRequest(changed_by="ops").mode == "soft"                         # no mode sent: the safe, reversible one
    assert asyncio.run(gd.delete_org("orgA", gd.OrgDeleteRequest(changed_by="ops@clockyn", mode="soft"))) == {"success": True}
    assert seen["soft"] == ("orgA", "ops@clockyn")
    with pytest.raises(Exception):
        gd.OrgDeleteRequest(changed_by="ops", mode="purge")                              # only "soft" or "hard"


def test_the_restore_and_deleted_list_routes_call_their_functions(monkeypatch):
    from router import gen_dashboard as gd
    seen = {}

    async def restore(org_id, changed_by):
        seen["restore"] = (org_id, changed_by)
        return {"success": True}

    async def listing():
        return [{"org_id": "orgA"}]
    monkeypatch.setattr(gd, "restore_organization", restore)
    monkeypatch.setattr(gd, "get_deleted_organizations", listing)
    assert asyncio.run(gd.restore_org("orgA", gd.OrgStatusRequest(changed_by="ops@clockyn"))) == {"success": True}
    assert seen["restore"] == ("orgA", "ops@clockyn")
    assert asyncio.run(gd.deleted_organizations()) == [{"org_id": "orgA"}]
