import logging
import re
from typing import List
from urllib.parse import parse_qsl, quote_plus, urlencode, urljoin, urlsplit, urlunsplit

from asgiref.sync import sync_to_async
from crawlee.crawlers import PlaywrightCrawlingContext

from app_dashboard.models import Keyword
from scrapers.config.selector_loader import load_domain_selectors
from scrapers.utils.shared_postings import is_source_url, posting_id, save_new_postings
from .base import BaseHarvester

logger = logging.getLogger(__name__)


class TopDevHarvester(BaseHarvester):
    source = 'topdev'

    def __init__(self, max_requests_per_crawl: int = 100, domain_config=None):
        super().__init__(domain=self.source, max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)
        self.selectors = self._load_selectors()
        self.duplicate_ids = set()

    def _load_selectors(self) -> dict:
        return load_domain_selectors(self.source).get('harvester', {})

    @sync_to_async
    def save_job_links_for_page(self, urls: List[str], keyword: Keyword) -> int:
        remaining = self.max_jobs_per_keyword - self.saved_by_keyword[keyword.pk]
        try:
            count = save_new_postings(
                self.domain, keyword.name, urls, remaining, duplicate_ids=self.duplicate_ids,
            )
        except Exception as error:
            self.note_failure('SAVE_ERROR', stage='database')
            logger.error("[%s] Cannot save job links (%s)", self.domain, type(error).__name__)
            return 0
        self.saved_by_keyword[keyword.pk] += count
        self.saved_links += count
        return count

    def _build_page_url(self, url: str, page_number: int) -> str:
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query['page'] = str(page_number)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))

    async def get_initial_requests(self, keyword: Keyword) -> List[str]:
        search_template = self.selectors.get('search_url_template', '')
        if not search_template:
            logger.error("Missing harvester search_url_template for %s.", self.domain)
            return []

        search_query = quote_plus(keyword.name)
        return [search_template.format(query=search_query, keyword=search_query)]

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        page = context.page
        request = context.request
        logger.info(f"Processing {self.domain} list page: {request.url}")

        item_sel = self.selectors.get('job_list_item', '')
        link_sel = self.selectors.get('job_link', '')
        next_sel = self.selectors.get('next_page', '')
        no_results_sel = self.selectors.get('no_results', '')

        if not item_sel or not link_sel:
            self.note_failure('CONFIG_ERROR', stage='parse')
            logger.error("Missing job_list_item or job_link for %s.", self.domain)
            return

        status = getattr(context.response, 'status', None)
        if not is_source_url(self.domain, page.url):
            self.note_failure('UNEXPECTED_REDIRECT', status=status)
            return

        if await self.has_no_results(page, no_results_sel):
            logger.info(f"No {self.domain} results for page: {request.url}")
            return

        try:
            await page.wait_for_selector(item_sel, timeout=10000)
        except Exception:
            logger.warning(f"No {self.domain} job items found at {request.url}")
            self.note_failure('LIST_NOT_FOUND', status=getattr(context.response, 'status', None))
            return

        job_links = await page.locator(f"{item_sel} {link_sel}").evaluate_all(
            "elements => elements.map(e => e.href || e.getAttribute('href')).filter(Boolean)"
        )
        # Validate before deduplication so changed markup cannot look like an empty result.
        links = [urljoin(page.url, link) for link in job_links]
        new_links = [u for u in links if is_source_url(self.domain, u) and posting_id(u)]
        if not new_links:
            self.note_failure('LIST_NOT_FOUND', status=status)
            return

        keyword_name = request.user_data.get('keyword_name')
        total_saved_count = self.saved_count_from_request(request)
        if keyword_name:
            keyword = await sync_to_async(Keyword.objects.get)(name=keyword_name)
            saved_now = await self.save_job_links_for_page(new_links, keyword)
            total_saved_count += saved_now
            logger.info(
                "[%s] Saved %s new links on %s. Harvest saved_count=%s/%s.",
                self.domain,
                saved_now,
                request.url,
                total_saved_count,
                self.max_jobs_per_keyword,
            )

        if self.is_job_limit_reached(request, total_saved_count):
            return

        current_page = int(request.user_data.get('page_number', 1) or 1)
        if current_page >= self.max_pages_per_keyword:
            logger.info("[%s] Reached max_pages_per_keyword=%s. Stop pagination.", self.domain, self.max_pages_per_keyword)
            return

        if next_sel and self.should_enqueue_next_page(request):
            next_page_number = current_page + 1
            next_page_button = page.locator(next_sel).filter(has_text=re.compile(rf"^\s*{next_page_number}\s*$")).first
            try:
                if await next_page_button.count() == 0:
                    logger.info(f"No {self.domain} page {next_page_number} button found at {request.url}. Stop pagination.")
                    return
            except Exception as exc:
                logger.debug(f"Error checking {self.domain} next page {next_page_number} button: {exc}")
                return

            next_page_url = self._build_page_url(request.url, next_page_number)
            logger.info(f"Detected {self.domain} next page: {next_page_url}")
            await context.add_requests([
                self.build_harvest_request(
                    url=next_page_url,
                    label='LIST_PAGE',
                    keyword_name=keyword_name or '',
                    user_data=self.next_page_user_data(
                        request,
                        keyword_name=keyword_name,
                        saved_count=total_saved_count,
                    ),
                )
            ])

    async def harvest(self, keyword_name: str) -> None:
        logger.info(f"Starting {self.domain} harvest for keyword={keyword_name}")

        keyword, _ = await sync_to_async(Keyword.objects.get_or_create)(
            name=keyword_name,
            defaults={'is_active': True},
        )

        if not keyword.is_active:
            logger.warning(f"Keyword {keyword_name!r} is inactive.")
            return

        start_urls = await self.get_initial_requests(keyword)
        if not start_urls:
            logger.warning(f"No {self.domain} start URLs generated for keyword: {keyword_name}")
            return

        requests = [
            self.build_harvest_request(
                url=url,
                label='LIST_PAGE',
                keyword_name=keyword_name,
                user_data={'page_number': 1},
            )
            for url in start_urls
        ]

        await self.crawler.run(requests)
        logger.info(f"Finished {self.domain} harvest for keyword={keyword_name}")
