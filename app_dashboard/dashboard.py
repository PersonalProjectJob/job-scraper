"""Read models for the crawler admin and its live statistics endpoint."""
import json
import logging
import os
import re
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.db import DatabaseError, connection, transaction
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from scrapers.utils.ai_helper import DEEPSEEK_MODEL, is_deepseek_configured
from scrapers.utils.extract_rate_limit import managed_rate_limit_error
from scrapers.utils.run_log import counts_toward_quota
from .models import DomainRunLog, ExtractRateLimit, JobDetail, JobLink, JobLinkError, Keyword, ProxyConfig, TargetDomain

logger = logging.getLogger(__name__)
METRICS_PATH = Path(settings.BASE_DIR) / 'storage' / 'dashboard-metrics.json'
METRICS_TTL = timedelta(seconds=90)
DOMAIN_STYLE = {
    'topcv': ('TopCV', 'emerald', '#10B981'),
    'vnworks': ('VietnamWorks', 'sky', '#0EA5E9'),
    'vietnamworks': ('VietnamWorks', 'sky', '#0EA5E9'),
    'itviec': ('ITviec', 'rose', '#F43F5E'),
    'topdev': ('TopDev', 'amber', '#F59E0B'),
    'saramin': ('Saramin Vietnam', 'indigo', '#6366F1'),
    'linkedin': ('LinkedIn', 'blue', '#3B82F6'),
}
PROXY_EVENT_NAMES = {
    'enabled': 'đã nạp proxy', 'empty': 'không nạp proxy',
    'disabled_by_env': 'tắt qua môi trường', 'load_failed': 'lỗi nạp proxy',
}


def percentage(part, total):
    return round(100 * part / total, 1) if total else None


def keyword_category(name):
    name = name.casefold().strip()
    if 'design' in name or 'figma' in name or re.search(r'\b(ui|ux)\b', name):
        return 'design'
    if re.search(r'\b(qa|qc|quality assurance|quality control|tester|testing)\b', name):
        return 'qa_qc'
    if re.search(r'\b(pm|po|(project|product) (manager|owner))\b', name):
        return 'management'
    if re.search(r'\b(ai|data|analyst|machine learning)\b', name):
        return 'data_ai'
    if re.search(r'\b(devops|sre|cloud|docker|kubernetes|k8s)\b', name):
        return 'devops'
    return 'engineering'


def keywords_context():
    rows = list(Keyword.objects.order_by('pk').values('id', 'name', 'is_active'))
    groups = defaultdict(list)
    for keyword in rows:
        groups[keyword_category(keyword['name'])].append(keyword)
    return {
        'total_keywords_count': len(rows),
        'active_keywords_count': sum(k['is_active'] for k in rows),
        'vip_design_keywords': groups['design'],
        'engineering_count': len(groups['engineering']) + len(groups['devops']),
        **{f'{key}_keywords': groups[key] for key in ('qa_qc', 'management', 'engineering', 'devops', 'data_ai')},
    }


def read_host_metrics(now):
    unavailable = {'available': False, 'services': [], 'message': 'Chưa có số đo máy chủ'}
    try:
        snapshot = json.loads(METRICS_PATH.read_text(encoding='utf-8'))
        measured = parse_datetime(snapshot['measured_at'])
        local_time = timezone.localtime(measured).strftime('%H:%M:%S %d/%m')
        if not -timedelta(seconds=5) <= now - measured <= METRICS_TTL:
            return {**unavailable, 'message': f'Số đo đã cũ hoặc sai giờ ({local_time})'}
        cpu, used, total = (snapshot[k] for k in ('cpu_pct', 'memory_used_mb', 'memory_total_mb'))
        if not (0 <= cpu <= 100 and 0 <= used <= total and total > 0):
            return unavailable
        services = []
        for item in snapshot['services']:
            service = {'service': item['service'], 'state': item['state'], 'events': {}}
            logs = item.get('logs')
            if logs:
                service.update(lines=int(logs['lines']), timeouts=int(logs['timeouts']))
                for domain, event in logs['proxies'].items():
                    at = timezone.localtime(parse_datetime(event['at'])).strftime('%H:%M:%S')
                    label = PROXY_EVENT_NAMES[event['status']]
                    service['events'][domain] = f"{item['service']} {at} · Crawlee {label}"
            services.append(service)
        return dict(available=True, host=snapshot['host'], measured_at=local_time, services=services,
                    cpu_pct=cpu, memory_used_mb=used, memory_total_mb=total)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return unavailable


