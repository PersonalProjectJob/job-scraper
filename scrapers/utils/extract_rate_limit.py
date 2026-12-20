from datetime import datetime, timedelta, timezone as datetime_timezone
from email.utils import parsedate_to_datetime
import os

from django.db.models import Q
from django.utils import timezone

from app_dashboard.models import JobLink


RATE_LIMIT_DOMAINS = frozenset({'linkedin', 'topcv'})
FALLBACK_MINUTES = (15, 30, 60)
MAX_RATE_LIMIT_RETRIES = 3
REQUEST_INTERVAL_SECONDS = 5
UNSUCCESSFUL_PROBE_DELAY_SECONDS = 60
LATEST_RETRY_DATE = datetime(9999, 12, 30, tzinfo=datetime_timezone.utc)


def retry_after_deadline(value: str | None, now: datetime) -> datetime | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            digits = value.lstrip('0') or '0'
            max_seconds = int((LATEST_RETRY_DATE - now).total_seconds())
            seconds = int(digits) if len(digits) <= len(str(max_seconds)) else max_seconds
            deadline = now + timedelta(seconds=min(seconds, max_seconds))
        else:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=datetime_timezone.utc)
            deadline = deadline.astimezone(datetime_timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None
    return min(deadline, LATEST_RETRY_DATE) if deadline >= now else None


def rate_limit_deadline(value: str | None, now: datetime, consecutive: int) -> datetime:
    requested = retry_after_deadline(value, now)
    if requested is not None:
        return max(requested, now + timedelta(seconds=REQUEST_INTERVAL_SECONDS))
    minutes = FALLBACK_MINUTES[min(consecutive, len(FALLBACK_MINUTES)) - 1]
    return now + timedelta(minutes=minutes)


def managed_rate_limit_error() -> Q:
    return Q(domain__in=RATE_LIMIT_DOMAINS) & (
        Q(extract_error__retry_at__isnull=False)
        | Q(extract_error__rate_limit_retries__gte=MAX_RATE_LIMIT_RETRIES)
    )


def eligible_extract_links(domain: str, now: datetime | None = None):
    now = now or timezone.now()
    cooldown_unit = int(os.getenv('FAILED_RETRY_COOLDOWN_UNIT_SECONDS', str(30 * 60)))
    ordinary_failures = Q()
    for tries in range(3):
        ordinary_failures |= Q(
            status='FAILED', tried_count=tries,
            updated_at__lte=now - timedelta(seconds=tries * cooldown_unit),
        )
    eligible = Q(status='PENDING') | ordinary_failures
    if domain in RATE_LIMIT_DOMAINS:
        eligible &= ~managed_rate_limit_error()
        eligible |= Q(
            status__in=('PENDING', 'FAILED'), extract_error__retry_at__lte=now,
            extract_error__rate_limit_retries__lt=MAX_RATE_LIMIT_RETRIES,
        )
    return JobLink.objects.filter(eligible, domain=domain)
