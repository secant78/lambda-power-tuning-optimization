"""
Assignment 16 — Lambda@Edge concept demo
Deployed to CloudFront as a Viewer Request trigger.
Adds latency-based routing headers and lightweight request validation.

Lambda@Edge constraints (us-east-1 only, stricter limits):
  - Max memory: 128 MB (Viewer/Origin Request), 10 GB (Origin Response)
  - Max timeout: 5s (Viewer), 30s (Origin)
  - No env vars — configuration must be baked in
  - No VPC, no EFS, no X-Ray (Viewer/Origin Request)
  - Package size: 1 MB (Viewer/Origin Request)

This function runs at every CloudFront PoP — keep it minimal.
"""

import json
import time
import re

# Baked-in config (no env vars allowed in Lambda@Edge)
ALLOWED_ORIGINS = {
    "https://example.com",
    "https://www.example.com",
}
RATE_LIMIT_MAX_REQUESTS = 100   # not enforced here — illustrative
BLOCKED_PATHS = re.compile(r"/(admin|internal|debug)", re.IGNORECASE)


def handler(event, context):
    """
    CloudFront Viewer Request handler.
    Called for EVERY request at the PoP — must be fast (<5 ms target).
    """
    request = event["Records"][0]["cf"]["request"]
    headers = request.get("headers", {})
    uri     = request.get("uri", "/")

    # ── 1. Block forbidden paths ──────────────────────────────────────────
    if BLOCKED_PATHS.match(uri):
        return _forbidden("Access denied")

    # ── 2. Validate Origin header (CORS pre-check) ────────────────────────
    origin = _get_header(headers, "origin")
    if origin and origin not in ALLOWED_ORIGINS:
        return _forbidden("Invalid origin")

    # ── 3. Normalize URI — strip trailing slash (except root) ─────────────
    if len(uri) > 1 and uri.endswith("/"):
        request["uri"] = uri.rstrip("/")

    # ── 4. Add custom routing hint header ─────────────────────────────────
    # Downstream Lambda or origin can use this for A/B or geo-routing.
    cf_viewer = event["Records"][0]["cf"].get("config", {})
    request["headers"]["x-edge-request-id"] = [
        {"key": "X-Edge-Request-Id", "value": context.aws_request_id}
    ]
    request["headers"]["x-processed-at"] = [
        {"key": "X-Processed-At", "value": str(int(time.time() * 1000))}
    ]

    return request   # pass the (possibly modified) request to the origin


# ── Helpers ───────────────────────────────────────────────────────────────

def _get_header(headers: dict, name: str) -> str | None:
    values = headers.get(name.lower(), [])
    return values[0]["value"] if values else None


def _forbidden(message: str) -> dict:
    return {
        "status":  "403",
        "statusDescription": "Forbidden",
        "headers": {
            "content-type": [{"key": "Content-Type", "value": "application/json"}],
            "cache-control": [{"key": "Cache-Control", "value": "no-store"}],
        },
        "body": json.dumps({"error": message}),
    }
