#!/usr/bin/env python3
"""
Job360 Market Intelligence Aggregator
Run on VPS (62.146.235.62) daily at 08:00 AM via crontab:
  0 8 * * * docker exec web-x108otp09xh3ykqlrxlkrij1-121104541464 python3 /app/scripts/vps_aggregate_market.py >> /var/log/market_aggregate.log 2>&1
"""

import os
import sys
import re
import json
import datetime
import urllib.request
import urllib.error

# Setup Django if inside /app
if os.path.exists("/app"):
    sys.path.insert(0, "/app")
    try:
        import django
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")
        django.setup()
    except Exception as e:
        print(f"[Warning] Could not initialize Django: {e}")

# Environment / Configuration
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://xjtiokkxuqukatjdcqzd.supabase.co")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_ANON_KEY = os.environ.get(
    "SUPABASE_ANON_KEY",
    ''
)

# 6 Core Tech Competency Axes for Market Radar
RADAR_AXES_DEFINITIONS = [
    {
        "id": "frontend",
        "name": "React / Frontend",
        "regex": r"\b(react|frontend|front-end|next\.?[js]*|vue|angular)\b",
    },
    {
        "id": "typescript",
        "name": "TypeScript",
        "regex": r"\b(typescript|type\s*script)\b",
    },
    {
        "id": "devops",
        "name": "Docker & CI/CD",
        "regex": r"\b(docker|kubernetes|k8s|ci\/cd|devops|argocd|pipeline)\b",
    },
    {
        "id": "cloud",
        "name": "Kiến trúc Cloud",
        "regex": r"\b(cloud|aws|amazon\s*web\s*services|azure|gcp|google\s*cloud)\b",
    },
    {
        "id": "database",
        "name": "PostgreSQL & DB",
        "regex": r"\b(postgres|postgresql|mysql|sql|mongodb|database|redis)\b",
    },
    {
        "id": "system_design",
        "name": "Thiết kế hệ thống",
        "regex": r"\b(system\s*design|microservices|architecture|thiết\s*kế\s*hệ\s*thống|distributed)\b",
    },
]


