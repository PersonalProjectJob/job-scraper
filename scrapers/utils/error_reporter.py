import os
import json
import time
import logging
import urllib.request
from typing import Any, Dict, Optional
from collections import Counter, defaultdict

from django.db.models import Count, Max, OuterRef, Subquery
from django.utils import timezone

from scrapers.utils.crawl_errors import present_crawl_error
from scrapers.utils.extract_rate_limit import MAX_RATE_LIMIT_RETRIES, managed_rate_limit_error

logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", '')
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", '')
TELEGRAM_ERROR_TOPIC = int(os.getenv("TELEGRAM_ERROR_TOPIC", "147"))

# In-memory alert cooldown cache: { cluster_key: timestamp }
_ALERT_COOLDOWN: Dict[str, float] = {}
COOLDOWN_SECONDS = 300  # 5 minutes


DOMAIN_LABELS = {
    'linkedin': 'LinkedIn',
    'topcv': 'TopCV',
    'vnworks': 'VietnamWorks',
    'itviec': 'ITviec',
    'topdev': 'TopDev',
    'saramin': 'Saramin Vietnam',
}


def latest_harvest_errors():
    """Only show the last completed search for each source. Failed URLs are counted separately."""
    from app_dashboard.models import DomainRunLog, TargetDomain

    latest = DomainRunLog.objects.filter(
        domain=OuterRef('name'), mode='HARVEST', finished_at__isnull=False,
    ).order_by('-started_at', '-pk').values('pk')[:1]
    ids = TargetDomain.objects.filter(is_active=True, is_harvest_enabled=True).annotate(
        latest=Subquery(latest),
    ).values('latest')
    alerts = []
    for run in DomainRunLog.objects.filter(pk__in=ids, status='FAILED').order_by('-finished_at'):
        when = timezone.localtime(run.finished_at).strftime('%H:%M %d/%m')
        # Historic rows can contain raw exceptions. Only return the new structured summaries.
        reason = run.error_message if run.error_message.startswith('Lưu ') else 'Xem nhật ký lượt chạy.'
        alerts.append(f"{DOMAIN_LABELS.get(run.domain, run.domain)} ({when}) · {reason}")
    return alerts


def aggregate_current_bugs() -> Dict[str, Any]:
    from app_dashboard.models import ExtractRateLimit, JobLink

    now = timezone.now()
    waits = dict(ExtractRateLimit.objects.values_list('domain__name', 'retry_at'))
    failed = JobLink.objects.filter(status='FAILED')
    grouped = failed.values('domain', 'extract_error__evidence__kind').annotate(count=Count('id'), last=Max('updated_at')).order_by()
    domain_counts = Counter()
    cluster_counts = Counter()
    last_seen = {}
    for row in grouped:
        domain = row['domain']
        category = present_crawl_error({'kind': row['extract_error__evidence__kind']})['category']
        domain_counts[domain] += row['count']
        cluster_counts[domain, category] += row['count']
        last_seen[domain, category] = max(row['last'], last_seen.get((domain, category), row['last']))

    total_failed = sum(domain_counts.values())
    total_links = JobLink.objects.count()
    incidents = []
    sample_urls = defaultdict(list)
    for link in failed.select_related('extract_error').order_by('-updated_at', '-id')[:60]:
        error = getattr(link, 'extract_error', None)
        diagnosis = present_crawl_error(error.evidence if error else None)
        retry_notice = ''
        if error and error.retry_at:
            next_retry = max(error.retry_at, waits.get(link.domain, error.retry_at))
            retry_notice = (
                f"Chờ thử lại lúc {timezone.localtime(next_retry).strftime('%H:%M %d/%m')}"
                if next_retry > now else 'Đang chờ lượt thử lại'
            )
        elif error and error.rate_limit_retries >= MAX_RATE_LIMIT_RETRIES:
            retry_notice = f'Đã thử lại {error.rate_limit_retries} lần. Cần xem lại.'
        elif link.tried_count >= 3:
            diagnosis['reason'] += f' · Đã thử {link.tried_count} lần. Không tự thử lại.'
        if retry_notice:
            diagnosis['is_retryable'] = False
        examples = sample_urls[link.domain, diagnosis['category']]
        if len(examples) < 2:
            examples.append(link.url)
        incidents.append({
            'id': link.id,
            'domain': link.domain,
            'domain_label': DOMAIN_LABELS.get(link.domain, link.domain),
            'url': link.url,
            'keyword': link.keyword,
            'tried_count': link.tried_count,
            **diagnosis,
            'retry_notice': retry_notice,
            'updated_at': timezone.localtime(link.updated_at).strftime('%H:%M:%S %d/%m'),
        })

    clusters = []
    for (domain, category), count in cluster_counts.most_common():
        diagnosis = present_crawl_error({'kind': category})
        last = timezone.localtime(last_seen[domain, category]).strftime('%H:%M:%S %d/%m')
        diagnosis['reason'] += f' · Lỗi gần nhất {last}'
        domain_label = DOMAIN_LABELS.get(domain, domain)
        clusters.append({
            'id': f'{domain}_{category.lower()}',
            'domain': domain,
            'domain_label': domain_label,
            **diagnosis,
            'name': f"{domain_label} — {diagnosis['label']}",
            'count': count,
            'percentage': round(count / total_failed * 100, 1),
            'remedy': 'Thử lại khi điều kiện phù hợp.' if diagnosis['is_retryable'] else 'Kiểm tra phản hồi trước khi xử lý.',
            'sample_urls': sample_urls[domain, category],
        })

    return {
        'total_failed': total_failed,
        'harvest_errors': latest_harvest_errors(),
        'requeueable_failed_links': failed.exclude(managed_rate_limit_error()).count(),
        'total_links': total_links,
        'error_rate': round(total_failed / total_links * 100, 1) if total_links else None,
        'clusters': clusters,
        'domain_counts': dict(domain_counts),
        'recent_incidents': incidents,
        'generated_at': timezone.localtime().strftime('%H:%M:%S %d/%m/%Y'),
    }


def send_telegram_error_alert(title: str, message: str, cluster_id: Optional[str] = None, force: bool = False) -> bool:
    """
    Gửi cảnh báo lỗi lên Telegram Topic 147 có cơ chế chống spam (Throttling 5 phút).
    """
    now = time.time()
    key = cluster_id or title
    if not force and key in _ALERT_COOLDOWN:
        if now - _ALERT_COOLDOWN[key] < COOLDOWN_SECONDS:
            logger.info(f"Telegram alert throttled for key: {key} ({int(COOLDOWN_SECONDS - (now - _ALERT_COOLDOWN[key]))}s remaining)")
            return False

    if not TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN not configured.")
        return False

    full_text = f"🚨 <b>{title}</b>\n\n{message}"

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "message_thread_id": TELEGRAM_ERROR_TOPIC,
        "text": full_text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }

    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            if data.get("ok"):
                _ALERT_COOLDOWN[key] = now
                logger.info(f"Telegram alert sent successfully to topic {TELEGRAM_ERROR_TOPIC}")
                return True
            else:
                logger.error(f"Telegram API returned error: {data}")
                return False
    except Exception as e:
        logger.error(f"Failed to send Telegram alert: {e}")
        return False
