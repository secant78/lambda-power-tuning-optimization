"""
Generate 1000 test JSON objects in S3 for the Lambda function to process.
Run once before testing:  python generate_test_data.py --bucket YOUR_BUCKET
"""

import argparse
import json
import random
import time
import boto3
import concurrent.futures
import string


def make_record(index: int) -> dict:
    categories = ["finance", "health", "logistics", "retail", "energy"]
    return {
        "id": f"rec_{index:04d}",
        "category": random.choice(categories),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "values": [round(random.uniform(0, 10000), 2) for _ in range(50)],
        "metadata": {
            "source": "generator_v1",
            "tags": random.sample(list(string.ascii_lowercase[:10]), 3),
        },
    }


def upload_record(s3, bucket: str, prefix: str, index: int):
    key = f"{prefix}record_{index:04d}.json"
    record = make_record(index)
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(record).encode("utf-8"),
        ContentType="application/json",
    )
    return key


def main():
    parser = argparse.ArgumentParser(description="Upload test records to S3")
    parser.add_argument("--bucket", required=True, help="Target S3 bucket name")
    parser.add_argument("--prefix", default="data/", help="Key prefix (default: data/)")
    parser.add_argument("--count", type=int, default=1000, help="Number of objects (default: 1000)")
    parser.add_argument("--workers", type=int, default=50, help="Upload concurrency (default: 50)")
    args = parser.parse_args()

    s3 = boto3.client("s3")
    print(f"Uploading {args.count} objects to s3://{args.bucket}/{args.prefix} ...")
    start = time.time()

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [
            pool.submit(upload_record, s3, args.bucket, args.prefix, i)
            for i in range(args.count)
        ]
        done = 0
        for future in concurrent.futures.as_completed(futures):
            future.result()
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{args.count} uploaded...")

    elapsed = time.time() - start
    print(f"Done. {args.count} objects uploaded in {elapsed:.1f}s")


if __name__ == "__main__":
    main()
