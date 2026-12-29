"""Console > Account deletion: the operator route that deletes an owner's account (`DELETE /company/deletion-requests/{user_id}`).

The Console used to call the owner-only app route `DELETE /company/delete-account/{user_id}` with its operator token. With REQUIRE_AUTH on that is
a 401, and the Console treats any 401 as the end of the session, so deleting an organisation signed the operator out and deleted nothing.
DB-free: a small fake plays the one SELECT; `delete_user_account` is replaced (its own behaviour is covered in tests/test_data_lifecycle.py).
Run: python -m pytest tests/test_process_deletion_request.py -q
"""
import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core_functions import company_functions as cf  # noqa: E402


class FakeCursor:
    def __init__(self, pending):
        self.pending, self.sql, self.closed = pending, [], False

    def execute(self, sql, params=()):
        self.sql.append((" ".join(sql.split()), params))

    def fetchone(self):
        return {"ok": 1} if self.pending else None

    def close(self):
        self.closed = True


class FakeConn:
    def __init__(self, cursor):
        self.cur = cursor

    def cursor(self, **_kw):
        return self.cur


@pytest.fixture
def env(monkeypatch):
    state = {"deleted": [], "returned": 0, "pending": True}

    def make_conn():
        return FakeConn(state.setdefault("cur", FakeCursor(state["pending"])))

    async def fake_delete(user_id):
        state["deleted"].append(user_id)
        return {"success": True, "message": "Account and all related data deleted successfully"}

    monkeypatch.setattr(cf, "get_db_connection", make_conn)
    monkeypatch.setattr(cf, "return_connection", lambda _c: state.__setitem__("returned", state["returned"] + 1))
    monkeypatch.setattr(cf, "delete_user_account", fake_delete)
    return state


def test_a_pending_request_is_deleted_through_the_normal_deletion(env):
    out = asyncio.run(cf.process_deletion_request("owner-1"))
    assert out["success"] is True
    assert env["deleted"] == ["owner-1"]
    sql, params = env["cur"].sql[0]
    assert "FROM account_deletion_requests" in sql and "status = 'pending'" in sql and params == ("owner-1",)
    assert env["returned"] == 1                                                   # the connection went back before the long deletion


def test_an_account_without_a_pending_request_is_refused_and_nothing_is_deleted(env):
    env["pending"] = False
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cf.process_deletion_request("someone-else"))
    assert exc.value.status_code == 404 and "No pending deletion request" in exc.value.detail
    assert env["deleted"] == []                                                   # this operator route cannot delete an arbitrary account
    assert env["returned"] == 1


def test_a_database_error_on_the_check_is_a_500_and_deletes_nothing(env, monkeypatch):
    class Boom(FakeCursor):
        def execute(self, sql, params=()):
            raise RuntimeError("db down")
    env["cur"] = Boom(True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cf.process_deletion_request("owner-1"))
    assert exc.value.status_code == 500
    assert env["deleted"] == [] and env["returned"] == 1
