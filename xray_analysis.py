"""
xray_analysis.py — Query X-Ray for Lambda traces and print a cold/warm
start breakdown plus subsegment timing (S3 vs DynamoDB).

Usage:
    python xray_analysis.py --function lambda-power-tuning-optimized-512mb --hours 1
"""

import argparse
import json
import time
import boto3
from datetime import datetime, timezone, timedelta
from tabulate import tabulate


def fetch_traces(xray, function_name: str, start: datetime, end: datetime) -> list:
    """Retrieve all trace summaries for a Lambda function in the time window."""
    filter_expr = f'resource.arn contains "{function_name}"'
    traces = []
    kwargs = {
        "StartTime":        start,
        "EndTime":          end,
        "FilterExpression": filter_expr,
    }
    while True:
        resp = xray.get_trace_summaries(**kwargs)
        traces.extend(resp.get("TraceSummaries", []))
        token = resp.get("NextToken")
        if not token:
            break
        kwargs["NextToken"] = token
    return traces


def fetch_trace_details(xray, trace_ids: list[str]) -> list:
    """BatchGetTraces — fetch full segment documents."""
    segments = []
    for i in range(0, len(trace_ids), 5):   # API limit: 5 per call
        chunk = trace_ids[i : i + 5]
        resp = xray.batch_get_traces(TraceIds=chunk)
        for trace in resp.get("Traces", []):
            for seg in trace.get("Segments", []):
                doc = json.loads(seg.get("Document", "{}"))
                segments.append(doc)
    return segments


def parse_segment(seg: dict) -> dict:
    """Extract timing and cold-start info from a segment document."""
    is_cold = seg.get("annotations", {}).get("cold_start", False)
    # Lambda cold starts appear as an "initialization" subsegment
    subsegments = seg.get("subsegments", [])
    init_duration = 0.0
    s3_duration   = 0.0
    ddb_duration  = 0.0
    total_duration = seg.get("end_time", 0) - seg.get("start_time", 0)

    for sub in subsegments:
        name = sub.get("name", "").lower()
        dur  = sub.get("end_time", 0) - sub.get("start_time", 0)
        if "initialization" in name:
            init_duration = dur
            is_cold = True
        elif "s3" in name:
            s3_duration += dur
        elif "dynamodb" in name:
            ddb_duration += dur

    return {
        "cold_start":       is_cold,
        "total_duration_s": round(total_duration, 3),
        "init_duration_s":  round(init_duration, 3),
        "s3_duration_s":    round(s3_duration, 3),
        "ddb_duration_s":   round(ddb_duration, 3),
    }


def main():
    parser = argparse.ArgumentParser(description="X-Ray cold vs warm analysis")
    parser.add_argument("--function", required=True, help="Lambda function name")
    parser.add_argument("--region",   default="us-east-1")
    parser.add_argument("--hours",    type=float, default=1, help="Look-back window (hours)")
    args = parser.parse_args()

    xray = boto3.client("xray", region_name=args.region)

    end_time   = datetime.now(timezone.utc)
    start_time = end_time - timedelta(hours=args.hours)

    print(f"Querying X-Ray traces for '{args.function}' "
          f"({start_time.strftime('%H:%M')} → {end_time.strftime('%H:%M')} UTC) ...")

    summaries = fetch_traces(xray, args.function, start_time, end_time)
    if not summaries:
        print("No traces found. Ensure X-Ray is enabled and the function was invoked.")
        return

    trace_ids = [s["Id"] for s in summaries]
    print(f"Found {len(trace_ids)} traces. Fetching details...")

    segments = fetch_trace_details(xray, trace_ids)
    parsed   = [parse_segment(s) for s in segments if s.get("end_time")]

    cold  = [p for p in parsed if p["cold_start"]]
    warm  = [p for p in parsed if not p["cold_start"]]

    def avg(lst, key):
        vals = [x[key] for x in lst if x[key] > 0]
        return round(sum(vals) / len(vals), 3) if vals else 0

    rows = [
        ["Cold starts", len(cold),
         avg(cold, "total_duration_s"), avg(cold, "init_duration_s"),
         avg(cold, "s3_duration_s"),    avg(cold, "ddb_duration_s")],
        ["Warm starts", len(warm),
         avg(warm, "total_duration_s"), avg(warm, "init_duration_s"),
         avg(warm, "s3_duration_s"),    avg(warm, "ddb_duration_s")],
    ]

    headers = ["Type", "Count", "Avg Total (s)", "Avg Init (s)",
               "Avg S3 (s)", "Avg DynamoDB (s)"]

    print("\n" + "=" * 70)
    print(f"X-RAY COLD vs WARM START ANALYSIS — {args.function}")
    print("=" * 70)
    print(tabulate(rows, headers=headers, tablefmt="fancy_grid"))

    if cold:
        print(f"\n  Cold start threshold (<3s goal): "
              f"{'PASS' if avg(cold, 'total_duration_s') < 3.0 else 'FAIL'} "
              f"(avg = {avg(cold, 'total_duration_s')}s)")
    if warm:
        print(f"  Warm execution threshold (<1s goal): "
              f"{'PASS' if avg(warm, 'total_duration_s') < 1.0 else 'FAIL'} "
              f"(avg = {avg(warm, 'total_duration_s')}s)")

    # Per-trace table (last 20)
    print("\nPer-trace breakdown (most recent 20):")
    trace_rows = [
        [
            "COLD" if p["cold_start"] else "warm",
            p["total_duration_s"],
            p["init_duration_s"],
            p["s3_duration_s"],
            p["ddb_duration_s"],
        ]
        for p in parsed[-20:]
    ]
    print(tabulate(trace_rows,
                   headers=["Type", "Total (s)", "Init (s)", "S3 (s)", "DDB (s)"],
                   tablefmt="simple"))


if __name__ == "__main__":
    main()
