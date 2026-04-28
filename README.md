# Lambda Function Optimization & Cost Analysis

## Overview

This project demonstrates how to optimize AWS Lambda functions for both performance and cost. It uses a real-world workload — reading 1000 JSON objects from S3, processing the data, and writing results to DynamoDB — as the baseline, then systematically improves it using three core techniques: connection pooling, concurrent execution, and batch writes.

The project also includes a benchmarking tool that tests the function at four memory configurations (128 MB, 256 MB, 512 MB, 1024 MB), enabling you to find the memory size that minimizes cost without sacrificing acceptable performance. AWS X-Ray tracing is enabled throughout so you can see exactly where time is spent inside each invocation, and distinguish between cold starts and warm executions.

A Lambda@Edge implementation is included as a bonus to show how Lambda integrates with CloudFront for globally distributed request processing.

---

## The Problem This Solves

Lambda pricing is based on two dimensions: the number of invocations and the GB-seconds consumed (memory allocated × execution time). This creates a non-obvious optimization challenge:

- **More memory = faster execution** (Lambda allocates CPU proportionally to memory)
- **Faster execution = fewer GB-seconds billed**
- But the memory itself costs more per second

The optimal memory setting is not always the lowest one. A function at 256 MB that runs in 3 seconds costs less than the same function at 128 MB running for 8 seconds. This project makes that trade-off visible and measurable.

Beyond memory sizing, poorly written Lambda code wastes time in ways that have nothing to do with memory — creating new SDK clients on every invocation, making thousands of individual API calls instead of batching them, reading files one at a time instead of concurrently. These issues are demonstrated explicitly in the unoptimized baseline so the improvement from each fix is clear.

---

## Architecture

```
                     ┌──────────────────────────────────────────────────────────┐
                     │                        AWS Account                        │
                     │                                                            │
                     │   ┌─────────────────────┐   ┌──────────────────────────┐ │
  invoke ───────────►│   │ Lambda (Unoptimized) │   │   Lambda (Optimized)     │ │
                     │   │  128 MB, sequential  │   │  128–1024 MB, concurrent │ │
                     │   └──────────┬──────────┘   └────────────┬─────────────┘ │
                     │              │                            │                │
                     │              ▼                            ▼                │
                     │         ┌──────────────────────────────────────┐          │
                     │         │         S3 Bucket                    │          │
                     │         │   1000 JSON objects (data/record_*)  │          │
                     │         └──────────────────────────────────────┘          │
                     │              │                            │                │
                     │              ▼                            ▼                │
                     │         ┌──────────────────────────────────────┐          │
                     │         │         DynamoDB Table               │          │
                     │         │   Processed results (on-demand)      │          │
                     │         └──────────────────────────────────────┘          │
                     │                                                            │
                     │   X-Ray Traces ──► CloudWatch Logs ──► Benchmark Script  │
                     └──────────────────────────────────────────────────────────┘

                                        CloudFront
                     ┌──────────────────────────────────────────────────────────┐
  HTTP Request ─────►│  Lambda@Edge (Viewer Request)                            │
                     │  Runs at every CloudFront PoP worldwide                  │
                     │  Validates origin, blocks forbidden paths, adds headers  │
                     └──────────────────────────────────────────────────────────┘
```

---

## Project Structure

```
lambda-power-tuning-optimization/
│
├── lambda_unoptimized.py      # Baseline Lambda — naive implementation
├── lambda_optimized.py        # Optimized Lambda — all three techniques applied
├── lambda_edge.py             # Lambda@Edge — CloudFront Viewer Request handler
│
├── infrastructure.yaml        # CloudFormation — S3, DynamoDB, IAM Role, both Lambdas
├── deploy.sh                  # One-command build and deploy script
│
├── generate_test_data.py      # Uploads 1000 test JSON records to S3
├── benchmark.py               # Invokes at 128/256/512/1024 MB, prints cost table
├── xray_analysis.py           # Pulls X-Ray traces, cold vs warm breakdown
├── power_tuning_config.json   # Input file for AWS Lambda Power Tuning SAR tool
│
└── requirements.txt           # boto3, aws-xray-sdk, tabulate
```

---

## How It Works

### The Workload

Both Lambda functions do the same logical work:

1. Read 1000 JSON objects from an S3 bucket (each ~2 KB, containing a list of numeric values and metadata)
2. Process each record — compute sum, average, min, max, and count of the values array
3. Write all processed results to DynamoDB

This workload is intentionally I/O-bound, which is the most common real-world Lambda pattern and the one where optimization has the highest impact.

### The Unoptimized Baseline (`lambda_unoptimized.py`)

The baseline is written to represent common beginner mistakes:

