#!/usr/bin/env python3
"""
Job360 Auto-Vectorizer Daemon / Periodic Job
Automatically embeds newly crawled jobs in app_dashboard_jobdetail using DashScope text-embedding-v3.

Usage:
  python3 scripts/auto_vectorize_jobs.py [--limit 100] [--batch 10] [--all] [--stats]

Crontab (every 30 minutes on VPS):
  */30 * * * * docker exec web-x108otp09xh3ykqlrxlkrij1-121104541464 python3 /app/scripts/auto_vectorize_jobs.py >> /var/log/auto_vectorize.log 2>&1
"""

import sys
import os
import json
import time
import argparse
import urllib.request
import urllib.error
from datetime import datetime

EMBED_ENDPOINT = os.environ.get(
    "EMBED_JOB_URL",
    "https://xjtiokkxuqukatjdcqzd.supabase.co/functions/v1/embed-job"
)

def log(msg: str):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] [auto-vectorizer] {msg}", flush=True)

def fetch_stats():
    req = urllib.request.Request(EMBED_ENDPOINT, headers={"User-Agent": "Job360-Vectorizer/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as res:
            data = json.loads(res.read().decode("utf-8"))
            return data
    except Exception as e:
        log(f"Error fetching stats: {e}")
        return None

def trigger_batch(limit: int = 100, batch_size: int = 10):
    payload = json.dumps({
        "mode": "auto",
        "limit": limit,
        "batch_size": batch_size,
        "table": "app_dashboard_jobdetail"
    }).encode("utf-8")

    req = urllib.request.Request(
        EMBED_ENDPOINT,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Job360-Vectorizer/1.0"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            data = json.loads(res.read().decode("utf-8"))
            return data
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8") if e.fp else ""
        log(f"HTTP Error {e.code}: {body}")
        return {"ok": False, "error": f"HTTP {e.code}: {body}"}
    except Exception as e:
        log(f"Request error: {e}")
        return {"ok": False, "error": str(e)}

def main():
    parser = argparse.ArgumentParser(description="Job360 Auto-Vectorizer for app_dashboard_jobdetail")
    parser.add_argument("--limit", type=int, default=100, help="Max jobs to vectorize per request (default: 100)")
    parser.add_argument("--batch", type=int, default=10, help="Batch size for embedding API (max: 10, default: 10)")
    parser.add_argument("--all", action="store_true", help="Process all pending jobs until 0 remain")
    parser.add_argument("--stats", action="store_true", help="Display stats only and exit")
    args = parser.parse_args()

    stats = fetch_stats()
    if stats and "app_dashboard_jobdetail" in stats:
        info = stats["app_dashboard_jobdetail"]
        log(f"Current Status: Total={info['total']}, Embedded={info['embedded']}, Pending={info['pending']}, Coverage={info['coverage_percent']}%")
    
    if args.stats:
        return

    batch_size = min(10, max(1, args.batch))
    limit = min(200, max(1, args.limit))

    if args.all:
        log("Mode: ALL — backfilling until remaining pending jobs == 0")
        iteration = 1
        total_processed = 0
        total_tokens = 0

        while True:
            log(f"Iteration #{iteration}: requesting batch of {limit} jobs...")
            res = trigger_batch(limit=limit, batch_size=batch_size)

            if not res.get("ok"):
                log(f"Batch failed: {res.get('last_error') or res.get('error')}. Waiting 5s before retry...")
                time.sleep(5)
                continue

            proc = res.get("processed", 0)
            rem = res.get("remaining", 0)
            tok = res.get("prompt_tokens", 0)
            err = res.get("errors", 0)

            total_processed += proc
            total_tokens += tok

            log(f"Iteration #{iteration} complete: +{proc} embedded (errors={err}, tokens={tok}) | Remaining pending: {rem}")

            if rem == 0 or proc == 0:
                log(f"Backfill finished! Total processed={total_processed}, Total tokens={total_tokens}")
                break

            iteration += 1
            time.sleep(1) # brief pause between iterations
    else:
        log(f"Periodic run: processing up to {limit} jobs (batch_size={batch_size})...")
        res = trigger_batch(limit=limit, batch_size=batch_size)
        if res.get("ok"):
            log(f"Success: embedded {res.get('processed', 0)} jobs (remaining: {res.get('remaining', 0)}, tokens: {res.get('prompt_tokens', 0)})")
        else:
            log(f"Error during periodic run: {res.get('last_error') or res.get('error')}")

if __name__ == "__main__":
    main()
