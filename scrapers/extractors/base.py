import abc
import asyncio
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import random
from typing import Any, Dict, List

from asgiref.sync import sync_to_async
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from crawlee import Request, ConcurrencySettings
from crawlee.crawlers import PlaywrightCrawler, PlaywrightCrawlingContext
from crawlee.fingerprint_suite import DefaultFingerprintGenerator, HeaderGeneratorOptions
from crawlee.proxy_configuration import ProxyConfiguration

from scrapers.utils.browser_pool import build_browser_pool, get_browser_backend
from scrapers.utils.crawl_errors import access_challenge, make_crawl_error
from scrapers.utils.extract_rate_limit import (
    FALLBACK_MINUTES, MAX_RATE_LIMIT_RETRIES, RATE_LIMIT_DOMAINS, REQUEST_INTERVAL_SECONDS,
    UNSUCCESSFUL_PROBE_DELAY_SECONDS, eligible_extract_links, rate_limit_deadline,
)
from scrapers.utils.proxy import load_proxy_configuration, mask_proxy_url, _fetch_proxy_urls_safely
from app_dashboard.models import ExtractRateLimit, JobLink, JobDetail, JobLinkError

logger = logging.getLogger(__name__)


@transaction.atomic
def fail_owned_batch_links(claimed_at: datetime, attempts: list[tuple[int, int]], *, evidence=None, fallback=None) -> int:
    if not attempts:
        return 0

    owned_attempts = Q()
    for link_id, tried_count in attempts:
        owned_attempts |= Q(id=link_id, tried_count=tried_count)
    owned_links = JobLink.objects.filter(owned_attempts, status='PROCESSING', updated_at=claimed_at)
    owned_ids = list(owned_links.select_for_update().values_list('id', flat=True))
    if not owned_ids:
        return 0

    fallback = fallback or make_crawl_error('batch', kind='BATCH_INTERRUPTED')
    evidence = evidence or {}
    JobLinkError.objects.bulk_create(
        [JobLinkError(job_link_id=link_id, evidence=evidence.get(link_id, fallback)) for link_id in owned_ids],
        update_conflicts=True, update_fields=['evidence', 'retry_at', 'rate_limit_retries'], unique_fields=['job_link'],
    )
    return owned_links.update(status='FAILED', updated_at=timezone.now())


