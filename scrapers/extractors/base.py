import abc
import asyncio
from datetime import timedelta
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
from scrapers.utils.proxy import load_proxy_configuration, mask_proxy_url, _fetch_proxy_urls_safely
from app_dashboard.models import JobLink, JobDetail

logger = logging.getLogger(__name__)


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
            return urls[0] if urls else None
        except Exception:
            return None

    def _setup_crawler(self) -> PlaywrightCrawler:
        concurrency_settings = ConcurrencySettings(
            desired_concurrency=3,
            min_concurrency=1,
            max_concurrency=5,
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

        crawler = PlaywrightCrawler(**crawler_options)

        @crawler.router.default_handler
        async def request_handler(context: PlaywrightCrawlingContext) -> None:
            try:
                try:
                    if await self.try_process_raw_html(context):
                        return
                except Exception as e:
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
            except Exception as e:
                logger.error(f"Error in request_handler for {context.request.url}: {e}")
                link_id = context.request.user_data.get('link_id')
                if link_id:
                    await self.save_job_detail(link_id, {}, is_success=False)

        @crawler.failed_request_handler
        async def failed_request_handler(context: PlaywrightCrawlingContext, error: Exception) -> None:
            logger.error(f"Failed to fetch {context.request.url}: {type(error).__name__} - {error}")
            link_id = context.request.user_data.get('link_id')
            if link_id:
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

    @sync_to_async
    def fetch_pending_links(self, batch_size: int = 10) -> List[JobLink]:
        now = timezone.now()
        cooldown_unit = int(os.getenv('FAILED_RETRY_COOLDOWN_UNIT_SECONDS', str(30 * 60)))
        with transaction.atomic():
            failed_retry_filter = Q()
            for tried_count in range(3):
                cooldown_seconds = tried_count * cooldown_unit
                failed_retry_filter |= Q(
                    status='FAILED',
                    tried_count=tried_count,
                    updated_at__lte=now - timedelta(seconds=cooldown_seconds),
                )
            links = list(
                JobLink.objects.select_for_update(skip_locked=True)
                .filter(
                    Q(status='PENDING') | failed_retry_filter,
                    domain=self.domain,
                )[:batch_size]
            )

            if not links:
                return []

            link_ids = [link.id for link in links]
            JobLink.objects.filter(id__in=link_ids).update(
                status='PROCESSING',
                tried_count=F('tried_count') + 1,
            )

            return links

    @sync_to_async
    def save_job_detail(self, link_id: int, data: Dict[str, Any], is_success: bool = True) -> None:
        try:
            link = JobLink.objects.get(id=link_id)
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
            else:
                link.status = 'FAILED'

            link.save(update_fields=['status', 'updated_at'])
            status_text = 'SUCCESS' if is_success else 'FAILED'
            logger.info(f"Updated link #{link.id} ({link.url[:60]}) status to {status_text}")
        except Exception as e:
            logger.error(f"Error saving JobDetail for link_id={link_id}: {e}")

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

        links = await self.fetch_pending_links(batch_size=batch_size)
        if not links:
            logger.info(f"[{self.domain}] No eligible links to process.")
            return 0

        logger.info(f"Fetched {len(links)} links for extraction.")

        # --- GIAI ĐOẠN 1: FAST PATH TRƯỚC ---
        remaining_links = []
        fast_success_count = 0

        if hasattr(self, 'extract_fast_path'):
            for link in links:
                try:
                    success = await self.extract_fast_path(link)
                    if success:
                        fast_success_count += 1
                        continue
                except Exception as e:
                    logger.warning(f"[{self.domain}] Fast path error for {link.url}: {e}")
                remaining_links.append(link)
        else:
            remaining_links = links

        if not remaining_links:
            logger.info(f"[{self.domain}] All {len(links)} links processed via Fast Path ({fast_success_count} succeeded).")
            return fast_success_count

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

        link_ids = [link.id for link in remaining_links]

        @sync_to_async
        def cleanup_failed() -> None:
            failed_count = JobLink.objects.filter(id__in=link_ids, status='PROCESSING').update(status='FAILED')
            if failed_count > 0:
                logger.warning(f"Marked {failed_count} stuck PROCESSING links as FAILED.")

        await cleanup_failed()
        return len(links)