def vector_context():
    # Embedding is maintained outside Django migrations. Missing schema is not 100% coverage.
    missing = dict(embedded_jobs=None, pending_vector_jobs=None, vector_coverage=None,
                   vector_coverage_str='Chưa có dữ liệu', vector_type=None)
    if connection.vendor != 'postgresql':
        return missing
    try:
        with transaction.atomic(), connection.cursor() as cursor:
            table = JobDetail._meta.db_table
            cursor.execute("""
                SELECT format_type(atttypid, atttypmod) FROM pg_attribute
                WHERE attrelid = %s::regclass AND attname = 'embedding' AND NOT attisdropped
            """, [table])
            column = cursor.fetchone()
            if not column:
                return missing
            cursor.execute(f'SELECT COUNT(*), COUNT(embedding) FROM {connection.ops.quote_name(table)}')
            total, embedded = cursor.fetchone()
    except DatabaseError:
        logger.warning('Vector statistics unavailable', exc_info=True)
        return missing
    rate = percentage(embedded, total)
    return dict(embedded_jobs=embedded, pending_vector_jobs=total - embedded,
                vector_coverage=rate, vector_coverage_str=f'{rate}%' if rate is not None else '—',
                vector_type=column[0])


def daily_counts(queryset, field, start, end):
    return dict(queryset.filter(**{f'{field}__gte': start, f'{field}__lt': end})
                .annotate(day=TruncDate(field)).values('day').order_by()
                .annotate(n=Count('pk')).values_list('day', 'n'))


def domain_status(domain, counts, retry_at, scheduled, runs):
    if not domain.is_active:
        return 'paused', 'Tạm dừng'
    if not domain.is_extract_enabled:
        return 'paused', 'Đã tắt bóc tách'
    if retry_at:
        return 'paused', timezone.localtime(retry_at).strftime('Chờ thử lại %H:%M %d/%m')
    if counts['PROCESSING']:
        return 'running', f"{counts['PROCESSING']} link PROCESSING"
    if not domain.extract_runs_per_day:
        return 'paused', 'Không có lịch bóc tách'
    if runs >= domain.extract_runs_per_day:
        return 'done', f'Đạt hạn mức ({runs}/{domain.extract_runs_per_day})'
    if counts['PENDING'] or scheduled:
        return 'idle', f"{counts['PENDING']} chờ · {scheduled} hẹn thử lại"
    return 'idle', 'Không có link chờ'


