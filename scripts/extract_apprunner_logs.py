#!/usr/bin/env python3
"""Run a CloudWatch Logs Insights search on the App Runner application log group."""

import csv
import os
import re
import time
from pathlib import Path

import boto3
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY")
SEARCH_STRING = "phone_number="
PHONE_NUMBER_PATTERN = re.compile(r"phone_number=([0-9]{10})(?![0-9])", re.IGNORECASE)

LOG_GROUP_NAME = "/aws/apprunner/punchapp_prod/1c8f34e28bcd46ff8057e900ec5d18a3/application"
DEFAULT_REGION = "ap-south-1"
START_TIME = 0  # Unix seconds; zero searches all retained events.
QUERY_LIMIT = 10_000
OUTPUT_CSV = Path(__file__).resolve().parents[1] / "apprunner_phone_numbers.csv"


def main() -> None:
    if not AWS_ACCESS_KEY_ID or not AWS_SECRET_ACCESS_KEY:
        raise ValueError("Set AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY in the repository .env file.")
    if not SEARCH_STRING:
        raise ValueError("Set SEARCH_STRING in this file first.")

    region = os.getenv("AWS_DEFAULT_REGION", DEFAULT_REGION)
    session = boto3.Session(
        region_name=region,
        aws_access_key_id=AWS_ACCESS_KEY_ID,
        aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
    )
    print("Checking AWS credentials and account...", flush=True)
    account_id = session.client("sts").get_caller_identity()["Account"]
    logs = session.client("logs")

    end_time = int(time.time())
    escaped_search = re.escape(SEARCH_STRING).replace("/", r"\/")
    query = (
        "fields @timestamp, @message\n"
        f"| filter @message like /{escaped_search}/\n"
        "| sort @timestamp desc\n"
        f"| limit {QUERY_LIMIT}"
    )
    print(
        f"Starting Logs Insights query in account {account_id}, region {region}; "
        f"log group: {LOG_GROUP_NAME}; search: {SEARCH_STRING!r}.",
        flush=True,
    )
    started = logs.start_query(
        logGroupName=LOG_GROUP_NAME,
        startTime=START_TIME,
        endTime=end_time,
        queryString=query,
        limit=QUERY_LIMIT,
    )
    query_id = started["queryId"]
    print("Query started; waiting for results...", flush=True)

    previous_status = None
    while True:
        response = logs.get_query_results(queryId=query_id)
        status = response.get("status", "Unknown")
        if status != previous_status:
            print(f"Query status: {status}", flush=True)
            previous_status = status
        if status not in ("Scheduled", "Running"):
            break
        time.sleep(2)

    if status != "Complete":
        raise RuntimeError(f"CloudWatch Logs Insights query ended with status {status!r}.")

    extracted = []
    results = response.get("results", [])
    for row in results:
        fields = {item["field"]: item.get("value", "") for item in row}
        timestamp = fields.get("@timestamp", "")
        message = fields.get("@message", "")
        for match in PHONE_NUMBER_PATTERN.finditer(message):
            extracted.append((timestamp, match.group(1)))

    with OUTPUT_CSV.open("w", newline="", encoding="utf-8") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(("timestamp", "phone_number"))
        writer.writerows(extracted)

    print(
        f"Finished: checked {len(results):,} matching log event(s), extracted "
        f"{len(extracted):,} 10-digit phone number(s).",
        flush=True,
    )
    print(f"CSV written to: {OUTPUT_CSV}", flush=True)


if __name__ == "__main__":
    main()
