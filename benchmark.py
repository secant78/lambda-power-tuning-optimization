"""
benchmark.py — Manual power-tuning: invoke Lambda at 128/256/512/1024 MB,
collect CloudWatch metrics, print a cost/performance comparison table.

Usage:
    python benchmark.py --stack lambda-power-tuning --region us-east-1 --invocations 5

Requires:
    pip install boto3 tabulate
"""

import argparse
import json
import time
import boto3
import statistics
from tabulate import tabulate

# Price per GB-second (Lambda x86, us-east-1, 2024)
PRICE_PER_GB_SEC = 0.0000166667
PRICE_PER_REQUEST = 0.0000002


def get_stack_outputs(cfn, stack_name: str) -> dict:
    resp = cfn.describe_stacks(StackName=stack_name)
    return {o["OutputKey"]: o["OutputValue"] for o in resp["Stacks"][0].get("Outputs", [])}


def invoke_lambda(lam, function_name: str) -> dict:
    """Invoke and return parsed response body + reported duration."""
    start = time.time()
    response = lam.invoke(FunctionName=function_name, InvocationType="RequestResponse")
    wall_clock = time.time() - start

    payload = json.loads(response["Payload"].read())
    body = json.loads(payload.get("body", "{}"))

    return {
        "wall_clock_s":  round(wall_clock, 3),
        "duration_s":    body.get("duration_seconds", wall_clock),
        "fetch_s":       body.get("fetch_duration_seconds", 0),
        "write_s":       body.get("write_duration_seconds", 0),
        "cold_start":    body.get("cold_start", False),
        "processed":     body.get("processed", 0),
        "errors":        body.get("errors", 0),
    }


def get_reported_billed_duration(logs_client, function_name: str, invocations: int = 5) -> list[float]:
    """
    Pull the last N REPORT lines from CloudWatch Logs to get billed duration ms.
    """
    log_group = f"/aws/lambda/{function_name}"
    results = []
    try:
        resp = logs_client.filter_log_events(
            logGroupName=log_group,
            filterPattern="REPORT",
            limit=invocations * 2,
        )
        for event in resp.get("events", []):
            msg = event["message"]
            if "Billed Duration:" in msg:
                for part in msg.split("\t"):
                    if "Billed Duration:" in part:
                        ms = float(part.replace("Billed Duration:", "").replace("ms", "").strip())
                        results.append(ms)
    except Exception as e:
        print(f"  Warning: could not fetch CW logs for {function_name}: {e}")
    return results[-invocations:]


def cost_per_invocation(memory_mb: int, billed_ms: float) -> float:
    gb_seconds = (memory_mb / 1024) * (billed_ms / 1000)
    return gb_seconds * PRICE_PER_GB_SEC + PRICE_PER_REQUEST


