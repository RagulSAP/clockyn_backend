"""The Meta verification script's judging logic (no database, no network). Run: python -m pytest tests/test_meta_verify.py -q"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts import meta_verify as V  # noqa: E402


def _row(name, status="sent", http=200, resp='{"events_received": 1, "fbtrace_id": "T"}', test=True):
    return {"event_name": name, "status": status, "http_status": http, "meta_response_json": resp, "test_event": test,
            "attempts": 1, "last_error": None, "fbtrace_id": "T"}


def _all(**kw):
    return [_row(n, **kw) for n in V.MILESTONE_EVENTS]


def test_all_three_sent_passes():
    ok, lines = V.judge(_all())
    assert ok and all(line.startswith("PASS") for line in lines)


def test_events_received_zero_or_missing_fails_even_with_http_200():
    assert not V.judge(_all(resp='{"events_received": 0}'))[0]
    assert not V.judge(_all(resp=None))[0]
    assert not V.judge(_all(resp="not json"))[0]


def test_non_200_or_unsent_fails_and_explains():
    ok, lines = V.judge([_row("CompleteRegistration", status="pending_identity", http=None, resp=None)] + _all()[1:])
    assert not ok and "owner device identity not saved yet" in lines[0]
    ok, lines = V.judge([_row("CompleteRegistration", status="failed", http=400)] + _all()[1:])
    assert not ok and "http_status 400" in lines[0]


def test_missing_row_fails():
    ok, lines = V.judge(_all()[:2])
    assert not ok and lines[2].startswith("FAIL  FirstPunchIn")


def test_expect_test_and_prod_flags():
    assert V.judge(_all(test=True), expect_test=True)[0]
    assert not V.judge(_all(test=True), expect_test=False)[0]
    assert V.judge(_all(test=False), expect_test=False)[0]
    assert not V.judge(_all(test=False), expect_test=True)[0]


def test_events_received_accepts_dict_and_text():
    assert V.events_received({"events_received": 2}) == 2
    assert V.events_received('{"events_received": 1}') == 1
    assert V.events_received(None) is None