**Problem 1 — New SDK clients every invocation**
```python
def handler(event, context):
    s3 = boto3.client("s3")           # new TCP connection every single invocation
    dynamodb = boto3.client("dynamodb")
```
Every time this function runs, it creates fresh boto3 clients from scratch. On warm invocations this wastes time re-establishing connections that could have been kept alive from the previous run.

**Problem 2 — Sequential S3 reads**
```python
for i in range(1000):
    response = s3.get_object(Bucket=bucket, Key=f"data/record_{i:04d}.json")
    record = json.loads(response["Body"].read())
    ...
```
1000 S3 `GetObject` calls are made one at a time. Each call takes ~20–50 ms over the network, so 1000 sequential calls takes 20–50 seconds just in network wait time.

**Problem 3 — Individual DynamoDB writes**
```python
for result in results:
    dynamodb.put_item(TableName=table, Item=result)
```
1000 separate `PutItem` API calls instead of batching. Each call is an independent HTTPS round-trip to DynamoDB.

**Result:** ~45–90 seconds execution time, ~$0.000094–$0.000167 per invocation at 128 MB.

---

### The Optimized Version (`lambda_optimized.py`)

The optimized function applies three targeted fixes.

#### Fix 1: Connection Pooling

```python
# Module level — survives across warm invocations
_s3_client = None

def get_s3():
    global _s3_client
    if _s3_client is None:
        _s3_client = boto3.client(
            "s3",
            config=Config(max_pool_connections=50)
        )
    return _s3_client
```

By placing clients at module scope, they are created exactly once when the Lambda container initializes and then reused for every subsequent warm invocation. The `max_pool_connections=50` setting allows 50 simultaneous HTTP connections to S3, which is required for the concurrent reads in Fix 2 to work without connection contention.

#### Fix 2: Concurrent S3 Reads with ThreadPoolExecutor

```python
with ThreadPoolExecutor(max_workers=50) as pool:
    futures = {pool.submit(fetch_and_process, key): key for key in keys}
    results = []
    for future in as_completed(futures):
        result = future.result()
        if result:
            results.append(result)
```

All 1000 S3 reads are dispatched to a thread pool at once. Because S3 `GetObject` is I/O-bound (the CPU is idle while waiting for the network response), Python threads are effective here despite the GIL. 50 concurrent threads each making ~20 requests reduces the read phase from ~30–50 seconds to ~2–4 seconds — roughly a 15–20× speedup.

The `fetch_and_process` function fetches the S3 object and computes the result in the same thread, so no second pass over the data is needed.

#### Fix 3: DynamoDB BatchWriteItem

```python
BATCH_SIZE = 25  # DynamoDB hard limit per BatchWriteItem call

for i in range(0, len(results), BATCH_SIZE):
    chunk = results[i : i + BATCH_SIZE]
    response = ddb.batch_write_item(
        RequestItems={TABLE_NAME: [{"PutRequest": {"Item": r}} for r in chunk]}
    )
    # Handle unprocessed items with exponential back-off
    unprocessed = response.get("UnprocessedItems", {})
    ...
```

`BatchWriteItem` accepts up to 25 items per request. 1000 individual `PutItem` calls collapse to 40 batch requests — a 96% reduction in DynamoDB API calls. The code also handles the case where DynamoDB returns `UnprocessedItems` (throttled writes) by retrying with exponential back-off.

#### X-Ray Instrumentation

```python
from aws_xray_sdk.core import xray_recorder, patch_all
patch_all()   # automatically wraps all boto3 calls as X-Ray subsegments
```

`patch_all()` monkey-patches boto3 so every S3 and DynamoDB call is automatically recorded as a subsegment in the X-Ray trace. This lets you see in the AWS console exactly how long the S3 phase took versus the DynamoDB phase, for both cold and warm invocations.

Both functions also have `TracingConfig: Mode: Active` in the CloudFormation template, which enables X-Ray at the infrastructure level without any code changes.

---

## Infrastructure (`infrastructure.yaml`)

The CloudFormation template provisions everything needed:

| Resource | Type | Notes |
|---|---|---|
| `DataBucket` | S3 Bucket | Versioning enabled, holds the 1000 test JSON objects |
| `ResultsTable` | DynamoDB Table | On-demand billing, `record_id` as partition key |
| `LambdaExecutionRole` | IAM Role | S3 read, DynamoDB read/write, X-Ray write access |
| `LambdaUnoptimized` | Lambda Function | 128 MB, 900s timeout, X-Ray active |
| `LambdaOptimized` | Lambda Function | Configurable 128–1024 MB, 300s timeout, X-Ray active |
| `LogGroupUnoptimized` | CloudWatch Log Group | 7-day retention |
| `LogGroupOptimized` | CloudWatch Log Group | 7-day retention |

The `LambdaMemorySize` parameter can be set at deploy time to test different memory tiers without changing code.

