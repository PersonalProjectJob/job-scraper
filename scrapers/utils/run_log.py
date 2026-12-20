from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from scrapers.utils.crawl_errors import make_crawl_error, present_crawl_error


@dataclass(frozen=True)
class DomainRunStart:
    log_id: int
    domain: str
    mode: str
    run_date: str
    run_number: int
    configured_runs: int
    started_at: str


@dataclass(frozen=True)
class DomainRunUsage:
    domain: str
    mode: str
    run_date: str
    used_runs: int
    configured_runs: int


def _configured_runs_for_mode(domain_config, mode: str) -> int:
    if mode == 'HARVEST':
        return int(getattr(domain_config, 'harvest_runs_per_day', 0) or 0)
    if mode == 'EXTRACT':
        return int(getattr(domain_config, 'extract_runs_per_day', 0) or 0)
    raise ValueError(f'Unsupported run log mode: {mode!r}')


def counts_toward_quota():
    """Retain empty attempts in history without charging them to the existing schedule."""
    return ~(Q(mode='HARVEST', status__in=['FAILED', 'SUCCESS'], items_count=0)
             | Q(mode='EXTRACT', status='SUCCESS', items_count=0))


def begin_domain_run(
    domain_config, mode: str, force: bool = False, extract_lease_seconds: int = 665,
) -> DomainRunStart | None:
    """
    Create a STARTED run log if today's configured quota is not exhausted (or force=True).

    The TargetDomain row is locked so multiple worker containers cannot reserve
    the same daily run slot concurrently.
    """
    from app_dashboard.models import DomainRunLog, ExtractRateLimit, TargetDomain
    from scrapers.utils.extract_rate_limit import RATE_LIMIT_DOMAINS

    mode = mode.upper()
    now = timezone.now()
    run_date = timezone.localdate(now)
    configured_runs = _configured_runs_for_mode(domain_config, mode)
    if not force and configured_runs <= 0:
        return None

    with transaction.atomic():
        locked_domain = TargetDomain.objects.select_for_update().get(id=domain_config.id)
        if mode == 'EXTRACT' and locked_domain.name in RATE_LIMIT_DOMAINS:
            if ExtractRateLimit.objects.filter(domain=locked_domain, retry_at__gt=now).exists():
                return None
            if DomainRunLog.objects.filter(
                domain=locked_domain.name, mode=mode, status='STARTED',
                started_at__gt=now - timedelta(seconds=extract_lease_seconds),
            ).exists():
                return None
        configured_runs = _configured_runs_for_mode(locked_domain, mode)
        if not force and configured_runs <= 0:
            return None

        completed_or_started_runs = DomainRunLog.objects.filter(
            counts_toward_quota(), domain=locked_domain.name,
            mode=mode,
            run_date=run_date,
        ).count()
        if not force and completed_or_started_runs >= configured_runs:
            return None

        run_log = DomainRunLog.objects.create(
            domain=locked_domain.name,
            mode=mode,
            status='STARTED',
            run_date=run_date,
            run_number=completed_or_started_runs + 1,
            configured_runs=configured_runs,
            started_at=now,
        )

    return DomainRunStart(
        log_id=run_log.id,
        domain=run_log.domain,
        mode=run_log.mode,
        run_date=run_log.run_date.isoformat(),
        run_number=run_log.run_number,
        configured_runs=run_log.configured_runs,
        started_at=timezone.localtime(run_log.started_at).isoformat(),
    )


def get_domain_run_usage(domain_config, mode: str) -> DomainRunUsage:
    from app_dashboard.models import DomainRunLog

    mode = mode.upper()
    now = timezone.now()
    run_date = timezone.localdate(now)
    configured_runs = _configured_runs_for_mode(domain_config, mode)
    used_runs = DomainRunLog.objects.filter(
        counts_toward_quota(), domain=domain_config.name,
        mode=mode,
        run_date=run_date,
    ).count()
    return DomainRunUsage(
        domain=domain_config.name,
        mode=mode,
        run_date=run_date.isoformat(),
        used_runs=used_runs,
        configured_runs=configured_runs,
    )


def finish_domain_run(
    run_log_id: int,
    status: str,
    items_count: int = 0,
    error_message: str = '',
) -> None:
    from app_dashboard.models import DomainRunLog

    DomainRunLog.objects.filter(id=run_log_id, status='STARTED').update(
        status=status.upper(),
        finished_at=timezone.now(),
        items_count=max(0, int(items_count or 0)),
        error_message=(error_message or '')[:5000],
    )


def _summary(failures):
    return ' · '.join(f'{count} × {reason}' for reason, count in failures.most_common())


def _with_duplicates(message, count):
    if not count:
        return message
    return ' · '.join(filter(None, (message, f'Bỏ qua {count} mã tin trùng')))


def finish_harvest_run(log_id, harvester, fatal=None):
    failures = harvester.failures.copy() if harvester else Counter()
    saved = harvester.saved_links if harvester else 0
    if fatal:
        failures[present_crawl_error(fatal)['reason']] += 1
    elif not failures and not harvester.pages_received:
        failures[present_crawl_error(make_crawl_error('browser', kind='NO_REQUESTS'))['reason']] += 1
    message = f'Lưu {saved} link mới · {_summary(failures)}' if failures else ''
    message = _with_duplicates(message, len(getattr(harvester, 'duplicate_ids', ())))
    finish_domain_run(log_id, 'FAILED' if failures else 'SUCCESS', saved, message)


def finish_extract_run(log_id, extractor, fatal=None):
    finish_extract_claims(log_id, extractor.batch_claimed_at, extractor.batch_claims,
                          extractor._rate_limit_released, fatal)


def finish_extract_claims(log_id, claimed_at, attempts, released=0, fatal=None):
    """Count persisted results for this claim, never the number of URLs passed to Crawlee."""
    from django.db.models import Exists, OuterRef
    from app_dashboard.models import JobDetail, JobLink
    from scrapers.utils.shared_postings import SOURCES

    claims = dict(attempts)
    attempted = len(claims) - released
    saved = expired = duplicates = 0
    failures = Counter()
    if claims:
        rows = JobLink.objects.filter(
            pk__in=claims, updated_at__gte=claimed_at,
        ).annotate(has_detail=Exists(JobDetail.objects.filter(job_url=OuterRef('url'))))
        for pk, tries, state, evidence, domain, has_detail in rows.values_list(
            'pk', 'tried_count', 'status', 'extract_error__evidence', 'domain', 'has_detail',
        ):
            if tries != claims[pk]:
                continue
            if state == 'SUCCESS':
                if domain in SOURCES and not has_detail:
                    duplicates += 1
                else:
                    saved += 1
            elif state == 'EXPIRED':
                expired += 1
            elif state == 'FAILED':
                failures[present_crawl_error(evidence)['reason']] += 1
    unresolved = attempted - saved - expired - duplicates - sum(failures.values())
    if unresolved > 0:
        failures['Chưa xác nhận được kết quả của lượt này'] += unresolved
    if fatal:
        reason = present_crawl_error(fatal)['reason']
        if not failures or reason not in failures:
            failures[reason] += 1
    status = 'FAILED' if failures else ('EXPIRED' if expired and not saved else 'SUCCESS')
    message = ''
    if failures:
        message = f'Lưu {saved}/{attempted} tin · hết hạn {expired} · {_summary(failures)}'
    finish_domain_run(log_id, status, saved, _with_duplicates(message, duplicates))