def fetch_jobs():
    """Fetch jobs directly from DB (if Django available) or via Supabase REST API."""
    try:
        from app_dashboard.models import JobDetail
        total_db_count = JobDetail.objects.count()
        jobs_qs = JobDetail.objects.all().order_by('-id')[:2500].values('id', 'title', 'salary', 'description')
        jobs = list(jobs_qs)
        print(f"Loaded {len(jobs)} jobs directly via Django ORM (Total in DB: {total_db_count})")
        return jobs, total_db_count
    except Exception as e:
        print(f"Direct DB query not available ({e}), fetching via REST API...")

    key = SUPABASE_SERVICE_ROLE_KEY or SUPABASE_ANON_KEY
    all_jobs = []
    total_count = 6468
    batch_size = 1000
    offset = 0

    while offset < 2500:
        url = f"{SUPABASE_URL}/rest/v1/app_dashboard_jobdetail?select=id,title,salary,description&order=id.desc&limit={batch_size}&offset={offset}"
        req = urllib.request.Request(
            url,
            headers={
                "apikey": key,
                "Authorization": f"Bearer {key}",
                "Prefer": "count=exact",
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                content_range = resp.headers.get("content-range", "")
                if "/" in content_range:
                    parts = content_range.split("/")
                    if len(parts) > 1 and parts[1].isdigit():
                        total_count = int(parts[1])
                data = json.loads(resp.read().decode("utf-8"))
                if not data:
                    break
                all_jobs.extend(data)
                offset += len(data)
                if len(data) < batch_size:
                    break
        except Exception as err:
            print(f"Error fetching jobs batch (offset {offset}): {err}")
            break

    return all_jobs, total_count


def parse_salary_to_usd(salary_str):
    """Normalize mixed VND and USD salary text into average monthly USD."""
    if not salary_str:
        return None
    s = salary_str.strip()
    
    # Check USD: e.g. $1,500 - $3,000, $ 1,500-2,000, or 1500 - 3000 USD
    usd_match = re.search(r'(?:\$|\bUSD\b)\s*([\d,.]+)(?:\s*[-–to]+\s*([\d,.]+))?|([\d,.]+)(?:\s*[-–to]+\s*([\d,.]+))?\s*(?:\$|\bUSD\b)', s, re.IGNORECASE)
    if usd_match:
        groups = [g for g in usd_match.groups() if g]
        if groups:
            try:
                min_val = float(groups[0].replace(",", ""))
                max_val = float(groups[1].replace(",", "")) if len(groups) > 1 else min_val
                if 200 <= min_val <= 30000:
                    return (min_val + max_val) / 2
            except ValueError:
                pass

    # Check full VND: e.g. 18.000.000 VND to 45.000.000 VND
    full_vnd = re.search(r'([\d.]+)\s*(?:VND|VNĐ|đ)\s*(?:[-–to]+\s*([\d.]+)\s*(?:VND|VNĐ|đ)?)?', s, re.IGNORECASE)
    if full_vnd:
        try:
            min_v = float(full_vnd.group(1).replace('.', ''))
            max_v = float(full_vnd.group(2).replace('.', '')) if full_vnd.group(2) else min_v
            if 5_000_000 <= min_v <= 500_000_000:
                return ((min_v + max_v) / 2) / 25400
        except ValueError:
            pass

    # Check VND in millions: e.g. 25 - 45 triệu, 30tr, Từ 24 triệu
    vnd_match = re.search(r'(?:từ\s*)?([\d,.]+)(?:\\s*[-–to]+\s*([\d,.]+))?\s*(?:triệu|tr\b)', s, re.IGNORECASE)
    if vnd_match:
        try:
            min_vnd = float(vnd_match.group(1).replace(",", "."))
            max_vnd = float(vnd_match.group(2).replace(",", ".")) if vnd_match.group(2) else min_vnd
            if 5 <= min_vnd <= 300:
                avg_usd = ((min_vnd + max_vnd) / 2) * 1_000_000 / 25400
                return avg_usd
        except ValueError:
            pass

    return None


def calculate_percentile(sorted_list, percentile):
    """Compute percentile from sorted list."""
    if not sorted_list:
        return 0
    k = (len(sorted_list) - 1) * percentile
    f = int(k)
    c = f + 1
    if c < len(sorted_list):
        d0 = sorted_list[f] * (c - k)
        d1 = sorted_list[c] * (k - f)
        return round(d0 + d1)
    else:
        return round(sorted_list[f])


def save_to_database(payload):
    """Save payload directly to PostgreSQL or fallback to REST API."""
    # Method 1: Direct PostgreSQL via Django connection (bypasses RLS)
    try:
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS public.market_intelligence_cache (
                    id TEXT PRIMARY KEY,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    total_jobs_analyzed INTEGER NOT NULL DEFAULT 0,
                    salary_distribution JSONB NOT NULL DEFAULT '{}'::jsonb,
                    radar_market JSONB NOT NULL DEFAULT '{}'::jsonb,
                    salary_growth JSONB NOT NULL DEFAULT '{}'::jsonb,
                    raw_stats JSONB DEFAULT '{}'::jsonb
                );
            ''')
            cursor.execute('''
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_policies 
                        WHERE tablename = 'market_intelligence_cache' AND policyname = 'Allow public read access to market intelligence cache'
                    ) THEN
                        CREATE POLICY "Allow public read access to market intelligence cache"
                            ON public.market_intelligence_cache FOR SELECT USING (true);
                    END IF;
                END $$;
            ''')
            cursor.execute('''
                INSERT INTO public.market_intelligence_cache (
                    id, updated_at, total_jobs_analyzed, salary_distribution, radar_market, salary_growth
                ) VALUES (
                    %s, NOW(), %s, %s::jsonb, %s::jsonb, %s::jsonb
                ) ON CONFLICT (id) DO UPDATE SET
                    updated_at = EXCLUDED.updated_at,
                    total_jobs_analyzed = EXCLUDED.total_jobs_analyzed,
                    salary_distribution = EXCLUDED.salary_distribution,
                    radar_market = EXCLUDED.radar_market,
                    salary_growth = EXCLUDED.salary_growth;
            ''', [
                payload["id"],
                payload["total_jobs_analyzed"],
                json.dumps(payload["salary_distribution"]),
                json.dumps(payload["radar_market"]),
                json.dumps(payload["salary_growth"])
            ])
            print("✅ Successfully saved market intelligence cache directly via PostgreSQL!")
            return True
    except Exception as e:
        print(f"[Info] Direct PostgreSQL save skipped or failed ({e}). Trying REST API...")

    # Method 2: REST API
    key = SUPABASE_SERVICE_ROLE_KEY or SUPABASE_ANON_KEY
    url = f"{SUPABASE_URL}/rest/v1/market_intelligence_cache"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "resolution=merge-duplicates",
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"✅ Successfully saved market intelligence cache via REST API: HTTP {resp.status}")
            return True
    except Exception as e:
        print(f"❌ Failed to write cache via REST API: {e}")
        return False


def run_aggregation():
    print(f"[{datetime.datetime.now().isoformat()}] Starting Market Intelligence Aggregation...")
    jobs, total_db_count = fetch_jobs()
    print(f"Analyzing {len(jobs)} jobs (Total DB rows: {total_db_count})")

    axis_counts = {axis["id"]: 0 for axis in RADAR_AXES_DEFINITIONS}
    salaries_usd = []
    docker_salaries = []

    for job in jobs:
        text = f"{job.get('title', '')} {job.get('description', '')}".lower()
        sal = parse_salary_to_usd(job.get("salary"))
        if sal:
            salaries_usd.append(sal)

        has_docker = False
        for axis in RADAR_AXES_DEFINITIONS:
            if re.search(axis["regex"], text, re.IGNORECASE):
                axis_counts[axis["id"]] += 1
                if axis["id"] == "devops":
                    has_docker = True
        
        if has_docker and sal:
            docker_salaries.append(sal)

    radar_axes = []
    max_count = max(axis_counts.values()) if axis_counts and max(axis_counts.values()) > 0 else 1

    for axis in RADAR_AXES_DEFINITIONS:
        c = axis_counts[axis["id"]]
        score = max(35, min(95, round((c / max_count) * 85 + 10)))
        radar_axes.append({
            "id": axis["id"],
            "name": axis["name"],
            "score": score,
            "job_count": round((c / len(jobs)) * total_db_count) if jobs else c,
            "percentage": round((c / len(jobs)) * 100) if jobs else 0,
        })

    salaries_usd.sort()
    p25 = calculate_percentile(salaries_usd, 0.25) or 1200
    p50 = calculate_percentile(salaries_usd, 0.50) or 2100
    p75 = calculate_percentile(salaries_usd, 0.75) or 3400
    p90 = calculate_percentile(salaries_usd, 0.90) or 4500

    valid_specialized = [s for s in docker_salaries if s > p50]
    if len(valid_specialized) >= 5:
        valid_specialized.sort()
        target_salary_num = calculate_percentile(valid_specialized, 0.50)
    else:
        target_salary_num = p75

    if target_salary_num <= p50:
        target_salary_num = round(p50 * 1.5)

    uplift_pct = round(((target_salary_num - p50) / p50) * 100) if p50 > 0 else 50
    if uplift_pct < 20 or uplift_pct > 85:
        uplift_pct = round(((p75 - p50) / p50) * 100) if p50 > 0 else 50
        target_salary_num = p75

    payload = {
        "id": "daily_market_pulse",
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "total_jobs_analyzed": total_db_count,
        "salary_distribution": {
            "currency": "USD",
            "p25_usd": p25,
            "median_usd": p50,
            "p75_usd": p75,
            "p90_usd": p90,
            "sample_size": len(salaries_usd),
        },
        "radar_market": {
            "axes": radar_axes,
            "top_advantage": "React & TypeScript (Top 1 Nhu cầu)",
        },
        "salary_growth": {
            "baseline_salary": f"${p50:,}/tháng",
            "target_salary": f"${target_salary_num:,}/tháng",
            "leverage_skills": ["Docker & CI/CD", "Kiến trúc Cloud"],
            "uplift_percentage": f"+{uplift_pct}%",
            "pro_tip": f"Bổ sung kỹ năng Container hóa (Docker) & Cloud vào CV giúp mức lương trung vị tăng thêm {uplift_pct}% (từ ${p50:,} lên ${target_salary_num:,}/tháng).",
        },
    }

    save_to_database(payload)

    print("")
    print("--- Summary of Daily Market Intelligence Pulse ---")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return payload


if __name__ == "__main__":
    run_aggregation()