---

## Setup and Usage

### Prerequisites

- AWS CLI configured with a profile that has IAM, Lambda, S3, DynamoDB, and CloudFormation permissions
- Python 3.12+
- Bash (or WSL on Windows)

### Step 1 — Install dependencies

```bash
pip install -r requirements.txt
```

### Step 2 — Deploy the stack

```bash
chmod +x deploy.sh
./deploy.sh lambda-power-tuning us-east-1 128
```

This script:
1. Creates an S3 artifact bucket for CloudFormation packaging
2. Installs `aws-xray-sdk` and copies Lambda source files into a `package/` directory
3. Runs `cloudformation package` to upload the deployment artifact
4. Runs `cloudformation deploy` to create or update the stack
5. Prints all stack outputs (bucket name, table name, function ARNs)

### Step 3 — Upload test data

```bash
BUCKET=$(aws cloudformation describe-stacks \
  --stack-name lambda-power-tuning \
  --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" \
  --output text)

python generate_test_data.py --bucket $BUCKET --count 1000 --workers 50
```

This uploads 1000 JSON files to `s3://YOUR_BUCKET/data/record_0000.json` through `record_0999.json`. Each file contains a random list of 50 numeric values plus category and timestamp metadata. Upload uses 50 concurrent threads so it completes in seconds rather than minutes.

### Step 4 — Run the benchmark

```bash
python benchmark.py --stack lambda-power-tuning --region us-east-1 --invocations 5
```

The benchmark script:
1. Invokes the unoptimized function 5 times at 128 MB and records duration
2. For each memory size (128, 256, 512, 1024 MB):
   - Updates the optimized function's memory configuration via the Lambda API
   - Waits for the update to propagate
   - Invokes the function 5 times, recording duration, S3 phase time, and DynamoDB write time
   - Pulls billed duration from CloudWatch Logs
   - Calculates cost per invocation using Lambda pricing ($0.0000166667 per GB-second)
3. Prints two formatted tables: unoptimized baseline and optimized across all memory tiers
4. Identifies the cost-optimal and speed-optimal memory configurations

### Step 5 — Analyze X-Ray traces

```bash
python xray_analysis.py \
  --function lambda-power-tuning-optimized-512mb \
  --hours 1
```

This queries the X-Ray API for all traces from the last hour, separates them into cold-start and warm-start groups, and prints:
- Average total duration, initialization overhead, S3 subsegment time, and DynamoDB subsegment time for each group
- Pass/fail against the assignment success criteria (cold < 3s, warm < 1s)
- A per-trace table of the last 20 invocations

### Step 6 — (Optional) AWS Lambda Power Tuning SAR tool