class BaseExtractor(abc.ABC):
    def __init__(
        self,
        domain: str,
        max_requests_per_crawl: int = 50,
        proxy_config: ProxyConfiguration | None = None,
        max_session_rotations: int = 5,
        retry_on_blocked: bool = False,
        domain_config=None,
    ):
        self.domain = domain
        self.max_requests_per_crawl = max_requests_per_crawl
        self.proxy_configuration = proxy_config or load_proxy_configuration(self.domain, component='Extractor')
        self.max_session_rotations = max_session_rotations
        self.retry_on_blocked = retry_on_blocked
        self.domain_config = domain_config
        self.batch_claims: list[tuple[int, int]] = []
        self.batch_claimed_at: datetime | None = None
        self.batch_claim_file: Path | None = None
        self._batch_errors: dict[int, dict] = {}
        self.http_route = None
        self.browser_route = 'proxy' if self.proxy_configuration else 'direct'
        self._claimed_links: dict[int, JobLink] = {}
        self._requested_links: set[int] = set()
        self._rate_limit_configured = domain in RATE_LIMIT_DOMAINS
        self._rate_limit_probe = False
        self._rate_limit_hit = False
        self._rate_limit_recorded = False
        self._rate_limit_retry_after = None
        self._rate_limit_released = 0
        self._next_request_at = 0.0
        self.crawlee_storage_dir = self._get_domain_storage_dir()
        self.crawlee_configuration = None
        self._init_crawlee_configuration()

        self.request_delay_min_seconds = self._resolve_config_float('request_delay_min_seconds', 0.5)
        self.request_delay_max_seconds = self._resolve_config_float('request_delay_max_seconds', 1.5)
        self.job_read_time_seconds = self._resolve_config_int('job_read_time_seconds', 0)
        self.page_scroll_step_count = self._resolve_config_int('page_scroll_step_count', 3)
        self.page_scroll_step_delay_seconds = self._resolve_config_float('page_scroll_step_delay_seconds', 0.5)

    def _init_crawlee_configuration(self) -> None:
        try:
            from crawlee.configuration import Configuration
            os.environ['CRAWLEE_STORAGE_DIR'] = self.crawlee_storage_dir
            self.crawlee_configuration = Configuration(storage_dir=self.crawlee_storage_dir)
        except Exception as e:
            logger.warning('Failed to initialize Crawlee Configuration: %s', e)

    def _resolve_config_float(self, field_name: str, default: float) -> float:
        if self.domain_config and hasattr(self.domain_config, field_name):
            val = getattr(self.domain_config, field_name)
            if val is not None:
                try:
                    return float(val)
                except ValueError:
                    pass
        return default

    def _resolve_config_int(self, field_name: str, default: int) -> int:
        if self.domain_config and hasattr(self.domain_config, field_name):
            val = getattr(self.domain_config, field_name)
            if val is not None:
                try:
                    return int(val)
                except ValueError:
                    pass
        return default

    def _get_domain_storage_dir(self) -> str:
        base_storage_dir = os.getenv('CRAWLEE_STORAGE_DIR') or './storage/extract'
        return str(Path(base_storage_dir) / self.domain / timezone.localdate().isoformat())

    async def get_domain_proxy_url(self) -> str | None:
        try:
            urls = await sync_to_async(_fetch_proxy_urls_safely)(self.domain)
        except Exception:
            logger.warning('Unable to read proxy configuration for %s', self.domain)
            urls = []
        self.http_route = 'proxy' if urls else 'direct'
        return urls[0] if urls else None

    async def pace_request(self, link_id: int) -> None:
        if self._rate_limit_configured:
            self._requested_links.add(link_id)
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, self._next_request_at - loop.time()))
            self._next_request_at = loop.time() + REQUEST_INTERVAL_SECONDS

    async def handle_rate_limit(self, link_id: int, stage: str, status, headers) -> bool:
        if not self._rate_limit_configured or status != 429:
            return False
        self._rate_limit_hit = True
        self.note_failure(link_id, stage, http_status=429)
        self._rate_limit_retry_after = headers.get('retry-after') if headers else None
        self._rate_limit_released = await self.record_rate_limit(link_id)
        return True

    def save_domain_cooldown(self) -> datetime:
        # Commit the shared pause before updating individual claims.
        with transaction.atomic():
            now = timezone.now()
            state, _ = ExtractRateLimit.objects.select_for_update().get_or_create(
                domain_id=self.domain_config.pk,
                defaults={'retry_at': now, 'consecutive_responses': 0},
            )
            state.consecutive_responses = min(state.consecutive_responses + 1, len(FALLBACK_MINUTES))
            deadline = rate_limit_deadline(self._rate_limit_retry_after, now, state.consecutive_responses)
            state.retry_at = max(state.retry_at, deadline)
            state.save(update_fields=['retry_at', 'consecutive_responses'])
        self._rate_limit_recorded = True
        return state.retry_at

    @sync_to_async
    def record_rate_limit(self, link_id: int) -> int:
        retry_at = self.save_domain_cooldown()
        return self.finish_rate_limited_claims(link_id, retry_at)

    @transaction.atomic
    def finish_rate_limited_claims(self, link_id: int, retry_at: datetime) -> int:
        link = self.owned_link(link_id).select_for_update().first()
        if link is not None:
            error = JobLinkError.objects.filter(job_link=link).first()
            retries = error.rate_limit_retries + 1 if error and error.retry_at is not None else 0
            JobLinkError.objects.update_or_create(
                job_link=link,
                defaults={
                    'evidence': self._batch_errors[link_id],
                    'retry_at': retry_at if retries < MAX_RATE_LIMIT_RETRIES else None,
                    'rate_limit_retries': retries,
                },
            )
            link.status = 'FAILED'
            link.save(update_fields=['status', 'updated_at'])

        # Refund the claim for each still-owned sibling that has not sent a request.
        siblings = list(JobLink.objects.filter(
            id__in=self._claimed_links.keys() - self._requested_links,
            status='PROCESSING', updated_at=self.batch_claimed_at,
        ).select_for_update())
        released = []
        for sibling in siblings:
            original = self._claimed_links[sibling.pk]
            if sibling.tried_count == original.tried_count + 1:
                sibling.status = original.status
                sibling.tried_count = original.tried_count
                sibling.updated_at = original.updated_at
                released.append(sibling)
        JobLink.objects.bulk_update(released, ['status', 'tried_count', 'updated_at'])
        logger.warning(
            "[%s] HTTP 429 for link #%d. Extract paused until %s. Released %d other claims.",
            self.domain, link_id, timezone.localtime(retry_at).isoformat(), len(released),
        )
        return len(released)

    @sync_to_async
    def finish_rate_limit_wait(self) -> None:
        if self._rate_limit_hit:
            if not self._rate_limit_recorded:
                # Keep the run reservation if a second attempt to record the pause fails.
                self.save_domain_cooldown()
        elif self._rate_limit_probe:
            retry_at = timezone.now() + timedelta(seconds=UNSUCCESSFUL_PROBE_DELAY_SECONDS)
            ExtractRateLimit.objects.filter(
                domain_id=self.domain_config.pk, retry_at__lt=retry_at,
            ).update(retry_at=retry_at)

    def _setup_crawler(self) -> PlaywrightCrawler:
        concurrency_settings = ConcurrencySettings(
            desired_concurrency=1 if self._rate_limit_configured else 3,
            min_concurrency=1,
            max_concurrency=1 if self._rate_limit_configured else 5,
        )

        browser_pool = build_browser_pool(headless=True)
        crawler_options: dict[str, Any] = {
            'max_requests_per_crawl': self.max_requests_per_crawl,
            'concurrency_settings': concurrency_settings,
            'request_handler_timeout': timedelta(seconds=60),
            'max_session_rotations': self.max_session_rotations,
            'retry_on_blocked': self.retry_on_blocked,
            'proxy_configuration': self.proxy_configuration,
            'configuration': self.crawlee_configuration,
        }

        if browser_pool:
            crawler_options['browser_pool'] = browser_pool
        else:
            fingerprint_generator = DefaultFingerprintGenerator(
                header_options=HeaderGeneratorOptions(
                    browsers=['chrome', 'edge'],
                    operating_systems=['windows', 'macos'],
                    devices=['desktop'],
                )
            )
            crawler_options.update(
                {
                    'headless': True,
                    'browser_type': 'chromium',
                    'fingerprint_generator': fingerprint_generator,
                }
            )

        if self._rate_limit_configured:
            crawler_options.update(max_request_retries=0, max_session_rotations=0, ignore_http_error_status_codes=[429])
        crawler = PlaywrightCrawler(**crawler_options)

        if self._rate_limit_configured:
            @crawler.pre_navigation_hook
            async def pace_navigation(context):
                await self.pace_request(context.request.user_data.get('link_id'))

            @crawler.post_navigation_hook
            async def stop_on_rate_limit(context):
                link_id = context.request.user_data.get('link_id')
                if link_id and context.response.status == 429:
                    try:
                        await self.handle_rate_limit(link_id, 'browser', 429, context.response.headers)
                    finally:
                        crawler.stop('HTTP 429 received.')

        @crawler.router.default_handler
        async def request_handler(context: PlaywrightCrawlingContext) -> None:
            link_id = context.request.user_data.get('link_id')
            response = getattr(context, 'response', None)
            http_status = getattr(response, 'status', None)
            preceding_error = self._batch_errors.get(link_id)
            if self._rate_limit_hit:
                return
            try:
                if link_id and http_status is not None and http_status >= 400:
                    self.note_failure(link_id, 'browser', http_status=http_status)
                    await self.save_job_detail(link_id, {}, is_success=False)
                    return
                try:
                    if await self.try_process_raw_html(context):
                        return
                except Exception as e:
                    if link_id:
                        self.note_failure(link_id, 'parse', http_status=http_status, kind='PARSER_FAIL', route=self.browser_route)
                    logger.warning(
                        f"Raw HTML extraction failed for {context.request.url}; falling back to Playwright: {e}"
                    )

                try:
                    await context.page.wait_for_load_state('domcontentloaded', timeout=15000)
                except Exception:
                    pass

                await asyncio.sleep(random.uniform(self.request_delay_min_seconds, self.request_delay_max_seconds))
                await self._simulate_human_behavior(context.page)
                await self.process_page(context)
                if link_id and self._batch_errors.get(link_id) is preceding_error:
                    # The browser may load a page for which this domain has no detail reader.
                    # Only unresolved claims consume this evidence at the end of the batch.
                    title = await context.page.title()
                    kind = 'ACCESS_CHALLENGE' if access_challenge(f'<title>{title}</title>') else 'NO_HANDLER'
                    self.note_failure(link_id, 'browser', http_status=http_status, kind=kind)
            except Exception as e:
                logger.error(f"Error in request_handler for {context.request.url}: {e}")
                if link_id:
                    self.note_failure(link_id, 'browser', http_status=http_status, exception=e)
                    await self.save_job_detail(link_id, {}, is_success=False)

        @crawler.failed_request_handler
        async def failed_request_handler(context: PlaywrightCrawlingContext, error: Exception) -> None:
            if self._rate_limit_hit:
                return
            logger.error(f"Failed to fetch {context.request.url}: {type(error).__name__} - {error}")
            link_id = context.request.user_data.get('link_id')
            if link_id:
                response = getattr(context, 'response', None)
                self.note_failure(link_id, 'browser', exception=error, http_status=getattr(response, 'status', None))
                await self.save_job_detail(link_id, {}, is_success=False)

        return crawler

    async def _simulate_human_behavior(self, page) -> None:
        try:
            scroll_steps = max(1, self.page_scroll_step_count)
            scroll_delay = max(0.1, self.page_scroll_step_delay_seconds)
            for _ in range(scroll_steps):
                scroll_delta = random.randint(200, 500)
                await page.evaluate(f'window.scrollBy(0, {scroll_delta})')
                await asyncio.sleep(scroll_delay)
        except Exception:
            pass

    @abc.abstractmethod
    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        pass

    async def try_process_raw_html(self, context: PlaywrightCrawlingContext) -> bool:
        return False

    def build_request_url(self, link: JobLink) -> str:
        return link.url

    def note_failure(self, link_id: int, stage: str, **evidence) -> None:
        if stage in ('browser', 'http', 'parse'):
            evidence.setdefault('route', self.browser_route if stage == 'browser' else self.http_route)
        self._batch_errors[link_id] = make_crawl_error(stage, **evidence)

    def note_response_failure(self, link_id: int, response) -> None:
        status = response.status_code
        if status >= 400:
            self.note_failure(link_id, 'http', http_status=status)
        elif access_challenge(response.text):
            self.note_failure(link_id, 'http', http_status=status, kind='ACCESS_CHALLENGE')
        else:
            kind = 'UNEXPECTED_REDIRECT' if 300 <= status < 400 else 'PARSER_FAIL'
            self.note_failure(link_id, 'http' if status >= 300 else 'parse', http_status=status, kind=kind)

    def owned_link(self, link_id: int):
        return JobLink.objects.filter(
            pk=link_id, status='PROCESSING', updated_at=self.batch_claimed_at,
            tried_count=dict(self.batch_claims).get(link_id),
        )

    @sync_to_async
    def fetch_pending_links(self, batch_size: int = 10) -> List[JobLink]:
        self.batch_claimed_at = None
        self.batch_claims = []
        self._batch_errors.clear()
        self._claimed_links.clear()
        self._requested_links.clear()
        self._rate_limit_probe = False
        self._rate_limit_hit = False
        self._rate_limit_recorded = False
        self._rate_limit_retry_after = None
        self._rate_limit_released = 0
        now = timezone.now()
        with transaction.atomic():
            eligible = eligible_extract_links(self.domain, now)
            if self._rate_limit_configured:
                state = ExtractRateLimit.objects.filter(domain_id=self.domain_config.pk).first()
                if state and state.retry_at > now:
                    return []
                self._rate_limit_probe = state is not None
                if self._rate_limit_probe:
                    batch_size = 1
                eligible = eligible.order_by(F('extract_error__retry_at').asc(nulls_last=True), 'pk')
            links = list(eligible.select_for_update(skip_locked=True, of=('self',))[:batch_size])

            if not links:
                return []

            claimed_at = timezone.now()
            attempts = [(link.id, link.tried_count + 1) for link in links]
            if self.batch_claim_file:
                temporary_path = self.batch_claim_file.with_suffix('.tmp')
                temporary_path.write_text(json.dumps({
                    'claimed_at': claimed_at.isoformat(),
                    'attempts': attempts,
                }), encoding='utf-8')
                temporary_path.replace(self.batch_claim_file)

            link_ids = [link.id for link in links]
            JobLink.objects.filter(id__in=link_ids).update(
                status='PROCESSING',
                tried_count=F('tried_count') + 1,
                updated_at=claimed_at,
            )

        self.batch_claimed_at = claimed_at
        self.batch_claims = attempts
        self._claimed_links = {link.pk: link for link in links}
        return links

    @sync_to_async
    def fail_unfinished_batch_links(self, fallback=None) -> None:
        if self.batch_claimed_at is None:
            return

        count = fail_owned_batch_links(
            self.batch_claimed_at, self.batch_claims,
            evidence=self._batch_errors, fallback=fallback or make_crawl_error('batch'),
        )
        if count:
            logger.warning("Marked %d unfinished links as FAILED after interrupted %s batch.", count, self.domain)

    @sync_to_async
    def save_job_detail(self, link_id: int, data: Dict[str, Any], is_success: bool = True) -> None:
        try:
            with transaction.atomic():
                link = self.owned_link(link_id).select_for_update().first()
                if link is None:
                    return
                if is_success:
                    JobDetail.objects.update_or_create(
                        job_url=link.url,
                        defaults={
                            'title': (data.get('title') or '')[:500],
                            'company_name': (data.get('company_name') or '')[:250],
                            'company_url': (data.get('company_url') or '')[:1000],
                            'contract_type': (data.get('contract_type') or '')[:100],
                            'deadline': (data.get('deadline') or '')[:100],
                            'description': data.get('description', ''),
                            'experience_level': (data.get('experience_level') or '')[:100],
                            'location': (data.get('location') or '')[:250],
                            'posted_time': (data.get('posted_time') or '')[:100],
                            'salary': (data.get('salary') or '')[:250],
                            'sector': (data.get('sector') or '')[:250],
                        },
                    )
                    link.status = 'SUCCESS'
                    JobLinkError.objects.filter(job_link=link).delete()
                    if self._rate_limit_probe:
                        ExtractRateLimit.objects.filter(domain_id=self.domain_config.pk).delete()
                else:
                    link.status = 'FAILED'
                    JobLinkError.objects.update_or_create(
                        job_link=link,
                        defaults={
                            'evidence': self._batch_errors.get(link.id) or make_crawl_error('batch'),
                            'retry_at': None,
                            'rate_limit_retries': 0,
                        },
                    )

                link.save(update_fields=['status', 'updated_at'])
                status_text = 'SUCCESS' if is_success else 'FAILED'
                logger.info(f"Updated link #{link.id} ({link.url[:60]}) status to {status_text}")
        except Exception as e:
            self.note_failure(link_id, 'database', kind='SAVE_ERROR')
            logger.error(f"Error saving JobDetail for link_id={link_id}: {e}")

    async def run_fast_path(self, links: list[JobLink]) -> tuple[list[JobLink], int]:
        if not hasattr(self, 'extract_fast_path'):
            return links, 0

        remaining = []
        processed = 0
        for link in links:
            try:
                await self.pace_request(link.pk)
                if await self.extract_fast_path(link):
                    processed += 1
                else:
                    remaining.append(link)
            except Exception as e:
                if self._rate_limit_hit:
                    raise
                self.note_failure(link.id, 'http', exception=e)
                logger.warning("[%s] Fast path error for %s: %s", self.domain, link.url, e)
                remaining.append(link)
            if self._rate_limit_hit:
                break
        return remaining, processed

    async def extract(self, batch_size: int = 10) -> int:
        from app_dashboard.models import TargetDomain

        started_at = timezone.localtime(timezone.now()).isoformat()
        logger.info(
            "Starting extractor domain=%s batch_size=%s started_at=%s",
            self.domain,
            batch_size,
            started_at,
        )

        domain_obj = await sync_to_async(TargetDomain.objects.filter(name=self.domain).first)()
        if not domain_obj or not domain_obj.is_active or not domain_obj.is_extract_enabled:
            logger.warning(f"Domain {self.domain} is inactive or disabled. Stopping.")
            return 0

        self.domain_config = domain_obj
        links = await self.fetch_pending_links(batch_size=batch_size)
        if not links:
            logger.info(f"[{self.domain}] No eligible links to process.")
            return 0

        logger.info(f"Fetched {len(links)} links for extraction.")

        remaining_links, fast_processed_count = await self.run_fast_path(links)
        if self._rate_limit_hit:
            await self.fail_unfinished_batch_links()
            return len(links) - self._rate_limit_released
        if self._rate_limit_probe:
            # A LinkedIn probe uses its primary detail endpoint for a single request.
            await self.fail_unfinished_batch_links()
            return len(links)

        if not remaining_links:
            logger.info(f"[{self.domain}] All {len(links)} links processed via Fast Path ({fast_processed_count} handled).")
            await self.fail_unfinished_batch_links()
            return fast_processed_count

        # --- GIAI ĐOẠN 2: PLAYWRIGHT BROWSER FALLBACK ---
        batch_timestamp_ms = int(timezone.now().timestamp() * 1000)
        requests = [
            Request.from_url(
                url=self.build_request_url(link),
                unique_key=f'{self.domain}:{link.id}:{batch_timestamp_ms}',
                user_data={'link_id': link.id},
            )
            for link in remaining_links
        ]

        crawler = self._setup_crawler()

        try:
            await crawler.run(requests)
        except Exception as e:
            logger.error(f"Error running crawler batch: {e}")
            await self.fail_unfinished_batch_links(make_crawl_error('browser', exception=e))
        else:
            await self.fail_unfinished_batch_links()
        return len(links) - self._rate_limit_released

