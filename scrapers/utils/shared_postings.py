"""TopDev and Saramin expose the same numeric posting IDs under different URLs."""
import re
from urllib.parse import urlsplit

from django.db import transaction

from app_dashboard.models import JobDetail, JobLink, TargetDomain


SOURCES = ('topdev', 'saramin')
POSTING_PATH = re.compile(r'^/(?:detail-jobs|viec-lam)/[^/]+-([0-9]+)/?$')


def posting_id(url):
    match = POSTING_PATH.fullmatch(urlsplit(url).path)
    return match[1] if match else None


def is_source_url(domain, url):
    try:
        parts = urlsplit(url)
        return (domain in SOURCES and parts.scheme == 'https'
                and parts.netloc in (domain + '.vn', 'www.' + domain + '.vn'))
    except ValueError:
        return False


def lock_sources():
    # Both workers lock in the same order, including when no link exists yet.
    list(TargetDomain.objects.select_for_update().filter(
        name__in=SOURCES,
    ).order_by('pk').values_list('pk', flat=True))


def posting_pattern(ids):
    # Match historical URLs with tracking parameters and Vietnamese slugs too.
    return (r'^https?://(www\.)?(topdev|saramin)\.vn/(detail-jobs|viec-lam)/[^/?#]+-('
            + '|'.join(ids) + r')/?([?#].*)?$')


@transaction.atomic
def save_new_postings(domain, keyword, urls, limit, *, duplicate_ids=None):
    """Reserve one link per ID, permitting a second source after a failure."""
    candidates = {}
    for url in urls:
        if not is_source_url(domain, url):
            continue
        parts = urlsplit(url)
        key = posting_id(url)
        if key:
            candidates.setdefault(key, parts._replace(query='', fragment='').geturl())
    if not candidates or limit <= 0:
        return 0

    lock_sources()
    incoming = set(candidates)
    pattern = posting_pattern(candidates)
    known = JobLink.objects.filter(domain__in=SOURCES, url__regex=pattern)
    for source, url, status in known.values_list('domain', 'url', 'status'):
        if source == domain or status not in ('FAILED', 'EXPIRED'):
            candidates.pop(posting_id(url), None)
    if candidates:
        for url in JobDetail.objects.filter(job_url__regex=pattern).values_list('job_url', flat=True):
            candidates.pop(posting_id(url), None)

    rows = [JobLink(url=url, domain=domain, keyword=keyword, status='PENDING')
            for url in list(candidates.values())[:limit]]
    JobLink.objects.bulk_create(rows)
    if duplicate_ids is not None:
        duplicate_ids.update(incoming - candidates.keys())
    return len(rows)


def other_source_saved(url):
    """Check again under the save transaction in case the failed link was retried."""
    key = posting_id(url)
    if not key:
        return False
    lock_sources()
    return JobDetail.objects.exclude(job_url=url).filter(job_url__regex=posting_pattern([key])).exists()
