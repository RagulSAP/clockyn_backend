"""End-to-end check of the server-side Meta (Conversions API) milestone events. Run where the backend runs (same environment / .env),
from the backend folder. Never prints secrets, advertising ids or payloads: only status, HTTP status, trace id and counts.

    python scripts/meta_verify.py <org_id>
        READ-ONLY. <org_id> is the company id (org_info.org_id) of the test company. Checks that CompleteRegistration, CompanyActivated and
        FirstPunchIn each have a meta_event_log row with status 'sent', HTTP 200 and events_received >= 1. Also tells you why a row is not
        there yet (pending_identity = the owner's device identity has not been saved; failed = Meta's error). Exit code 0 only when all pass.
    python scripts/meta_verify.py <org_id> --expect-test      also require test_event = true  (sent with META_CAPI_TEST_EVENT_CODE)
    python scripts/meta_verify.py <org_id> --expect-prod      also require test_event = false (sent without a test code)
    python scripts/meta_verify.py --reset-failed
        puts every FAILED milestone row (and the rows stuck on the old no_meta_identity error) back to pending_identity with 0 attempts so
        they are sent again when the owner's identity arrives. Same event_id, so Meta never gets a duplicate. Asks nothing: run it knowingly.
"""
import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

MILESTONE_EVENTS = ("CompleteRegistration", "CompanyActivated", "FirstPunchIn")


def events_received(meta_response_json: Any) -> Optional[int]:
    """events_received from the stored Meta response (a JSON object or its text); None when absent or unreadable."""
    data = meta_response_json
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return None
    if isinstance(data, dict) and isinstance(data.get("events_received"), int):
        return data["events_received"]
    return None


def judge(rows: List[Dict[str, Any]], expect_test: Optional[bool] = None) -> Tuple[bool, List[str]]:
    """(all_passed, one report line per expected event). `rows` are meta_event_log rows of ONE company."""
    by_name = {r["event_name"]: r for r in rows}
    ok_all, lines = True, []
    for name in MILESTONE_EVENTS:
        row = by_name.get(name)
        if row is None:
            ok_all = False
            lines.append(f"FAIL  {name}: no meta_event_log row (the milestone did not happen, or the backend did not record it)")
            continue
        got = events_received(row.get("meta_response_json"))
        problems = []
        if row["status"] != "sent":
            reason = {"pending_identity": "owner device identity not saved yet (log in on the new app build)",
                      "pending": "waiting to be sent (next scheduler tick)",
                      "skipped": "skipped: %s" % row.get("last_error")}.get(row["status"], "failed: %s" % row.get("last_error"))
            problems.append("status %s (%s)" % (row["status"], reason))
        if row.get("http_status") != 200:
            problems.append("http_status %s" % row.get("http_status"))
        if got is None or got < 1:
            problems.append("events_received %s" % got)
        if expect_test is not None and bool(row.get("test_event")) != expect_test:
            problems.append("test_event is %s, expected %s" % (bool(row.get("test_event")), expect_test))
        if problems:
            ok_all = False
            lines.append(f"FAIL  {name}: " + "; ".join(problems))
        else:
            lines.append(f"PASS  {name}: sent, HTTP 200, events_received {got}, test_event {bool(row.get('test_event'))}, "
                         f"attempts {row.get('attempts')}, fbtrace_id {row.get('fbtrace_id')}")
    return ok_all, lines


SELECT_SQL = """SELECT event_name, status, http_status, meta_response_json, test_event, attempts, last_error, fbtrace_id
                FROM meta_event_log WHERE org_id = %s AND event_name = ANY(%s)"""
RESET_SQL = """UPDATE meta_event_log SET status = 'pending_identity', next_attempt_at = NULL, attempts = 0, last_error = NULL, updated_at = now()
               WHERE event_name = ANY(%s) AND (status = 'failed' OR last_error = 'no_meta_identity')
               RETURNING event_key"""


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify / reset the Meta milestone events.")
    parser.add_argument("org_id", nargs="?")
    parser.add_argument("--expect-test", action="store_true")
    parser.add_argument("--expect-prod", action="store_true")
    parser.add_argument("--reset-failed", action="store_true")
    args = parser.parse_args(argv)
    if not args.org_id and not args.reset_failed:
        parser.error("give an org_id, or --reset-failed")

    from psycopg2.extras import RealDictCursor
    from core_functions.db_function import get_db_connection, return_connection
    conn = get_db_connection()
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        if args.reset_failed:
            cursor.execute(RESET_SQL, (list(MILESTONE_EVENTS),))
            keys = [r["event_key"] for r in cursor.fetchall()]
            conn.commit()
            print("Reset %d row(s) to pending_identity." % len(keys))
            for key in keys:
                print("  " + key)
            return 0
        cursor.execute(SELECT_SQL, (args.org_id, list(MILESTONE_EVENTS)))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.rollback()
    finally:
        return_connection(conn)
    expect = True if args.expect_test else False if args.expect_prod else None
    passed, lines = judge(rows, expect)
    print("\n".join(lines))
    print("\nRESULT: " + ("ALL PASSED" if passed else "NOT YET: see the FAIL lines above"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
