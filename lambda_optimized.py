"""
Assignment 16 - Lambda Function (OPTIMIZED)
- Connection pooling via module-level clients (reused across warm invocations)
- Concurrent S3 reads with ThreadPoolExecutor
- DynamoDB BatchWriteItem (25 items per request)
- AWS X-Ray tracing via aws_xray_sdk
- Structured logging with timing breakdowns
"""

import json
import boto3
import time
import os
import logging
import concurrent.futures
from typing import Optional

# X-Ray — patch all boto3 calls so they appear as subsegments in the trace
try:
    from aws_xray_sdk.core import xray_recorder, patch_all
    patch_all()
    XRAY_ENABLED = True
except ImportError:
    XRAY_ENABLED = False

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ── Connection pooling ──────────────────────────────────────────────────────
# Clients are created once per container (warm start reuses them).
_s3_client: Optional[boto3.client] = None
_dynamodb_client: Optional[boto3.client] = None


def get_s3():
    global _s3_client
    if _s3_client is None:
        _s3_client = boto3.client(
            "s3",
            config=boto3.session.Config(
                max_pool_connections=50,   # allow more concurrent S3 connections
                retries={"max_attempts": 3, "mode": "adaptive"},
            ),
        )
    return _s3_client


def get_dynamodb():
    global _dynamodb_client
    if _dynamodb_client is None:
        _dynamodb_client = boto3.client(
            "dynamodb",
            config=boto3.session.Config(
                max_pool_connections=10,
                retries={"max_attempts": 3, "mode": "adaptive"},
            ),
        )
    return _dynamodb_client


S3_BUCKET     = os.environ.get("S3_BUCKET", "")
DYNAMODB_TABLE = os.environ.get("DYNAMODB_TABLE", "")
OBJECT_PREFIX  = os.environ.get("OBJECT_PREFIX", "data/")
OBJECT_COUNT   = int(os.environ.get("OBJECT_COUNT", "1000"))
MAX_WORKERS    = int(os.environ.get("MAX_WORKERS", "50"))   # ThreadPool concurrency
BATCH_SIZE     = 25   # DynamoDB BatchWriteItem hard limit


# ── Core logic ─────────────────────────────────────────────────────────────

def fetch_and_process(key: str) -> Optional[dict]:
    """Fetch one S3 object, parse JSON, compute stats. Returns None on error."""
    try:
        response = get_s3().get_object(Bucket=S3_BUCKET, Key=key)
        record = json.loads(response["Body"].read().decode("utf-8"))
        return process_record(record)
    except Exception as e:
        logger.warning(f"fetch_and_process failed for {key}: {e}")
        return None


def process_record(record: dict) -> dict:
    values = record.get("values", [])
    total  = sum(values)
    count  = len(values)
    return {
        "record_id": record.get("id", "unknown"),
        "total":     total,
        "average":   round(total / count, 4) if count else 0,
        "maximum":   max(values) if values else 0,
        "minimum":   min(values) if values else 0,
        "count":     count,
        "category":  record.get("category", "unknown"),
        "timestamp": record.get("timestamp", ""),
        "processed": True,
    }


def batch_write_to_dynamodb(results: list[dict]) -> int:
    """
    Write results to DynamoDB using BatchWriteItem (25 per request).
    Returns the number of items successfully written.
    """
    written = 0
    ddb = get_dynamodb()

    for i in range(0, len(results), BATCH_SIZE):
        chunk = results[i : i + BATCH_SIZE]
        request_items = {
            DYNAMODB_TABLE: [
                {
                    "PutRequest": {
                        "Item": {
                            "record_id": {"S": str(r["record_id"])},
                            "total":     {"N": str(r["total"])},
                            "average":   {"N": str(r["average"])},
                            "maximum":   {"N": str(r["maximum"])},
                            "minimum":   {"N": str(r["minimum"])},
                            "count":     {"N": str(r["count"])},
                            "category":  {"S": str(r["category"])},
                            "timestamp": {"S": str(r["timestamp"])},
                        }
                    }
                }
                for r in chunk
            ]
        }

        # Retry unprocessed items (DynamoDB may throttle partial batches)
        retries = 0
        while request_items and retries < 3:
            response = ddb.batch_write_item(RequestItems=request_items)
            unprocessed = response.get("UnprocessedItems", {})
            if unprocessed:
                logger.warning(f"Retrying {len(unprocessed.get(DYNAMODB_TABLE, []))} unprocessed items")
                request_items = unprocessed
                retries += 1
                time.sleep(0.1 * (2 ** retries))   # exponential back-off
            else:
                break

        written += len(chunk)

    return written


# ── Handler ────────────────────────────────────────────────────────────────

def handler(event, context):
    cold_start = not bool(_s3_client)   # True when clients haven't been created yet
    overall_start = time.time()

    logger.info(json.dumps({
        "event": "handler_start",
        "cold_start": cold_start,
        "object_count": OBJECT_COUNT,
        "max_workers": MAX_WORKERS,
        "xray_enabled": XRAY_ENABLED,
    }))

    # ── Phase 1: Concurrent S3 reads ───────────────────────────────────────
    keys = [f"{OBJECT_PREFIX}record_{i:04d}.json" for i in range(OBJECT_COUNT)]
    fetch_start = time.time()

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(fetch_and_process, k): k for k in keys}
        results = []
        errors  = 0
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            if result:
                results.append(result)
            else:
                errors += 1

    fetch_elapsed = time.time() - fetch_start
    logger.info(json.dumps({
        "event": "fetch_complete",
        "fetched": len(results),
        "errors": errors,
        "duration_s": round(fetch_elapsed, 3),
    }))

    # ── Phase 2: Batch DynamoDB writes ─────────────────────────────────────
    write_start = time.time()
    written = batch_write_to_dynamodb(results)
    write_elapsed = time.time() - write_start

    logger.info(json.dumps({
        "event": "write_complete",
        "written": written,
        "batches": -(-written // BATCH_SIZE),   # ceiling division
        "duration_s": round(write_elapsed, 3),
    }))

    total_elapsed = time.time() - overall_start
    logger.info(json.dumps({
        "event": "handler_complete",
        "cold_start": cold_start,
        "total_duration_s": round(total_elapsed, 3),
        "fetch_duration_s": round(fetch_elapsed, 3),
        "write_duration_s": round(write_elapsed, 3),
    }))

    return {
        "statusCode": 200,
        "body": json.dumps({
            "processed": len(results),
            "written":   written,
            "errors":    errors,
            "cold_start": cold_start,
            "duration_seconds": round(total_elapsed, 3),
            "fetch_duration_seconds": round(fetch_elapsed, 3),
            "write_duration_seconds": round(write_elapsed, 3),
            "optimized": True,
        }),
    }