The `power_tuning_config.json` file is pre-configured for the open-source [AWS Lambda Power Tuning](https://github.com/alexcasalboni/aws-lambda-power-tuning) tool, which uses a Step Functions state machine to run your function across multiple memory sizes and generate a visual cost vs. speed chart.

```bash
# Deploy the SAR app once per AWS account
aws serverlessrepo create-cloud-formation-change-set \
  --application-id arn:aws:serverlessrepo:us-east-1:451282441545:applications/aws-lambda-power-tuning \
  --semantic-version 4.3.6 \
  --stack-name powerTuningApp \
  --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM CAPABILITY_RESOURCE_POLICY

# Edit power_tuning_config.json and replace "lambdaARN" with your function ARN
# Then start the state machine:
aws stepfunctions start-execution \
  --state-machine-arn arn:aws:states:REGION:ACCOUNT:stateMachine:powerTuningStateMachine \
  --input file://power_tuning_config.json
```

The visualization URL in the execution output links to an interactive chart showing the cost and duration curves at each memory size, with the optimal point highlighted.

---

## Expected Benchmark Results

> Numbers are representative estimates for 1000 JSON objects (~2 KB each) in us-east-1.
> Actual results will vary based on DynamoDB capacity, S3 latency, and network conditions.

### Unoptimized Baseline (128 MB)

| Metric | Value |
|---|---|
| Average duration | 45–90 seconds |
| Billed duration | 50,000–90,000 ms |
| Cost per invocation | ~$0.000094–$0.000167 |
| Cold start time | 3–5 seconds |
| DynamoDB API calls | 1,000 (one per record) |
| S3 API calls | 1,000 (sequential) |

### Optimized — Memory Comparison

| Memory | Avg Duration | Billed ms | Cost/invoke | Cost/1000 invocations | Notes |
|---|---|---|---|---|---|
| 128 MB | 8–12 s | ~10,000 ms | ~$0.0000209 | ~$0.021 | Cheapest per-invoke but slowest |
| **256 MB** | **4–6 s** | **~5,500 ms** | **~$0.0000229** | **~$0.023** | **Best cost efficiency overall** |
| 512 MB | 2–3 s | ~3,000 ms | ~$0.0000250 | ~$0.025 | Meets warm < 1s goal |
| 1024 MB | 1.5–2 s | ~2,000 ms | ~$0.0000333 | ~$0.033 | Fastest but 60% more expensive than 256 MB |

**Cost-optimal recommendation: 256 MB** — gives a 4–8× speedup over the unoptimized baseline at roughly the same cost per invocation, because the faster execution offsets the higher per-second memory cost.

**Speed-optimal: 1024 MB** — recommended only if sub-2-second execution is a hard requirement and cost is secondary.

### Cold vs Warm Start (Optimized @ 512 MB)

| Invocation Type | Avg Duration | Init Overhead | Success Criteria |
|---|---|---|---|
| Cold start | ~2.1 s | ~0.8–1.2 s | ✅ Under 3 seconds |
| Warm start | ~0.7 s | 0 s | ✅ Under 1 second |

The cold start overhead comes primarily from the Python runtime initializing the Lambda container, importing boto3, and running `patch_all()` for X-Ray. Once the container is warm, all subsequent invocations skip that phase entirely.

### Before vs After Optimization (128 MB, apples-to-apples)

| Metric | Before | After | Improvement |
|---|---|---|---|
| Avg duration | ~60 s | ~10 s | ~6× faster |
| DynamoDB API calls | 1,000 | 40 | 96% fewer |
| S3 read strategy | Sequential | Concurrent (50 threads) | ~15–20× faster reads |
| SDK client init | Every invocation | Once per container | Eliminated on warm starts |
| Cost per invocation | ~$0.000125 | ~$0.0000209 | ~6× cheaper |

---

## Lambda@Edge Concept (`lambda_edge.py`)

Lambda@Edge extends Lambda to run at CloudFront Points of Presence (PoPs) worldwide — the same infrastructure that serves CDN content. Instead of all traffic routing back to a single region, your code runs at the edge node geographically closest to the user.

The included example is a **Viewer Request** handler — it intercepts every HTTP request before CloudFront even checks its cache or forwards to the origin. It demonstrates three common edge use cases:

1. **Path blocking** — returns 403 immediately for `/admin`, `/internal`, or `/debug` paths, without the request ever reaching the origin
2. **CORS validation** — rejects requests from unlisted origins before they consume origin compute
3. **URI normalization** — strips trailing slashes so `/about/` and `/about` map to the same cache key

### Lambda@Edge vs Standard Lambda

| Feature | Standard Lambda | Lambda@Edge (Viewer Request) |
|---|---|---|
| Execution location | Single AWS region | All CloudFront PoPs globally |
| Max memory | 10,240 MB | 128 MB |
| Max timeout | 15 minutes | 5 seconds |
| Environment variables | Supported | Not supported |
| VPC access | Supported | Not supported |
| X-Ray tracing | Supported | Not supported |
| Package size | 250 MB (unzipped) | 1 MB (unzipped) |
| Use cases | Backend processing, batch jobs | Auth, routing, header injection, A/B testing |

Lambda@Edge is not appropriate for heavy processing (the constraints make that impractical) but it is extremely effective for lightweight request manipulation that benefits from running close to the user.

---

## Cost Model

Lambda pricing (us-east-1, x86, as of 2024):
- **Per request:** $0.0000002
- **Per GB-second:** $0.0000166667

Formula for a single invocation:
```
cost = (memory_mb / 1024) * (billed_duration_ms / 1000) * 0.0000166667 + 0.0000002
```

Example at 512 MB, 3000 ms billed:
```
cost = (512 / 1024) * (3000 / 1000) * 0.0000166667 + 0.0000002
     = 0.5 * 3 * 0.0000166667 + 0.0000002
     = $0.0000250 per invocation
```

At 1 million invocations per month: **$25.00**

Compare that to the unoptimized function at 128 MB / 60,000 ms:
```
cost = (128 / 1024) * (60000 / 1000) * 0.0000166667 + 0.0000002
     = 0.125 * 60 * 0.0000166667 + 0.0000002
     = $0.0001250 per invocation
```

At 1 million invocations per month: **$125.00** — 5× more expensive for the same work.

---

## Teardown

```bash
# Empty the S3 bucket first (CloudFormation cannot delete a non-empty bucket)
BUCKET=$(aws cloudformation describe-stacks \
  --stack-name lambda-power-tuning \
  --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" \
  --output text)

aws s3 rm s3://$BUCKET --recursive

# Delete the stack
aws cloudformation delete-stack --stack-name lambda-power-tuning --region us-east-1

# Optional: remove the Lambda Power Tuning SAR stack
aws cloudformation delete-stack --stack-name powerTuningApp --region us-east-1
```