def database_context(now, services):
    today = timezone.localdate(now)
    dates = [today - timedelta(days=i) for i in range(6, -1, -1)]
    start = timezone.make_aware(datetime.combine(dates[0], time.min))
    end = timezone.make_aware(datetime.combine(today + timedelta(days=1), time.min))
    details = daily_counts(JobDetail.objects, 'scraped_at', start, end)
    errors = daily_counts(JobLink.objects.filter(status='FAILED'), 'updated_at', start, end)
    jobs = JobDetail.objects.count()
    by_domain = defaultdict(Counter)
    totals = Counter()
    for row in JobLink.objects.values('domain', 'status').annotate(n=Count('pk')).order_by():
        by_domain[row['domain']][row['status']] += row['n']
        totals[row['status']] += row['n']
    total_links = sum(totals.values())
    matched = dict(JobLink.objects.filter(url__in=JobDetail.objects.values('job_url'))
                   .values('domain').order_by().annotate(n=Count('pk')).values_list('domain', 'n'))
    waits = dict(ExtractRateLimit.objects.filter(retry_at__gt=now).values_list('domain_id', 'retry_at'))
    retries = dict(JobLinkError.objects.filter(job_link__status='FAILED', retry_at__isnull=False)
                   .values('job_link__domain').order_by().annotate(n=Count('pk')).values_list('job_link__domain', 'n'))
    daily_runs = (DomainRunLog.objects.filter(run_date=today, mode='EXTRACT').values('domain')
                  .order_by().annotate(n=Count('pk'), used=Count('pk', filter=counts_toward_quota())))
    runs = {row['domain']: (row['n'], row['used']) for row in daily_runs}
    active_proxies = list(ProxyConfig.objects.filter(is_active=True)
                          .order_by('priority', 'pk').values('domain_id', 'name'))
    proxy_counts = Counter(p['domain_id'] for p in active_proxies)
    domains = []
    targets = list(TargetDomain.objects.order_by('id'))
    names = {d.name for d in targets}
    for d in targets:
        aliases = {d.name}
        if d.name in ('vnworks', 'vietnamworks'):
            aliases.update({'vnworks', 'vietnamworks'} - names)
        counts = sum((by_domain[name] for name in aliases), Counter())
        size = sum(counts.values())
        display, badge, accent = DOMAIN_STYLE.get(d.name.lower(), (d.name, 'slate', '#94A3B8'))
        scheduled = sum(retries.get(name, 0) for name in aliases)
        run_count, used = runs.get(d.name, (0, 0))
        state, label = domain_status(d, counts, waits.get(d.id), scheduled, used)
        if used != run_count:
            label += f' · Đã chạy {run_count} lượt kể cả lô rỗng'
        rate = percentage(counts['SUCCESS'], size)
        domains.append({
            'id': d.id, 'name': d.name, 'display_name': display, 'badge_color': badge, 'accent': accent,
            'is_active': d.is_active, 'is_harvest_enabled': d.is_harvest_enabled,
            'is_extract_enabled': d.is_extract_enabled, 'is_proxy_enabled': d.is_proxy_enabled,
            'proxy_count': (proxy_counts[d.pk] or proxy_counts[None]) if d.is_proxy_enabled else 0,
            'proxy_events': [s['events'][d.name] for s in services if d.name in s['events']],
            'harvest_runs_per_day': d.harvest_runs_per_day, 'extract_runs_per_day': d.extract_runs_per_day,
            'runs_today': run_count, 'quota_used': used, 'jobs_count': sum(matched.get(name, 0) for name in aliases),
            'pass_rate': rate, 'pass_label': f'{rate}%' if rate is not None else '—',
            'links_count': size, 'success_links': counts['SUCCESS'], 'expired_links': counts['EXPIRED'],
            'pending_links': counts['PENDING'], 'failed_links': counts['FAILED'],
            'processing_links': counts['PROCESSING'], 'scheduled_retries': scheduled,
            'c_badge': f'dd-status-badge-{state}', 'c_text': label,
        })
    active = [d for d in domains if d['is_active']]
    values = [details.get(day, 0) for day in dates]
    return {
        'database_available': True, 'total_jobs': f'{jobs:,}', 'total_jobs_raw': jobs,
        'new_jobs_today': values[-1], 'total_links': f'{total_links:,}', 'failed_links': totals['FAILED'],
        'requeueable_failed_links': JobLink.objects.filter(status='FAILED').exclude(managed_rate_limit_error()).count(),
        'pending_links': totals['PENDING'], 'success_links': totals['SUCCESS'],
        'processing_links': totals['PROCESSING'], 'expired_links': totals['EXPIRED'],
        'success_rate': percentage(totals['SUCCESS'], total_links),
        'proxy': {'active_count': len(active_proxies), 'names': [p['name'] for p in active_proxies],
                  'enabled_domains': sum(d['is_proxy_enabled'] for d in active),
                  'configured_domains': sum(bool(d['proxy_count']) for d in active)},
        'domains': domains, 'active_count': len(active),
        'harvest_count': sum(d['is_harvest_enabled'] for d in active),
        'extract_count': sum(d['is_extract_enabled'] for d in active),
        'active_names': ', '.join(d['display_name'] for d in active),
        'recent_logs': list(DomainRunLog.objects.order_by('-started_at', '-id')[:12]),
        'chart_dates_json': [day.strftime('%d/%m') for day in dates],
        'chart_counts_json': values, 'chart_success_json': values,
        'chart_errors_json': [errors.get(day, 0) for day in dates],
        **keywords_context(), **vector_context(),
    }


def get_crawler_dashboard_context():
    now = timezone.now()
    host = read_host_metrics(now)
    portal = os.environ.get('JOB360_PORTAL_URL', '').strip()
    try:
        url = urlsplit(portal)
        if url.scheme != 'https' or not url.hostname or url.username or url.password:
            portal = ''
    except ValueError:
        portal = ''
    result = {
        'host_metrics': host, 'server_time': timezone.localtime(now).strftime('%H:%M:%S %d/%m/%Y'),
        'portal_url': portal, 'is_deepseek_active': is_deepseek_configured(), 'deepseek_model': DEEPSEEK_MODEL,
        'log_statuses': [code for code, _ in DomainRunLog.STATUS_CHOICES],
    }
    try:
        result.update(database_context(now, host['services']))
    except DatabaseError:
        logger.exception('Crawler database statistics unavailable')
        result.update(database_available=False, domains=[], recent_logs=[], failed_links=None,
                      chart_dates_json=[], chart_counts_json=[], chart_success_json=[], chart_errors_json=[])
    return result