def run_benchmark(args):
    session = boto3.Session(region_name=args.region)
    cfn     = session.client("cloudformation")
    lam     = session.client("lambda")
    logs    = session.client("logs")

    outputs = get_stack_outputs(cfn, args.stack)
    print(f"\nStack outputs: {json.dumps(outputs, indent=2)}\n")

    memory_sizes = [128, 256, 512, 1024]
    rows_unopt = []
    rows_opt   = []

    # ── Unoptimized baseline (always 128 MB) ──────────────────────────────
    unopt_fn = outputs.get("UnoptimizedFunctionArn", "").split(":")[-1]
    if unopt_fn:
        print(f"=== Benchmarking UNOPTIMIZED ({args.invocations} invocations) ===")
        durations = []
        for run in range(args.invocations):
            print(f"  Run {run + 1}/{args.invocations} ...", end=" ", flush=True)
            result = invoke_lambda(lam, unopt_fn)
            durations.append(result["duration_s"])
            cold = "COLD" if result["cold_start"] else "warm"
            print(f"{result['duration_s']:.3f}s ({cold}), errors={result['errors']}")
            time.sleep(1)

        billed = get_reported_billed_duration(logs, unopt_fn, args.invocations)
        avg_billed = statistics.mean(billed) if billed else statistics.mean(durations) * 1000
        rows_unopt.append({
            "Version":      "Unoptimized",
            "Memory (MB)":  128,
            "Avg Duration": f"{statistics.mean(durations):.3f}s",
            "Min Duration": f"{min(durations):.3f}s",
            "Max Duration": f"{max(durations):.3f}s",
            "Avg Billed ms": f"{avg_billed:.0f}",
            "Cost/invoke":  f"${cost_per_invocation(128, avg_billed):.8f}",
            "Cost/1000":    f"${cost_per_invocation(128, avg_billed) * 1000:.5f}",
        })

    # ── Optimized at each memory tier ────────────────────────────────────
    for mem in memory_sizes:
        # Update function memory size on the fly for testing
        fn_name = outputs.get("OptimizedFunctionArn", "").split(":")[-1]
        if not fn_name:
            print("OptimizedFunctionArn not found in stack outputs, skipping.")
            break

        print(f"\n=== Benchmarking OPTIMIZED @ {mem} MB ({args.invocations} invocations) ===")

        # Update memory configuration
        lam.update_function_configuration(
            FunctionName=fn_name,
            MemorySize=mem,
        )
        # Wait for update to propagate
        waiter = lam.get_waiter("function_updated")
        waiter.wait(FunctionName=fn_name)
        print(f"  Memory updated to {mem} MB")
        time.sleep(2)   # allow cold start on next invoke

        durations, fetch_times, write_times = [], [], []
        cold_count = 0
        for run in range(args.invocations):
            print(f"  Run {run + 1}/{args.invocations} ...", end=" ", flush=True)
            result = invoke_lambda(lam, fn_name)
            durations.append(result["duration_s"])
            fetch_times.append(result["fetch_s"])
            write_times.append(result["write_s"])
            if result["cold_start"]:
                cold_count += 1
            label = "COLD" if result["cold_start"] else "warm"
            print(f"{result['duration_s']:.3f}s ({label}), "
                  f"fetch={result['fetch_s']:.3f}s, "
                  f"write={result['write_s']:.3f}s")
            time.sleep(1)

        billed = get_reported_billed_duration(logs, fn_name, args.invocations)
        avg_billed = statistics.mean(billed) if billed else statistics.mean(durations) * 1000
        rows_opt.append({
            "Version":       f"Optimized",
            "Memory (MB)":   mem,
            "Avg Duration":  f"{statistics.mean(durations):.3f}s",
            "Min Duration":  f"{min(durations):.3f}s",
            "Max Duration":  f"{max(durations):.3f}s",
            "Avg Fetch":     f"{statistics.mean(fetch_times):.3f}s",
            "Avg Write":     f"{statistics.mean(write_times):.3f}s",
            "Cold Starts":   f"{cold_count}/{args.invocations}",
            "Avg Billed ms": f"{avg_billed:.0f}",
            "Cost/invoke":   f"${cost_per_invocation(mem, avg_billed):.8f}",
            "Cost/1000":     f"${cost_per_invocation(mem, avg_billed) * 1000:.5f}",
        })

    # ── Print results ─────────────────────────────────────────────────────
    print("\n" + "=" * 80)
    print("BENCHMARK RESULTS — UNOPTIMIZED BASELINE")
    print("=" * 80)
    if rows_unopt:
        print(tabulate(rows_unopt, headers="keys", tablefmt="fancy_grid"))

    print("\n" + "=" * 80)
    print("BENCHMARK RESULTS — OPTIMIZED (ACROSS MEMORY SIZES)")
    print("=" * 80)
    if rows_opt:
        print(tabulate(rows_opt, headers="keys", tablefmt="fancy_grid"))
        # Find cheapest and fastest
        cheapest = min(rows_opt, key=lambda r: float(r["Cost/invoke"].replace("$", "")))
        fastest  = min(rows_opt, key=lambda r: float(r["Min Duration"].replace("s", "")))
        print(f"\n  Cost-optimal memory : {cheapest['Memory (MB)']} MB "
              f"(cost/invoke = {cheapest['Cost/invoke']})")
        print(f"  Fastest memory      : {fastest['Memory (MB)']} MB "
              f"(min duration = {fastest['Min Duration']})")


def main():
    parser = argparse.ArgumentParser(description="Lambda Power Tuning Benchmark")
    parser.add_argument("--stack",       default="lambda-power-tuning", help="CloudFormation stack name")
    parser.add_argument("--region",      default="us-east-1")
    parser.add_argument("--invocations", type=int, default=5, help="Invocations per memory tier")
    args = parser.parse_args()
    run_benchmark(args)


if __name__ == "__main__":
    main()
