"""The Meta ad tracking was removed; POST /attribution/meta stays only as a stub for the builds already in the stores.

DB-free. Run: python -m pytest tests/test_attribution.py -q
"""
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from router import attribution  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    def no_database(*args, **kwargs):
        raise AssertionError("the attribution stub must never touch the database")

    from core_functions import db_function
    monkeypatch.setattr(db_function, "get_db_connection", no_database)
    app = FastAPI()
    app.include_router(attribution.router)
    return TestClient(app)


def test_the_old_app_body_is_accepted_and_ignored(client):
    r = client.post("/attribution/meta", json={"user_id": "u1", "source": "organic"})
    assert r.status_code == 200 and r.json() == {"success": True, "message": "Attribution saved"}


def test_the_old_meta_fields_are_dropped_without_an_error(client):
    r = client.post("/attribution/meta", json={"user_id": "u1", "campaign_id": "1", "adset_id": "2", "ad_id": "3", "source": "facebook"})
    assert r.status_code == 200 and r.json()["success"] is True


def test_the_meta_report_is_gone(client):
    assert client.get("/attribution/reports/meta-attribution").status_code == 404


def test_the_module_has_no_database_code_left():
    text = (ROOT / "router" / "attribution.py").read_text(encoding="utf-8")
    for word in ("get_db_connection", "cursor", "meta_", "INSERT", "UPDATE"):
        assert word not in text, word


def test_no_backend_code_reads_or_writes_the_removed_columns():
    names = ("meta_campaign_id", "meta_adset_id", "meta_ad_id", "attribution_platform", "meta_attribution_log")
    for folder in ("router", "core_functions", "utils", "services"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for name in names:
                assert name not in text, f"{path.relative_to(ROOT)} still mentions {name}"


def test_a_new_database_has_no_meta_columns_or_table_but_keeps_install_source():
    for name in ("clockyn_ddl_latest.sql", "clockyn_ddl_fresh.sql"):
        lines = [l for l in (ROOT / name).read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("--")]
        text = "\n".join(lines)
        for gone in ("meta_attribution_log", "meta_campaign_id", "meta_adset_id", "meta_ad_id", "attribution_platform"):
            assert gone not in text, f"{name}: {gone}"
        assert "install_source varchar(255)" in text                   # broadcasts and analytics still use it


def test_the_drop_statements_for_existing_databases_are_there_but_not_run():
    lines = (ROOT / "clockyn_ddl_latest.sql").read_text(encoding="utf-8").splitlines()
    drops = [l for l in lines if "DROP" in l and "meta" in l.lower() or "attribution_platform" in l and "DROP" in l]
    assert len(drops) == 5 and all(l.startswith("-- ") for l in drops)        # commented out: nothing runs
    assert not any(l.startswith("DROP") and "install_source" in l for l in lines)


def test_the_unused_meta_conversions_api_module_and_its_settings_are_gone():
    assert not (ROOT / "services" / "meta_events.py").exists()
    for name in (".env.example", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for variable in ("META_ACCESS_TOKEN", "META_PIXEL_ID", "META_APP_ID", "META_CLIENT_TOKEN"):
            assert variable not in text, f"{name}: {variable}"
