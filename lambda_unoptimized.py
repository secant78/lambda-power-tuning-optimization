"""
Assignment 16 - Lambda Function (UNOPTIMIZED baseline)
128MB memory, no connection pooling, individual DynamoDB writes, no async
"""

import json
import boto3
import time
import os
import logging

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Clients created on every invocation (no reuse between warm starts)
def get_s3_client():
    return boto3.client("s3")

def get_dynamodb_client():
    return boto3.client("dynamodb")

S3_BUCKET = os.environ.get("S3_BUCKET", "")
DYNAMODB_TABLE = os.environ.get("DYNAMODB_TABLE", "")
OBJECT_PREFIX = os.environ.get("OBJECT_PREFIX", "data/")
OBJECT_COUNT = int(os.environ.get("OBJECT_COUNT", "1000"))


def process_record(record: dict) -> dict:
    """Simulate processing: compute aggregate stats from a JSON record."""
    values = record.get("values", [])
    total = sum(values)
    average = total / len(values) if values else 0
    maximum = max(values) if values else 0
    minimum = min(values) if values else 0

    return {
        "record_id": record.get("id", "unknown"),
        "total": total,
        "average": round(average, 4),
        "maximum": maximum,
        "minimum": minimum,
        "count": len(values),
        "category": record.get("category", "unknown"),
        "timestamp": record.get("timestamp", ""),
        "processed": True,
    }


def write_to_dynamodb(result: dict):
    """Individual write to DynamoDB — one API call per record (unoptimized)."""
    client = get_dynamodb_client()
    client.put_item(
        TableName=DYNAMODB_TABLE,
        Item={
            "record_id": {"S": str(result["record_id"])},
            "total":     {"N": str(result["total"])},
            "average":   {"N": str(result["average"])},
            "maximum":   {"N": str(result["maximum"])},
            "minimum":   {"N": str(result["minimum"])},
            "count":     {"N": str(result["count"])},
            "category":  {"S": str(result["category"])},
            "timestamp": {"S": str(result["timestamp"])},
        },
    )


def handler(event, context):
    start_time = time.time()
    logger.info("Unoptimized handler started")

    s3 = get_s3_client()

    processed_count = 0
    error_count = 0

    # Read 1000 objects one at a time
    for i in range(OBJECT_COUNT):
        key = f"{OBJECT_PREFIX}record_{i:04d}.json"
        try:
            response = s3.get_object(Bucket=S3_BUCKET, Key=key)
            record = json.loads(response["Body"].read().decode("utf-8"))
            result = process_record(record)
            write_to_dynamodb(result)
            processed_count += 1
        except Exception as e:
            logger.error(f"Error processing {key}: {e}")
            error_count += 1

    elapsed = time.time() - start_time
    logger.info(
        f"Done. Processed={processed_count}, Errors={error_count}, "
        f"Duration={elapsed:.3f}s"
    )

    return {
        "statusCode": 200,
        "body": json.dumps({
            "processed": processed_count,
            "errors": error_count,
            "duration_seconds": round(elapsed, 3),
            "optimized": False,
        }),
    }
