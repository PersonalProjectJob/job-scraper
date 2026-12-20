import hashlib
import logging
import os
import random
import re
from typing import Any, List
from urllib.parse import quote, urljoin

from asgiref.sync import sync_to_async
from bs4 import BeautifulSoup
from crawlee.crawlers import PlaywrightCrawlingContext

from app_dashboard.models import Keyword
from .base import BaseHarvester

logger = logging.getLogger(__name__)


class LinkedInHarvester(BaseHarvester):
    """
    LinkedIn Harvester using Guest Public Search API.
    Does NOT require login credentials, cookies, or sessions.
    """

    def __init__(self, max_requests_per_crawl: int = 100, domain_config=None):
        super().__init__(domain='linkedin', max_requests_per_crawl=max_requests_per_crawl, domain_config=domain_config)
        self.search_locations = self._get_search_locations()
        self.max_jobs_per_keyword = self._get_domain_int('max_jobs_per_keyword', 50)
        self.max_pages_per_keyword = self._get_domain_int('max_pages_per_keyword', 5)

    def _get_search_locations(self) -> List[str]:
        if self.domain_config and self.domain_config.search_locations:
            locs = [str(l).strip() for l in self.domain_config.search_locations if str(l).strip()]
            if locs:
                return locs
        return ['Vietnam']

    def _clean_job_url(self, raw_url: str) -> str | None:
        if not raw_url:
            return None
        m = re.search(r'(\d{8,})', raw_url)
        if m:
            return f"https://www.linkedin.com/jobs/view/{m.group(1)}"
        if '/jobs/view/' in raw_url:
            return raw_url.split('?')[0]
        return None

    async def get_initial_requests(self, keyword: Keyword) -> List[str]:
        urls = []
        kw_encoded = quote(keyword.name)
        for loc in self.search_locations:
            loc_encoded = quote(loc)
            url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={kw_encoded}&location={loc_encoded}&start=0"
            urls.append(url)
        return urls

    async def process_page(self, context: PlaywrightCrawlingContext) -> None:
        page = context.page
        request = context.request
        keyword_name = request.user_data.get('keyword_name')
        location = request.user_data.get('location', 'Vietnam')
        start = int(request.user_data.get('start', 0) or 0)
        total_saved_count = self.saved_count_from_request(request)

        logger.info(f"[LinkedIn] Harvesting page: start={start}, kw={keyword_name}, loc={location}")

        content = await page.content()
        soup = BeautifulSoup(content, 'lxml')

        found_urls = set()
        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/jobs/view/' in href:
                clean = self._clean_job_url(href)
                if clean:
                    found_urls.add(clean)

        logger.info(f"[LinkedIn] Discovered {len(found_urls)} job links on page start={start}")

        clean_links = list(found_urls)
        new_links = await self.filter_existing_links(clean_links)

        saved_now = 0
        if new_links and keyword_name:
            keyword = await sync_to_async(Keyword.objects.get)(name=keyword_name)
            saved_now = await self.save_job_links_for_page(new_links, keyword)
            total_saved_count += saved_now
            logger.info(
                f"[LinkedIn] Saved {saved_now} new links for '{keyword_name}'. Total: {total_saved_count}/{self.max_jobs_per_keyword}"
            )
        else:
            logger.info(f"[LinkedIn] No new unique links on page start={start} ({len(clean_links)} seen).")

        if self.is_job_limit_reached(request, total_saved_count):
            return

        current_page = start // 10 + 1
        if len(clean_links) > 0 and current_page < self.max_pages_per_keyword and self.should_enqueue_next_page(request):
            next_start = start + 10
            kw_encoded = quote(keyword_name)
            loc_encoded = quote(location)
            next_url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={kw_encoded}&location={loc_encoded}&start={next_start}"

            logger.info(f"[LinkedIn] Enqueuing next page: start={next_start}")
            await context.add_requests([
                self.build_harvest_request(
                    url=next_url,
                    label='LIST_PAGE',
                    keyword_name=keyword_name or '',
                    user_data={
                        'keyword_name': keyword_name,
                        'location': location,
                        'start': next_start,
                        'saved_count': total_saved_count,
                        'page_number': current_page + 1,
                    },
                    unique_context=f"{location}:{next_start}",
                )
            ])

    async def harvest(self, keyword_name: str) -> None:
        logger.info(f"[LinkedIn] Bắt đầu Harvest cho từ khóa: {keyword_name}")

        keyword, _ = await sync_to_async(Keyword.objects.get_or_create)(
            name=keyword_name,
            defaults={'is_active': True}
        )

        if not keyword.is_active:
            logger.warning(f"[LinkedIn] Từ khóa '{keyword_name}' đang bị vô hiệu hóa.")
            return

        requests = []
        for loc in self.search_locations:
            kw_encoded = quote(keyword_name)
            loc_encoded = quote(loc)
            url = f"https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?keywords={kw_encoded}&location={loc_encoded}&start=0"
            requests.append(
                self.build_harvest_request(
                    url=url,
                    keyword_name=keyword_name,
                    user_data={'keyword_name': keyword_name, 'location': loc, 'start': 0, 'page_number': 1},
                    label='LIST_PAGE',
                    unique_context=f"{loc}:0",
                )
            )

        if requests:
            await self.crawler.run(requests[:self.max_requests_per_crawl])
        logger.info(f"[LinkedIn] Hoàn thành Harvest cho từ khóa: {keyword_name}")

